"""LLM agent for richup-bench over any OpenAI-compatible chat API.

Works with:
  - OpenRouter   (https://openrouter.ai/api/v1, key = OPENROUTER_API_KEY)
  - OpenAI       (https://api.openai.com/v1,   key = OPENAI_API_KEY)
  - vLLM/Ollama/LM Studio (any local OpenAI-compatible server)

Swap models with --model, e.g.:
    python examples/llm_agent.py --model anthropic/claude-sonnet-4
    python examples/llm_agent.py --model openai/gpt-4o-mini --play 4
    python examples/llm_agent.py --base-url http://localhost:11434/v1 \
        --model llama3.1 --api-key none

The harness clamps decide() to the live turn clock — if the model doesn't
answer in time it plays the safe default instead of eating a strike.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import re

import httpx

from .harness import ARG_NAMES, AgentHarness, StopEpisode

OPENROUTER = "https://openrouter.ai/api/v1"
OPENAI = "https://api.openai.com/v1"


def provider(base_url, api_key, model):
    """Never forward a provider credential to a different endpoint."""
    if not base_url:
        base_url = OPENROUTER
        if not api_key and not os.getenv("OPENROUTER_API_KEY") and os.getenv("OPENAI_API_KEY"):
            base_url = OPENAI
    base_url = base_url.rstrip("/")
    key_var, default_model = {
        OPENROUTER: ("OPENROUTER_API_KEY", "openai/gpt-4o-mini"),
        OPENAI: ("OPENAI_API_KEY", "gpt-4o-mini"),
    }.get(base_url, ("RICHUP_API_KEY", None))
    key = api_key or os.getenv(key_var)
    if not key:
        raise ValueError(f"set {key_var} or pass --api-key (none for local servers)")
    if not model and not default_model:
        raise ValueError("pass --model for a custom endpoint")
    return base_url, key, model or default_model


log = logging.getLogger("llm-agent")

SYSTEM = """\
You are playing RichUp, an online Monopoly-like board game, against other \
players (humans and bots). Each message shows the board state; pick ONE \
action from the available list and reply with JSON only:

{"action": "<name>", "args": {...}, "note": "<one short sentence>"}

args for actions that need them (all others take NONE — omit "args"):
  sell_property/upgrade_city/downgrade_city -> {"block_index": N}
  mortgage_property/lift_mortgage -> {"property_index": N}
  auction_bid -> {"amount": N}
  chat -> {"content": "..."}
  create_trade -> {"trade": {"initiatorId": "<you>", "recipientId": "<them>",
      "initiatorOffer": {"money": N, "properties": [blockIndex,...]},
      "recipientOffer": {"money": N, "properties": [...]}}}
  decline_trade/confirm_trade/delete_trade -> {"trade_id": "..."}
IMPORTANT: buy_property and start_auction take NO args — they act on the
unowned block you are standing on. roll_dice and end_turn take no args.

Strategy: when you land on an unowned property, buy_property is almost \
always the right move if you can afford it — unbought land earns nothing. \
Keep ~$100 buffer. Complete color sets, then build houses evenly. In \
prison try rolling doubles before paying. The "clock:" line is your turn \
deadline — when it says URGENT, act immediately with the simplest legal \
move (usually roll_dice or end_turn)."""

# map common model phrasings onto our action names
_ALIASES = {
    "roll": "roll_dice", "roll_dice": "roll_dice", "roll_dices": "roll_dice",
    "end": "end_turn", "end_turn": "end_turn", "pass": "end_turn",
    "buy": "buy_property", "buy_property": "buy_property",
    "purchase": "buy_property", "purchase_property": "buy_property",
    "auction": "start_auction", "start_auction": "start_auction",
    "bid": "auction_bid", "auction_bid": "auction_bid",
    "sell": "sell_property", "sell_property": "sell_property",
    "upgrade": "upgrade_city", "upgrade_city": "upgrade_city",
    "build": "upgrade_city", "downgrade_city": "downgrade_city",
    "mortgage": "mortgage_property", "mortgage_property": "mortgage_property",
    "unmortgage": "lift_mortgage", "lift_mortgage": "lift_mortgage",
    "lift_property_mortgage": "lift_mortgage",
    "pay": "pay_out_of_prison", "pay_out_of_prison": "pay_out_of_prison",
    "pardon": "use_pardon_card", "use_pardon_card": "use_pardon_card",
    "wait": "wait", "nothing": "wait", "observe": "wait", "no_op": "wait",
    "request_clock_time": "request_clock_time",
    "grant_clock_time": "grant_clock_time",
    "chat": "chat", "send_message": "chat",
    "create_trade": "create_trade", "trade": "create_trade",
    "confirm_trade": "confirm_trade", "accept_trade": "confirm_trade",
    "decline_trade": "decline_trade", "reject_trade": "decline_trade",
    "delete_trade": "delete_trade",
}

_JSON_RE = re.compile(r"\{.*\}", re.S)


class LLMAgent:
    """decide() -> one chat completion -> parsed action dict."""

    def __init__(
        self,
        model: str,
        api_key: str | None = None,
        base_url: str = "https://openrouter.ai/api/v1",
        http_timeout_s: float = 45.0,
        max_tokens: int = 220,
        temperature: float = 0.3,
        keep_history: int = 0,
        max_calls: int | None = None,
    ):
        self.model = model
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key or "none"
        self.http_timeout_s = http_timeout_s
        self.max_tokens = max_tokens
        self.temperature = temperature
        self.keep_history = keep_history      # past decisions to echo back
        self._http: httpx.AsyncClient | None = None
        self._history: list[dict] = []
        self.max_calls = max_calls
        self._last_offer = None
        self.calls = 0
        self.parse_failures = 0

    def _client(self) -> httpx.AsyncClient:
        if self._http is None:
            self._http = httpx.AsyncClient(timeout=self.http_timeout_s)
        return self._http

    async def aclose(self):
        if self._http:
            await self._http.aclose()
            self._http = None

    async def decide(self, obs: dict) -> dict:
        state = obs["state"]
        auction = state.get("auction")
        incoming = [t for t in state.get("trades", [])
                    if t.get("recipientId") == state["self"]["playerId"]]
        if auction or not state["turn"]["isMyTurn"]:
            offer = (auction, incoming)
            if not (auction or incoming) or offer == self._last_offer:
                return {"action": "wait"}
            self._last_offer = offer
        else:
            self._last_offer = None
        if self.max_calls is not None and self.calls >= self.max_calls:
            raise StopEpisode("max_calls")
        self.calls += 1
        try:
            return await self._complete(obs)
        except httpx.HTTPStatusError as exc:
            raise StopEpisode(f"model_http_{exc.response.status_code}") from exc
        except httpx.TimeoutException as exc:
            raise asyncio.TimeoutError from exc
        except httpx.HTTPError as exc:
            raise StopEpisode("model_connection_error") from exc
        except (ValueError, TypeError, KeyError, IndexError) as exc:
            raise StopEpisode("invalid_model_response") from exc

    async def _complete(self, obs: dict) -> dict:
        user = self._prompt(obs)
        msgs = [{"role": "system", "content": SYSTEM}]
        msgs += self._history
        msgs.append({"role": "user", "content": user})
        headers = {"Authorization": f"Bearer {self.api_key}"}
        if self.base_url == OPENROUTER:
            headers["HTTP-Referer"] = "https://github.com/richup-bench"
            headers["X-Title"] = "richup-bench"
        r = await self._client().post(
            f"{self.base_url}/chat/completions",
            headers=headers,
            json={
                "model": self.model,
                "messages": msgs,
                "max_tokens": self.max_tokens,
                "temperature": self.temperature,
            },
        )
        r.raise_for_status()
        text = r.json()["choices"][0]["message"]["content"]
        if not isinstance(text, str):
            raise StopEpisode("invalid_model_response")
        decision = self._parse(text, set(obs["available_actions"]))
        if self.keep_history:
            self._history.extend([msgs[-1], {"role": "assistant", "content": text}])
            self._history = self._history[-2 * self.keep_history:]
        log.info("LLM -> %s %s | %s", decision["action"],
                 decision.get("args") or "", text.strip()[:120])
        return decision

    # ---------------------------------------------------------------- prompt
    def _prompt(self, obs: dict) -> str:
        s = obs["state"]
        lines = [obs["board"]]
        evs = [e for e in obs["new_events"]
               if e.get("event") not in ("sync-game-state",)]
        if evs:
            lines.append("new events: " + "; ".join(
                f"{e['event']} {json.dumps(e.get('data') or {}, default=str)[:160]}"
                for e in evs[-6:]))
        lines.append("available actions: " + ", ".join(
            a for a in obs["available_actions"] if a != "sync"))
        # make the buy decision salient — models were blind-ending turns
        if "buy_property" in obs["available_actions"]:
            pos = (s.get("self") or {}).get("position")
            blocks = s.get("blocks") or []
            if isinstance(pos, int) and 0 <= pos < len(blocks):
                b = blocks[pos]
                lines.append(
                    f"OPPORTUNITY: you are standing on unowned "
                    f"{b.get('name')} — buy_property takes it for "
                    f"${b.get('price')} (you have ${(s.get('self') or {}).get('money')}).")
        clk = s.get("clock") or {}
        if clk.get("turnExpiresInMs") is not None and \
                (s.get("turn") or {}).get("isMyTurn"):
            lines.append(
                f"TURN CLOCK: {max(0, clk['turnExpiresInMs'] / 1000):.0f}s "
                f"to act or the server acts for you "
                f"(strikes {clk.get('myAutoActedTurns', 0)}/"
                f"{clk.get('removalAfterAutoActedTurns', 2)}).")
        return "\n".join(lines)

    # ----------------------------------------------------------------- parse
    def _parse(self, text: str, acts: set[str]) -> dict:
        m = _JSON_RE.search(text)
        data: dict = {}
        if m:
            try:
                data = json.loads(m.group(0))
            except json.JSONDecodeError:
                pass
        raw = str(data.get("action", "")).strip().lower().replace(" ", "_")
        action = _ALIASES.get(raw, raw if raw in acts else "")
        args = data.get("args") or data.get("arguments") or {}
        if not isinstance(args, dict):
            args = {}
        names = ARG_NAMES.get(action, ())
        if (action in acts | {"wait"} and not args.keys() - set(names)
                and (not names or names[0] in args)):
            return {"action": action, "args": args}
        # salvage: regex an action name straight out of the text
        low = "" if data else text.lower()
        for a in ("roll_dice", "end_turn", "buy_property",
                  "pay_out_of_prison", "use_pardon_card"):
            if a in acts and (a in low or a.replace("_", " ") in low):
                self.parse_failures += 1
                return {"action": a, "args": {}}
        self.parse_failures += 1
        # last resort: safest available move
        for a in ("roll_dice", "end_turn", "wait"):
            if a in acts or a == "wait":
                return {"action": a, "args": {}}
        return {"action": "wait", "args": {}}


async def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--model", help="provider model ID")
    ap.add_argument("--base-url", help="OpenAI-compatible API root including /v1")
    ap.add_argument("--api-key", help="explicit key for this endpoint")
    ap.add_argument("--check", action="store_true", help="one synthetic decision, no game")
    ap.add_argument("--max-calls", type=int, help="cap model requests per episode")
    ap.add_argument("--max-steps", type=int, default=4000)
    ap.add_argument("--name", default=None, help="seat name (default: model)")
    ap.add_argument("--room", default=None, help="join existing room id")
    ap.add_argument("--code", default=None, help="join by share code")
    ap.add_argument("--play", type=int, default=None, metavar="N",
                    help="matchmake a public N-player room")
    ap.add_argument("--appearance", default="#5A99DA")
    ap.add_argument("--trace", default=None, help="JSONL trace path")
    ap.add_argument("--public", dest="private", action="store_false")
    ap.add_argument("--decision-timeout", type=float, default=60.0,
                    help="max seconds per decide() before the safe fallback")
    ap.add_argument("--start-timeout", type=float, default=1800,
                    help="max seconds to wait in the lobby for the game")
    ap.add_argument("--max-tokens", type=int, default=220)
    ap.add_argument("--history", type=int, default=0,
                    help="assistant turns to resend each call")
    ap.add_argument("--settings", default=None,
                    help='JSON room settings, e.g. \'{"maxPlayers":2}\'')
    ap.add_argument("--no-bots", dest="fill_bots", action="store_false",
                    help="don't auto-fill empty seats with bots")
    ap.add_argument("--captcha-token", default=None)
    ap.add_argument("--verbose", action="store_true")
    args = ap.parse_args()

    try:
        url, key, model = provider(args.base_url, args.api_key, args.model)
        settings = json.loads(args.settings) if args.settings else None
    except ValueError as exc:
        ap.error(str(exc))
    if args.max_calls is not None and args.max_calls < 1:
        ap.error("--max-calls must be positive")
    if args.max_steps < 1 or args.decision_timeout <= 0 or args.history < 0:
        ap.error("steps and timeout must be positive and history non-negative")

    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(name)s %(message)s")
    agent = LLMAgent(model, key, url, max_tokens=args.max_tokens,
                     keep_history=args.history, max_calls=args.max_calls)
    try:
        if args.check:
            decision = await asyncio.wait_for(agent.decide({
                "board": "Your turn. You have not rolled yet.",
                "state": {"turn": {"isMyTurn": True}},
                "available_actions": ["roll_dice"], "new_events": [],
            }), timeout=args.decision_timeout)
            result = {"check": decision}
            if agent.parse_failures or decision["action"] != "roll_dice":
                result["aborted"] = "invalid_decision"
        else:
            harness = AgentHarness(
                agent, name=args.name or model.split("/")[-1][:20],
                appearance=args.appearance, trace_path=args.trace,
                captcha_token=args.captcha_token, verbose=args.verbose,
                decision_timeout_s=args.decision_timeout)
            result = await harness.run(
                room_id=args.room, room_code=args.code, quick_play=args.play,
                settings=settings, fill_bots=args.fill_bots, is_private=args.private,
                start_timeout_s=args.start_timeout, max_steps=args.max_steps)
    except StopEpisode as exc:
        result = {"aborted": str(exc)}
    except asyncio.TimeoutError:
        if not args.check:
            raise
        result = {"aborted": "model_timeout"}
    finally:
        await agent.aclose()
    result.update(model=model, llm_calls=agent.calls, parse_failures=agent.parse_failures)
    print(json.dumps(result))
    if result.get("aborted"):
        raise SystemExit(1)


if __name__ == "__main__":
    asyncio.run(main())

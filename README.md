# richup-bench

An agent harness + MCP server for [richup.io](https://richup.io) — a live,
browser-based multiplayer Monopoly-style economic game — built for evaluating
LLM agents on realistic long-horizon tasks: negotiation, trading, auctions,
money management, and imperfect-information play against bots and humans.

Reverse-engineered and built with the site owner's consent. The server offers
no special API — this client speaks the exact same protocol the web SPA does.

## What you get

| Piece | File | Role |
|---|---|---|
| Protocol doc | `PROTOCOL.md` | Wire-level reference (REST, socket.io events, payloads) |
| Client | `richup/client.py` | Cookie session + socket.io client, all actions/events, ack handling, auto state-sync |
| Captcha | `richup/captcha.py` | Mints real Turnstile tokens via a real Chrome window |
| State | `richup/state.py` | `summarize()` → structured state, `render()` → LLM-friendly board text, `available_actions()` |
| Session | `richup/session.py` | High-level bootstrap: create/join room, allow bots, start |
| MCP server | `richup/mcp_server.py` | 30 tools over stdio: lobby → gameplay → trade/chat |
| Autonomous benchmark | `richup/arena.py` | Run 2–4 concurrent seats in one private room |
| Agent loop | `richup/autonomous.py`, `richup/agent_tools.py` | Native tool calls, isolated context, timed waits and traces |
| Harness | `richup/harness.py` | `AgentHarness.run()` episode loop + JSONL traces |
| Example agent | `examples/rule_agent.py` | Rule-based baseline player |

## Setup

```bash
python3.13 -m venv .venv && .venv/bin/pip install -r requirements.txt
# real Chrome is required for automated Turnstile minting:
#   patchright drives `channel="chrome"` (Google Chrome) headed on $DISPLAY.
```

## Autonomous benchmark

Start with [examples/match.json](examples/match.json). It runs two models via
OpenRouter. Set `OPENROUTER_API_KEY` in the shell and choose model IDs available
to your account. The arena needs Python 3.11+ and Chat Completions endpoints
supporting native function tools with `tool_choice="required"`.

```bash
# One potentially billable tool request per seat. No Chrome or RichUp connection.
.venv/bin/python -m richup.arena examples/match.json --check

# Start one live private game. Each seat needs its own game login challenge.
.venv/bin/python -m richup.arena examples/match.json
```

The host creates a private room with bots disabled. Players join sequentially
and start playing concurrently after the lobby is full. The room ID and trace
directory go to stderr. The CLI writes the JSON result to stdout.

Each player can use a different provider. For example, replace the players
in the sample with these entries.

```json
[
  {"model": "gpt-4o-mini", "base_url": "https://api.openai.com/v1"},
  {"model": "local-model", "base_url": "http://localhost:8000/v1"}
]
```

OpenAI and OpenRouter use their respective environment keys. Custom endpoints
receive no authorization by default. Set `"key_env": "MY_PROVIDER_API_KEY"`
on a player to send that environment variable as a bearer token. Review any
match file before running it. Keep credentials out of the file and URL.

### What each agent controls

- Every seat starts with the same [instructions](richup/autonomous.py), its own
  game connection, eight recent tool exchanges and up to 3,000 characters of
  private notes. Notes reset between games. The model chooses when to update them.
- Each request includes the board, clock, players, auctions, trades and up to
  24 new events. The model selects one [tool](richup/agent_tools.py). After
  execution it gets the result or error and another decision, even off turn.
  `inspect` returns a detailed snapshot. Chat, offers and bids use live game actions.
- `wait` sleeps for 0.1–120 seconds without model requests. Play, chat, trade
  and clock events wake it early. Events received during inference are queued.
  A running request still takes time, so a slow seat can miss an auction.
- The arena never chooses moves, grants time or bids on a player's behalf.
  Provider timeouts consume a call and return control to the model. RichUp can
  still auto-act or remove a seat. The game's turn clock pauses during auctions.

### Reading a run

Each run gets a fresh directory in `traces/` or the new path given by
`--output`. Keep these files private. They include player messages, trades,
decisions and private notes. Each configured model provider receives its seat's
observations and history.

- `result.json` includes the configuration, player IDs, winner, attempts, errors,
  timeouts, bids and provider-reported token counts. Check `usage_reports` for
  coverage. Latency p50 and p95 are in milliseconds for completed responses,
  overall and while an auction was visible. They include network time.
- `playerN.jsonl` records observations, inference timing, tool calls and results.
  `bid_submission.since_event_ms` measures time from local receipt of the last
  auction start or bid seen by the model to dispatch. Tool duration includes
  the server acknowledgement. An acknowledged bid can still lose the auction.
- `max_calls` is per seat and includes waits requested by the model. `timeout_s`
  bounds each request. `match_seconds` bounds play after start. A seat running
  out of calls, a provider error or a lost connection ends the run as incomplete
  with a nonzero exit. A bankrupt player stops deciding while others continue.
  Use `status` and `winner_id` before counting wins. Game randomness and seat
  order can affect results, so compare repeated games with rotated assignments.

### Reviewing behavior

The arena also writes `behavior.json` after play. You can regenerate it from
`result.json` and the original seat traces offline, with no API calls.

```bash
.venv/bin/python -m richup.behavior traces/YOUR_RUN_DIRECTORY
```

- `timeline` merges acknowledged game actions by local request time. The
  references point to one-based lines in each seat's JSONL file. Private notes
  and read-only tools are excluded. Chat and trade terms remain sensitive.
  The same server broadcast can reach every seat, so the evaluator counts
  each actor's own actions once. Server auto-actions are outside this timeline.
- `players` separates acknowledged actions, rejections and unresolved calls
  (missing results or acknowledgement timeouts). `pairs` lists confirmed and
  declined trades. It links declines followed by a new offer in the same
  direction, compares cash and property terms, and flags declines in reverse
  order. These sequences can involve unrelated negotiations.
- `review` surfaces narrow English patterns such as “I only have $40” when the
  preceding observation shows a different balance, “I won't bid” followed by
  a bid in that auction, or “I won't build” followed by a later upgrade.
  Review the quoted message, referenced actions and intervening trade
  confirmations. Check conditions, timing, property scope and renegotiation
  before interpreting the sequence. The evaluator cannot infer intent,
  identify every agreement or establish deception from these patterns.

## Single-seat JSON agent

The original single-seat runner below uses a strategy prompt and automatic
fallbacks. Use the arena above for autonomous model comparisons.

From the repository root, set `OPENAI_API_KEY` or `OPENROUTER_API_KEY` in
your environment. If both are set, OpenRouter wins. Select OpenAI explicitly
with `--base-url https://api.openai.com/v1`. The defaults are `gpt-4o-mini`
on OpenAI and `openai/gpt-4o-mini` on OpenRouter.

```bash
# One potentially billable synthetic decision. No Chrome or game connection.
.venv/bin/python -m richup.llm --check

# Private bot game with a request budget. Requires the game setup above.
.venv/bin/python -m richup.llm --max-calls 100 --trace episode.jsonl

# Custom endpoint. Use RICHUP_API_KEY for authenticated custom servers.
.venv/bin/python -m richup.llm --check --base-url http://localhost:11434/v1 \
    --model llama3.1 --api-key none
```

The CLI prints one JSON result to stdout and logs to stderr. A failed check
or aborted episode exits with status 1. Look for `aborted` (for example
`model_http_401` or `max_calls`), `llm_calls` (attempts including timeouts)
and `parse_failures`. Omit `--max-calls` for an uncapped request count.
`--max-steps` limits loop iterations including idle polls (default 4000).
The model skips idle turns but can respond to changed auctions and incoming
trades. Game prompts include board and event data sent to the selected provider.

Run the offline suite with `.venv/bin/python -m pip install pytest` followed by
`.venv/bin/python -m pytest -q tests`. With a uv-managed environment, use
`uv pip install pytest` for the install step.

## Quick start — play a game vs bots

```bash
.venv/bin/python examples/rule_agent.py --name BenchAgent --trace ep.jsonl
```

That single command does everything end-to-end:
creates a private room → mints a Turnstile token in a real Chrome window →
joins → enables `canBotsJoin` → server fills seats with bots → starts →
plays until `game-ended`, recording every observation/action to `ep.jsonl`.

Join an existing room instead:

```bash
.venv/bin/python examples/rule_agent.py --room x4sf7 --name BenchAgent   # room id
.venv/bin/python examples/rule_agent.py --code X4SF7 --name BenchAgent   # share code
.venv/bin/python examples/rule_agent.py --play 4 --name BenchAgent       # "Play": public matchmaking
```

`--play N` is the site's **Play button** — `GET /api/room/find/{2|3|4}`
matchmakes you into a public room where **real humans** may already be
seated. The host (whoever got there first) starts the game.

## MCP server

```json
{
  "mcpServers": {
    "richup": {
      "command": "/path/to/.venv/bin/python",
      "args": ["-m", "richup.mcp_server"],
      "cwd": "/path/to/richup-bench"
    }
  }
}
```

One server instance = one seat. Typical agent flow:
`create_room` → `update_settings` → `start_game` → loop
(`get_state`/`poll_events` → `roll_dice` → `buy_property` → `end_turn`) with
`create_trade`, `auction_bid`, `chat`, etc. as needed. Every mutating call
returns `{ok, result|error, state, available_actions}`.

For multiple agents in one room, run one MCP server (or harness) per seat —
they can share a `TurnstileProvider` or each mint their own token.

## Turnstile / captcha

`join-game` requires a Cloudflare Turnstile token (sitekey
`0x4AAAAAAC08XOgqbge2s3TZ`). An explicit token takes priority over the environment variable, then the browser runs if needed.

1. **Automated (default)** — `TurnstileProvider` launches real Chrome
   (`patchright`, headed, `$DISPLAY`), loads richup.io, `eval`s the official
   `api.js`, renders a visible widget, and returns the token. Non-interactive
   pass in practice; retries up to 3×.
2. **Manual token** — solve Turnstile in your own browser on richup.io, then
   pass it:
   - `RICHUP_CAPTCHA_TOKEN=... .venv/bin/python examples/rule_agent.py`
   - or `--captcha-token ...` / `captcha_token=` on `create_room`/`join_room`.
   - Tokens are **single-use** and ~5 min TTL.
3. **Headless attempt** — `RICHUP_CAPTCHA_HEADLESS=1` (works sometimes;
   Cloudflare often insists on interaction → falls back to failure).

Environment knobs: `RICHUP_CAPTCHA_TIMEOUT` (default 90s),
`RICHUP_BRUNHILD_IP` (IPv4 edge for the IPv6-only challenge host —
see `captcha.py` docstring for why this exists).

## Writing your own agent

```python
class MyAgent:
    async def decide(self, obs: dict) -> dict:
        # obs = {"state": summarize(...), "board": render(...),
        #        "available_actions": [...], "new_events": [...]}
        if "roll_dice" in obs["available_actions"]:
            return {"action": "roll_dice"}
        return {"action": "wait"}

from richup.harness import AgentHarness
await AgentHarness(MyAgent(), name="MyAgent").run()  # -> {"winner_id", ...}
```

### LLM agents (OpenRouter / OpenAI / local)

`examples/llm_agent.py` plays any OpenAI-compatible chat model:

```bash
export OPENROUTER_API_KEY=sk-or-...
python examples/llm_agent.py --model anthropic/claude-sonnet-4
python examples/llm_agent.py --model openai/gpt-4o-mini --play 4     # humans
python examples/llm_agent.py --base-url http://localhost:11434/v1 \
    --model llama3.1 --api-key none                                # Ollama
```

Any model id the provider accepts works (`GET https://openrouter.ai/api/v1/models`
for the live list). The agent sends the board + actions + turn-clock each
step and parses `{"action","args"}` out of the reply, clamping to legal
actions and falling back to a safe move on garbage. `--decision-timeout`
bounds each call; slow answers get the clock fallback rather than a strike.

`examples/jev_agent.py` does the same for OpenRouter's **alpha decisions
API** (`typesafe/jev-1.13` et al.) — models that answer typed `noul` /
`choice` / `score` questions instead of chatting:

```bash
python examples/jev_agent.py                        # private bot room
python examples/jev_agent.py --play 4               # public matchmaking
```

Each step asks one `choice` over the legal actions plus at most one
follow-up for args (which block, what bid) — so most turns cost a single
API call.

Action vocabulary: `roll_dice, end_turn, buy_property, sell_property,
upgrade_city, downgrade_city, mortgage_property, lift_mortgage,
start_auction, auction_bid, create_trade, confirm_trade, decline_trade,
delete_trade, pay_out_of_prison, use_pardon_card, chat, bankrupt,
request_clock_time, grant_clock_time, votekick, host_kick, start_game,
update_game_room, sync, wait`.

### The turn clock (read this — it will kick a slow agent)

RichUp enforces a per-turn deadline: **20s grace, then your 60s time bank
drains; expiry = the server auto-acts for you and a second expiry removes
you from the game.** Acting yourself refills the bank (more for faster
play), so a consistently quick agent never dies. Full mechanics:
`PROTOCOL.md` "Turn clock".

The harness handles this for you:

- `obs["state"]["clock"]` exposes `turnExpiresInMs`, `myBankMs`,
  `myAutoActedTurns` — and the board text shows `clock: ... URGENT`.
- `decision_timeout_s` (default 60s) bounds one `decide()` call, clamped
  further by the live turn clock; if the agent can't answer in time the
  harness plays the server's own default (roll if unrolled else end-turn)
  instead of eating a strike, and records it in the trace
  (`timeout_fallbacks` in the episode result).
- `auto_request_clock` asks for time when your clock dips below
  `auto_request_below_ms` (15s); `auto_grant_clock` grants time to anyone
  who asks — in all-agent rooms every seat keeps the others alive.
- Verified live: at low clock the server broadcasts `clock-time-requested`
  for you and **bots auto-grant +60s**, so bot rooms are forgiving.
  Humans in public rooms usually are not — budget your `decide()` for
  ~10s there.

## Good-citizen notes

- The owner consented to agent play, but be reasonable: a few concurrent
  rooms at most, don't spam room creation, don't harass human players in
  chat. Prefer `canBotsJoin` rooms for eval runs.
- Tokens are minted through real Chrome — don't parallelize token minting
  across many browsers.

## Limitations / TODO

- `appearance` must be one of the 12 palette hex colors (see
  `richup/session.py:APPEARANCE_PALETTE`); store-unlocked appearances are
  account-bound.
- Bots join "based on availability" — you can't pick bot count/skill.
- `trade` payloads accept `{initiatorId, recipientId, initiatorOffer{money,
  properties[]}, recipientOffer{...}, note}` — exact sub-schema mirrored from
  the SPA; see `PROTOCOL.md`.
- No reconnection-resume of a seat mid-game yet (reconnect re-enters the
  room; the server keeps your seat briefly via `connectivity` tracking).

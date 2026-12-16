"""Run a private, simultaneous RichUp benchmark with independent API seats."""

import argparse
import asyncio
from contextlib import AsyncExitStack
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import sys

import httpx
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from .agent_tools import parse_call
from .autonomous import AutonomousSeat
from .harness import StopEpisode, Trace
from .client import ActionError
from .behavior import write_report
from .llm import OPENAI, OPENROUTER
from .session import APPEARANCE_PALETTE, GameSession


class Player(BaseModel):
    model_config = ConfigDict(extra="forbid")
    model: str = Field(min_length=1)
    base_url: str = OPENROUTER
    key_env: str | None = None

    def headers(self):
        url = httpx.URL(self.base_url)
        if url.scheme not in ("https", "http") or not url.host or url.userinfo or url.query:
            raise ValueError("Expected a provider base URL without credentials or query")
        variable = self.key_env or {
            OPENAI: "OPENAI_API_KEY", OPENROUTER: "OPENROUTER_API_KEY",
        }.get(self.base_url.rstrip("/"))
        if variable is None:
            return {}
        key = os.getenv(variable)
        if not key:
            raise ValueError(f"Missing environment variable {variable}")
        return {"Authorization": f"Bearer {key}"}


class Match(BaseModel):
    model_config = ConfigDict(extra="forbid")
    players: list[Player] = Field(min_length=2, max_length=4)
    max_calls: int = Field(default=500, gt=0)
    timeout_s: float = Field(default=45, gt=0, allow_inf_nan=False)
    match_seconds: int = Field(default=3600, gt=0)
    auction: bool = True
    mortgage: bool = True


async def check_providers(config):
    """Exercise the same tool protocol as a match without connecting to RichUp."""
    headers = [player.headers() for player in config.players]

    async def probe(player, auth):
        async with httpx.AsyncClient(base_url=player.base_url, headers=auth,
                                     timeout=config.timeout_s) as http:
            seat = AutonomousSeat(None, http, player.model, Trace(None),
                                  timeout=config.timeout_s)
            obs = {"auction": None, "board": "Synthetic connection test. Call inspect."}
            try:
                message = await seat.infer(obs)
                if message is None:
                    status = "timeout"
                else:
                    _, name, _ = parse_call(message)
                    status = "ok" if name == "inspect" else "unexpected_tool"
            except StopEpisode as exc:
                status = str(exc)
            except (ValueError, TypeError, KeyError, IndexError):
                status = "invalid_tool_call"
            return dict(model=player.model, status=status, **seat.summary())

    results = await asyncio.gather(*(probe(p, h) for p, h in zip(config.players, headers)))
    return {"status": "ok" if all(r["status"] == "ok" for r in results) else "failed",
            "players": results}


async def compete(seats):
    """Cancel outstanding requests on game end or an incomplete benchmark."""
    tasks = {}
    reasons = {}
    async with asyncio.TaskGroup() as group:
        for seat in seats:
            tasks[group.create_task(seat.run())] = seat
            tasks[group.create_task(seat.client.game_ended.wait())] = None
        try:
            while tasks:
                done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
                if any(s.client.game_ended.is_set() for s in seats):
                    return "game_ended", reasons
                for task in done:
                    seat = tasks.pop(task)
                    if seat is None:
                        return "game_ended", reasons
                    reason = task.result()
                    reasons[seat] = reason
                    if reason != "bankrupt":
                        return reason, reasons
        finally:
            for task in tasks:
                task.cancel()


async def run_match(config, directory):
    headers = [player.headers() for player in config.players]
    directory.mkdir(parents=True, exist_ok=False)
    sessions, seats = [], []
    async with AsyncExitStack() as stack:
        for i, player in enumerate(config.players):
            session = GameSession(name=f"Player{i+1}", appearance=APPEARANCE_PALETTE[i])
            stack.push_async_callback(session.close)
            sessions.append(session)
            api = await stack.enter_async_context(httpx.AsyncClient(
                base_url=player.base_url, headers=headers[i], timeout=config.timeout_s))
            trace = Trace(directory / f"player{i+1}.jsonl")
            stack.callback(trace.close)
            seats.append(AutonomousSeat(session.client, api, player.model, trace,
                                        max_calls=config.max_calls, timeout=config.timeout_s))

        host = sessions[0]
        settings = dict(maxPlayers=len(seats), canBotsJoin=False, auction=config.auction,
                        mortgage=config.mortgage)
        room_id = await host.create_and_join(is_private=True, settings=settings)
        print(f"Room {room_id} • traces in {directory}", file=sys.stderr, flush=True)
        # Sequential joins avoid concurrent browser challenges and premature starts.
        for guest in sessions[1:]:
            await guest.join_existing(room_id)
        count = await host.wait_for_players(min_players=len(seats), timeout=30)
        for session in sessions:
            client = session.client
            if not client.self_player_id:
                async with asyncio.timeout(5):
                    await client.wait_for_events(0, {"joined-game"})
        ids = {s.client.self_player_id for s in sessions}
        if None in ids or count != len(seats) or ids != set(host.client.participants):
            raise RuntimeError("Could not verify all player seats before start")
        for seat in seats:
            seat.client.auto_sync = False
            seat.record("joined", room_id=room_id, player_id=seat.client.self_player_id,
                        model=seat.model, settings=settings)
        await host.client.start_game()
        reasons = {}
        try:
            async with asyncio.timeout(30):
                await asyncio.gather(*(s.client.game_started.wait() for s in sessions))
        except TimeoutError:
            status = "start_timeout"
        else:
            try:
                async with asyncio.timeout(config.match_seconds):
                    status, reasons = await compete(seats)
            except TimeoutError:
                status = "match_timeout"

        winner = next((s.client.game_end_payload.get("winnerId") for s in seats
                       if s.client.game_end_payload and s.client.game_end_payload.get("winnerId")), None)
        if winner is None:
            winner = next((s.client.game_state["winnerId"] for s in seats
                           if (s.client.game_state or {}).get("winnerId")), None)
        result = {"room_id": room_id, "status": status, "winner_id": winner,
                  "config": config.model_dump(), "players": []}
        for session, seat in zip(sessions, seats):
            summary = dict(name=session.name, player_id=seat.client.self_player_id,
                           model=seat.model, reason=reasons.get(seat, status), **seat.summary())
            result["players"].append(summary)
            seat.record("ended", status=status, winner_id=winner, player=summary)
        (directory / "result.json").write_text(json.dumps(result, indent=2) + "\n")
        try:
            write_report(directory)
        except (OSError, KeyError, TypeError, ValueError) as exc:
            print(f"Behavior report unavailable: {exc}", file=sys.stderr)
        return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("config", type=Path)
    parser.add_argument("--check", action="store_true",
                        help="one synthetic tool request per player without a game")
    parser.add_argument("--output", type=Path, help="new directory for this match")
    args = parser.parse_args()
    directory = args.output or Path("traces") / datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    try:
        config = Match.model_validate_json(args.config.read_text())
        result = asyncio.run(check_providers(config) if args.check else run_match(config, directory))
    except ValidationError as exc:
        parser.error(str(exc.errors(include_input=False)))
    except (ValueError, OSError, RuntimeError, ActionError, httpx.HTTPError) as exc:
        parser.error(str(exc))
    print(json.dumps(result))
    if result["status"] not in {"game_ended", "ok"}:
        raise SystemExit(1)


if __name__ == "__main__":
    main()

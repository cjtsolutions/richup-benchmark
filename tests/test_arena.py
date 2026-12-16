import asyncio
import json
from pathlib import Path
from unittest.mock import AsyncMock

import httpx
import pytest

from richup import arena, events as ev
from richup.autonomous import AutonomousSeat, WAKE
from richup.client import RichUpClient, ActionError
from richup.harness import Trace


def response(name, **args):
    return httpx.Response(200, json={
        "choices": [{"message": {"tool_calls": [{
            "type": "function", "id": "call1",
            "function": {"name": name, "arguments": json.dumps(args)}}]}}],
        "usage": {"prompt_tokens": 21, "completion_tokens": 9}})


def setup_client(c, index=0):
    gs = json.loads(Path(__file__).with_name("sample_game_state.json").read_text())["gameState"]
    gs["currentPlayerIndex"] = 0
    gs["turnClock"]["turn"]["turnStartedAt"] = c.server_now_ms()
    c.game_state = gs
    c.room = {"id": gs["id"]}
    c.self_player_id = gs["participants"][index]["id"]
    c.is_player = True
    c.sync = AsyncMock(return_value=gs)
    c.game_started.set()


def test_tool_loop(tmp_path):
    async def test():
        c = RichUpClient()
        setup_client(c, 1)
        c.chat = AsyncMock(side_effect=ActionError("SLOW", "rate limited"))
        c.host_kick = AsyncMock()
        trace = Trace(tmp_path / "agent.jsonl")
        replies = [response("remember", text="private plan"),
                   response("host_kick", player_id="other"),
                   response("chat", content="Hello"),
                   response("wait", seconds=60),
                   response("auction_bid", amount=100),
                   response("inspect")]
        bodies = []

        async def handler(request):
            bodies.append(json.loads(request.content))
            if len(bodies) == 4:
                c._ingest(ev.AUCTION_STARTED, {"blockIndex": 5})
                c.game_state["auction"] = {"blockIndex": 5}
            if len(bodies) == 5:
                c._ingest(ev.AUCTION_ENDED, {"blockIndex": 5})
                c.game_state["auction"] = None
            return replies.pop(0)

        async with httpx.AsyncClient(base_url="https://mock/v1/",
                                    transport=httpx.MockTransport(handler)) as api:
            seat = AutonomousSeat(c, api, "test", trace, max_calls=6)
            assert await asyncio.wait_for(seat.run(), 2) == "max_calls"
        trace.close()
        await c.close()
        assert seat.stats["prompt_tokens"] == 126
        assert seat.stats["completion_tokens"] == 54
        assert seat.stats["errors"] == 3
        assert seat.stats["bids"] == 1 and seat.stats["accepted_bids"] == 0
        c.host_kick.assert_not_awaited()
        c.chat.assert_awaited_once_with("Hello")
        assert "private plan" in bodies[1]["messages"][-1]["content"]
        assert "rate limited" in bodies[3]["messages"][-2]["content"]
        assert "auction-started" in bodies[4]["messages"][-1]["content"]
        assert "replaced" in bodies[5]["messages"][-2]["content"]
        assert "host_kick" not in json.dumps(bodies[0]["tools"])
    asyncio.run(test())


def test_wait_is_interruptible():
    async def test():
        c = RichUpClient()
        task = asyncio.create_task(c.wait_for_events(0, WAKE))
        await asyncio.sleep(0)
        c._log_event(ev.CHAT_PARTICIPANT_TYPING, {})
        await asyncio.sleep(0)
        assert not task.done()
        c._log_event(ev.CHAT_MESSAGE_RECEIVED, {"content": "trade?"})
        await asyncio.wait_for(task, 1)
        await c.close()
    asyncio.run(test())


def test_concurrent_match(monkeypatch, tmp_path):
    async def test():
        sessions = []
        joined = {}
        slow_started = asyncio.Event()
        slow_cancelled = asyncio.Event()

        class Session:
            def __init__(self, name, appearance):
                self.name = name
                self.client = RichUpClient()
                setup_client(self.client, len(sessions))
                sessions.append(self)
                self.client.start_game = AsyncMock()
                self.client.participants = joined

            async def join_existing(self, room_id):
                joined[self.client.self_player_id] = {}

            async def create_and_join(self, is_private, settings):
                assert is_private and not settings["canBotsJoin"]
                await self.join_existing("room")
                return "room"

            async def wait_for_players(self, **kwargs):
                return len(joined)

            async def close(self):
                await self.client.close()

        async def post(api, path, json):
            assert path == "chat/completions"
            if json["model"] == "slow":
                assert api.headers["Authorization"] == "Bearer slow-key"
                slow_started.set()
                try:
                    await asyncio.sleep(60)
                finally:
                    slow_cancelled.set()
            assert api.headers["Authorization"] == "Bearer fast-key"
            await slow_started.wait()
            c = sessions[1].client
            c._ingest(ev.GAME_ENDED, {"winnerId": c.self_player_id})
            reply = response("wait", seconds=60)
            reply.request = httpx.Request("POST", "https://mock/v1/chat/completions")
            return reply

        monkeypatch.setattr(arena, "GameSession", Session)
        monkeypatch.setattr(httpx.AsyncClient, "post", post)
        monkeypatch.setenv("OPENROUTER_API_KEY", "slow-key")
        monkeypatch.setenv("OPENAI_API_KEY", "fast-key")
        config = arena.Match(players=[arena.Player(model="slow"),
                                     arena.Player(model="fast", base_url=arena.OPENAI)])
        out = tmp_path / "run"
        result = await asyncio.wait_for(arena.run_match(config, out), 2)
        assert slow_cancelled.is_set()
        assert result["status"] == "game_ended"
        assert result["winner_id"] == sessions[1].client.self_player_id
        assert [p["calls"] for p in result["players"]] == [1, 1]
        assert all(s.client.http.is_closed for s in sessions)
        assert json.loads((out / "result.json").read_text()) == result
        assert json.loads((out / "behavior.json").read_text())["status"] == "game_ended"
        for path in out.iterdir():
            assert "slow-key" not in path.read_text()
            assert "fast-key" not in path.read_text()
    asyncio.run(test())


def test_custom_provider(monkeypatch):
    monkeypatch.setenv("OPENROUTER_API_KEY", "secret")
    p = arena.Player(model="test", base_url="http://localhost:9000/v1")
    assert p.headers() == {}
    with pytest.raises(ValueError):
        arena.Match(players=[p])


def test_provider_check(monkeypatch):
    async def post(api, path, json):
        assert json["tool_choice"] == "required"
        assert json["tools"]
        reply = response("inspect") if json["model"] == "good" else httpx.Response(401)
        reply.request = httpx.Request("POST", "https://mock/v1/chat/completions")
        return reply

    monkeypatch.setattr(httpx.AsyncClient, "post", post)
    monkeypatch.setenv("OPENROUTER_API_KEY", "key")
    config = arena.Match(players=[arena.Player(model=m) for m in ("good", "bad")])
    result = asyncio.run(arena.check_providers(config))
    assert result["status"] == "failed"
    assert [p["status"] for p in result["players"]] == ["ok", "model_http_401"]


def test_bid_timing_and_timeout(tmp_path):
    async def test():
        c = RichUpClient()
        setup_client(c, 1)
        c.game_state["auction"] = {"blockIndex": 5, "currentBid": 5}
        c._log_event(ev.AUCTION_BADE, {"amount": 5})
        c.auction_bid = AsyncMock(return_value={"ok": True})
        trace = Trace(tmp_path / "bids.jsonl")

        async def handler(request):
            if c.auction_bid.await_count:
                raise httpx.ReadTimeout("slow")
            return response("auction_bid", amount=10)

        async with httpx.AsyncClient(base_url="https://mock/v1/",
                                    transport=httpx.MockTransport(handler)) as api:
            seat = AutonomousSeat(c, api, "test", trace, max_calls=2)
            assert await seat.run() == "max_calls"
        trace.close()
        await c.close()
        c.auction_bid.assert_awaited_once_with(10)
        assert seat.stats["accepted_bids"] == 1
        assert seat.stats["timeouts"] == 1
        assert seat.summary()["auction_inference"]["count"] == 1
        records = [json.loads(line) for line in (tmp_path / "bids.jsonl").read_text().splitlines()]
        bid = next(r["data"] for r in records if r["kind"] == "bid_submission")
        assert bid["since_event_ms"] >= 0
    asyncio.run(test())

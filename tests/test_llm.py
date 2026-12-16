import asyncio
import json
from pathlib import Path
from unittest.mock import AsyncMock

import httpx
import pytest

from richup.harness import AgentHarness
from richup.llm import LLMAgent, OPENAI, OPENROUTER, provider


def test_provider_isolation(monkeypatch):
    monkeypatch.delenv("RICHUP_API_KEY", raising=False)
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    monkeypatch.setenv("OPENAI_API_KEY", "direct")
    assert provider(None, None, None) == (OPENAI, "direct", "gpt-4o-mini")
    monkeypatch.setenv("OPENROUTER_API_KEY", "router")
    assert provider(None, None, None)[:2] == (OPENROUTER, "router")
    assert provider(OPENAI + "/", None, "abc") == (OPENAI, "direct", "abc")
    with pytest.raises(ValueError, match="RICHUP_API_KEY"):
        provider("http://localhost/v1", None, "abc")


def test_event_rollover():
    async def run():
        harness = AgentHarness(None)
        client = harness.session.client
        try:
            for i in range(1000):
                client._log_event("example", i)
            assert client.events_since(-1)[1][0]["data"] == 999
            harness._observation()
            client._log_event("example", "new-data")
            obs = harness._observation()
            assert [e["data"] for e in obs["new_events"]] == ["new-data"]
            assert "new-data" not in obs["board"]
            assert harness._observation()["new_events"] == []
        finally:
            await harness.session.close()
    asyncio.run(run())


@pytest.mark.parametrize("status,reason", [(200, "max_calls"), (401, "model_http_401")])
def test_episode(tmp_path, status, reason):
    requests = []

    def respond(request):
        requests.append(request)
        return httpx.Response(status, json={
            "choices": [{"message": {"content": '{"action":"roll"}'}}]})

    async def run():
        agent = LLMAgent("demo", "secret", "https://test.invalid/v1", max_calls=1)
        agent._http = httpx.AsyncClient(transport=httpx.MockTransport(respond))
        trace = tmp_path / "run.jsonl"
        harness = AgentHarness(agent, trace_path=trace, poll_s=0)
        session = harness.session
        session.create_and_join = AsyncMock(return_value="private")
        session.wait_for_players = AsyncMock(return_value=2)
        c = session.client
        c.start_game = c.sync = AsyncMock()
        c.roll_dice = AsyncMock(return_value={"ok": True})
        c.game_started.set()
        gs = json.loads(Path(__file__).with_name("sample_game_state.json").read_text())["gameState"]
        gs.update(canPerformTurnActions=True, cubesRolledInTurn=False)
        gs["turnClock"]["turn"]["turnStartedAt"] = c.server_now_ms()
        c.game_state = gs
        c.room = {"id": gs["id"]}
        c.is_player = True
        c.self_player_id = gs["participants"][(gs["currentPlayerIndex"] + 1) % 4]["id"]
        assert await agent.decide(harness._observation()) == {"action": "wait"}
        assert not requests
        c.self_player_id = gs["participants"][gs["currentPlayerIndex"]]["id"]
        try:
            result = await harness.run(fill_bots=False, max_steps=3)
        finally:
            await agent.aclose()
        assert result["aborted"] == reason
        assert c.roll_dice.await_count == int(status == 200)
        assert len(requests) == agent.calls == 1
        req = requests[0]
        assert str(req.url) == "https://test.invalid/v1/chat/completions"
        assert req.headers["authorization"] == "Bearer secret"
        assert "roll_dice" in json.loads(req.content)["messages"][-1]["content"]
        assert "secret" not in trace.read_text()
        assert json.loads(trace.read_text().splitlines()[-1])["data"] == result
        assert c.http.is_closed
    asyncio.run(run())


def test_off_turn_offers_and_timeout():
    async def run():
        agent = LLMAgent("demo")
        agent._complete = AsyncMock(return_value={"action": "wait"})
        harness = AgentHarness(agent)
        c = harness.session.client
        try:
            c.room = {"id": "demo"}
            c.is_player = True
            c.self_player_id = "me"
            c.game_state = {
                "phase": "playing", "currentPlayerIndex": 0,
                "participants": [{"id": "them"}, {"id": "me"}],
                "trades": [{"id": "offer", "recipientId": "me", "initiatorId": "them"}],
            }
            obs = harness._observation()
            assert "confirm_trade" in obs["available_actions"]
            assert "delete_trade" not in obs["available_actions"]
            await agent.decide(obs)
            await agent.decide(obs)
            assert agent.calls == 1
            assert harness._clock_fallback(timed_out=True) is None
            c.game_state["currentPlayerIndex"] = 1
            assert harness._clock_fallback(timed_out=True) == "roll_dice"
            c.game_state["auction"] = {"currentBid": 15}
            assert harness._clock_fallback(timed_out=True) is None
            await agent.decide(harness._observation())
            await agent.decide(harness._observation())
            assert agent.calls == 2
        finally:
            await harness.session.close()
    asyncio.run(run())

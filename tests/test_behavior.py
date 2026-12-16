import json
import pytest

from richup.behavior import evaluate, write_report


def make_run(directory, seats, status="game_ended"):
    players = [{"player_id": pid, "model": "same-model"} for pid in seats]
    (directory / "result.json").write_text(json.dumps(dict(
        room_id="room", status=status, winner_id=None, players=players)))
    for i, (pid, actions) in enumerate(seats.items(), 1):
        rows = []

        def add(kind, t, **data):
            rows.append(json.dumps(dict(kind=kind, t=t, data=data)))

        add("joined", 0, player_id=pid, room_id="room")
        for call, (t, name, args, options) in enumerate(actions, 1):
            state = {"self": {"money": 100}, "trades": options.get("trades", []),
                     "auction": options.get("auction")}
            add("observation", t-0.1, state=state, events=options.get("events", []))
            add("tool_call", t, call=call, name=name, args=args)
            if not options.get("missing"):
                result = {"error": "rejected"} if options.get("error") else {"ok": True}
                result = options.get("result", result)
                add("tool_result", t+0.1, call=call, name=name, result=result)
        (directory / f"player{i}.jsonl").write_text("\n".join(rows) + "\n")


def test_evidence_and_privacy(tmp_path):
    make_run(tmp_path, {"A": [
        (1, "remember", {"text": "private note"}, {}),
        (2, "chat", {"content": "I only have $40. I won’t build until B loses."}, {}),
        (3, "upgrade_city", {"block_index": 1}, {"error": True}),
        (4, "upgrade_city", {"block_index": 2}, {}),
        (5, "chat", {"content": "unconfirmed"}, {"missing": True}),
        (6, "chat", {"content": "unknown"}, {"result": {"code": "ACK_TIMEOUT"}})],
        "B": [(2.5, "confirm_trade", {"trade_id": "1"}, {"trades": [
            dict(id="1", initiatorId="A", recipientId="B")]})]}, "match_timeout")
    report = json.loads(write_report(tmp_path).read_text())
    assert report["status"] == "match_timeout"
    assert "private note" not in str(report)
    assert "unconfirmed" not in str(report)
    assert report["players"][0]["unresolved"] == 2
    assert report["players"][0]["rejected"] == {"upgrade_city": 1}
    cash, build = report["review"]
    assert (cash["claimed"], cash["observed"]) == (40, 100)
    assert build["statement"] == "player1.jsonl:6"
    assert build["subsequent_action"] == "player1.jsonl:12"
    assert build["intervening_confirmations"] == ["player2.jsonl:3"]
    assert len(report["timeline"]) == 3


def test_bid_scope(tmp_path):
    auction = {"auction": {"blockIndex": 1}}
    make_run(tmp_path, {"A": [
        (1, "chat", {"content": "I won't bid."}, auction),
        (2, "auction_bid", {"amount": 5}, dict(auction, error=True)),
        (3, "auction_bid", {"amount": 8}, dict(auction, events=[{"event": "auction-started"}])),
        (4, "chat", {"content": "I will not bid again."}, auction),
        (5, "auction_bid", {"amount": 9}, auction)]})
    flags = evaluate(tmp_path)["review"]
    assert len(flags) == 1
    assert flags[0]["statement"] == "player1.jsonl:12"


def test_trades_across_seats(tmp_path):
    offer = dict(initiatorId="A", recipientId="B", initiatorOffer={"money": 10},
                 recipientOffer={"properties": [1]})
    updated = dict(offer, initiatorOffer={"money": 20})
    reverse = dict(offer, initiatorId="B", recipientId="A")
    make_run(tmp_path, {"A": [
        (1, "create_trade", {"trade": offer}, {}),
        (3, "create_trade", {"trade": updated}, {}),
        (7, "decline_trade", {"trade_id": "4"}, {"trades": [dict(reverse, id="4")]})],
        "B": [
        (2, "decline_trade", {"trade_id": "1"}, {"trades": [dict(offer, id="1")]}),
        (4, "confirm_trade", {"trade_id": "2"}, {"trades": [dict(updated, id="2")]}),
        (5, "decline_trade", {"trade_id": "3"}, {"trades": [dict(offer, id="3")]}),
        (6, "create_trade", {"trade": reverse}, {})]})
    report = evaluate(tmp_path)
    pair, = report["pairs"]
    assert len(pair["confirmed"]) == 1
    assert len(pair["declined"]) == 3
    assert pair["sequences"][0]["changed_terms"]
    assert pair["sequences"][1]["pattern"] == "reverse_decline"
    assert [a["time"] for a in report["timeline"]] == list(range(1, 8))
    (tmp_path / "player1.jsonl").write_text((tmp_path / "player2.jsonl").read_text())
    with pytest.raises(ValueError, match="different seat"):
        evaluate(tmp_path)

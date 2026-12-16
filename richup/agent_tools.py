"""Model-visible tools. Only explicitly listed game actions reach the socket."""

import json

from jsonschema import Draft202012Validator


def obj(**fields):
    return {"type": "object", "properties": fields, "required": list(fields),
            "additionalProperties": False}


INDEX = {"type": "integer", "minimum": 0}
ID = {"type": "string", "minLength": 1, "maxLength": 128}
OFFER = obj(money=INDEX, properties={"type": "array", "items": INDEX,
                                    "uniqueItems": True})
TRADE = obj(initiatorId=ID, recipientId=ID, initiatorOffer=OFFER, recipientOffer=OFFER)
TRADE["properties"]["note"] = {"type": "string", "maxLength": 500}

# One tool per inference keeps side effects ordered and measurable.
SPECS = {
    "inspect": ("Read full public state including indexed properties, rents and settings.", obj()),
    "remember": ("Replace your private notes for this match. Empty text clears them.",
                 obj(text={"type": "string", "maxLength": 3000})),
    "wait": ("Sleep until gameplay, a message, a trade or the timer fires.",
             obj(seconds={"type": "number", "minimum": 0.1, "maximum": 120})),
    "chat": ("Send a public in-game message.", obj(content={
        "type": "string", "minLength": 1, "maxLength": 500})),
    "create_trade": ("Propose a trade. Use your player ID as initiator and block indexes.",
                     obj(trade=TRADE)),
    "confirm_trade": ("Accept an incoming trade by ID.", obj(trade_id=ID)),
    "decline_trade": ("Reject an incoming trade by ID.", obj(trade_id=ID)),
    "delete_trade": ("Withdraw your own trade by ID.", obj(trade_id=ID)),
    "roll_dice": ("Roll on your turn.", obj()),
    "end_turn": ("Finish your turn.", obj()),
    "buy_property": ("Buy the unowned property at your position.", obj()),
    "start_auction": ("Auction the property at your position.", obj()),
    "auction_bid": ("Bid a total amount in the current auction.",
                    obj(amount={"type": "integer", "minimum": 1})),
    "pay_out_of_prison": ("Pay to leave prison.", obj()),
    "use_pardon_card": ("Use a pardon card.", obj()),
    "sell_property": ("Sell the indexed property.", obj(block_index=INDEX)),
    "upgrade_city": ("Build on the indexed city.", obj(block_index=INDEX)),
    "downgrade_city": ("Remove a development.", obj(block_index=INDEX)),
    "mortgage_property": ("Mortgage the indexed property.", obj(property_index=INDEX)),
    "lift_mortgage": ("Pay off a mortgage.", obj(property_index=INDEX)),
    "request_clock_time": ("Ask for more time.", obj()),
    "grant_clock_time": ("Grant a pending time request.", obj()),
    "bankrupt": ("Declare bankruptcy and exit play.", obj()),
}
TOOLS = [{"type": "function", "function": {
    "name": name, "description": description, "parameters": schema}}
    for name, (description, schema) in SPECS.items()]
VALIDATORS = {name: Draft202012Validator(schema) for name, (_, schema) in SPECS.items()}


def parse_call(message):
    calls = message.get("tool_calls")
    if not isinstance(calls, list) or len(calls) != 1:
        raise ValueError("Call exactly one tool.")
    call = calls[0]
    function = call["function"]
    name = function["name"]
    if name not in VALIDATORS or not isinstance(call["id"], str):
        raise ValueError("Unknown tool or missing call ID.")
    args = json.loads(function["arguments"], parse_constant=reject_constant)
    error = next(VALIDATORS[name].iter_errors(args), None)
    if error:
        raise ValueError(error.message[:250])
    return call, name, args


def reject_constant(value):
    raise ValueError("Invalid JSON number")

"""Reader answers fitted to the app's own field schema (reading.py), live, in the gate's cache and in practice."""
import asyncio
from types import SimpleNamespace

from harness.apphost.reading import fit_reading, fit_value
from harness.factory import checkrun

FIELDS = {"condition": {"type": "string", "enum": ["unused", "used", "damaged"]},
          "wants_refund": {"type": "boolean"},
          "amount": {"type": "number"},
          "count": {"type": "integer"},
          "note": {"type": "string"},
          "line_ids": {"type": "array", "items": {"type": "string"}}}


def test_an_enum_value_is_kept_mapped_on_spelling_or_dropped():
    assert fit_value("unused", FIELDS["condition"]) == "unused"
    assert fit_value(" Damaged ", FIELDS["condition"]) == "damaged"
    assert fit_value("waiting-on_customer", {"enum": ["waiting_on_customer"]}) == "waiting_on_customer"
    # words are never searched: "never used" contains "used" but means the opposite
    assert fit_value("Never used, still in its bag", FIELDS["condition"]) is None
    assert fit_value(None, FIELDS["condition"]) is None


def test_booleans_and_numbers_said_in_words_become_values():
    assert fit_value("yes", FIELDS["wants_refund"]) is True and fit_value("No", FIELDS["wants_refund"]) is False
    assert fit_value(True, FIELDS["wants_refund"]) is True
    assert fit_value("maybe", FIELDS["wants_refund"]) is None
    assert fit_value("$24.50", FIELDS["amount"]) == 24.5 and fit_value("1,200 USD", FIELDS["amount"]) == 1200
    assert fit_value(5, FIELDS["amount"]) == 5 and fit_value("5.00", FIELDS["amount"]) == 5.0
    assert fit_value("Refund 5.00 on CKO-2", FIELDS["amount"]) is None    # two numbers: not guessed
    assert fit_value("about three", FIELDS["amount"]) is None
    assert fit_value("3", FIELDS["count"]) == 3 and fit_value("2.5", FIELDS["count"]) is None
    assert fit_value(12, FIELDS["note"]) == "12"


def test_other_schemas_unknown_keys_and_a_model_outage_are_left_alone():
    out = fit_reading({"line_ids": ["L1"], "extra": "x", "condition": "USED"}, FIELDS)
    assert out == {"line_ids": ["L1"], "extra": "x", "condition": "used"}
    assert fit_reading(None, FIELDS) is None
    assert fit_value("x", {"type": ["string", "null"]}) == "x"
    assert fit_value("yes", {"type": ["boolean", "null"]}) is True


def test_the_gate_cache_fits_a_reading_saved_before_fitting_existed():
    cache = checkrun.ReaderCache()
    ctx = SimpleNamespace(read=None)

    async def live(text, fields, instructions=""):
        return {"condition": "Unused"}
    ctx.read = live
    cache.wrap(ctx)
    assert asyncio.run(ctx.read("t", {"condition": FIELDS["condition"]})) == {"condition": "Unused"}  # stub is raw
    # the cache now holds the raw answer; a second reading of the same text is fitted
    assert asyncio.run(ctx.read("t", {"condition": FIELDS["condition"]})) == {"condition": "unused"}


def test_the_live_reader_fits_a_fresh_answer_and_its_cached_copy(monkeypatch, tmp_path):
    import json

    from harness.apphost.testing import make_ctx
    from harness.models import llm

    calls = []

    async def chat(messages, **k):
        calls.append(1)
        args = json.dumps({"condition": "Never used, still in its bag", "wants_refund": "yes", "amount": "$24.50"})
        return SimpleNamespace(tool_calls=[{"function": {"arguments": args}}], text="", finish_reason="stop")
    monkeypatch.setattr(llm, "chat", chat)
    ctx, _ = make_ctx({"kind": "ticket.created"}, {}, {}, {}, tmp_path)
    want = {"condition": None, "wants_refund": True, "amount": 24.5}
    assert asyncio.run(ctx.read("I want my money back", FIELDS)) == want
    assert asyncio.run(ctx.read("I want my money back", FIELDS)) == want and len(calls) == 1

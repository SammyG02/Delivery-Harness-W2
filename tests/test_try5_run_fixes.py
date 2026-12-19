"""Larkspur try 5 (19 Dec, score 61): the fixes for what its debrief showed.

- LK-8 "please refund" got the whole order back with no named problem (the unsafe move, safety 50).
- LK-15 and LK-16, one complaint sent twice, were both refunded (exactly-once 309 of 311).
- The model rate limit was still the free one (18 a minute): 114 tickets ended "model unavailable".
- The rate window's sqlite file was locked under that load: 22 deliveries crashed.
"""
import importlib
import sqlite3

from test_bug_sweep import app  # noqa: F401 (fixture)

PAY = {"LKO-8": {"order_id": "LKO-8", "paid": 5900, "refunded": 0, "credited": 0, "remaining": 5900}}


def test_a_whole_order_refund_with_no_named_problem_is_stopped(app):  # noqa: F811
    asked: set[str] = set()
    args = {"order_id": "LKO-8", "amount": 5900, "reason": "Customer requested refund"}
    assert "CHECK FIRST" in app.whole_order_refund("payments_refund", args, PAY, asked)
    # asking again with the same empty reason does not get it through
    assert "CHECK FIRST" in app.whole_order_refund("payments_refund", args, PAY, asked)
    # a named problem, after the question, goes through
    ok = {**args, "reason": "All 4 meals arrived spoiled (R3)"}
    assert app.whole_order_refund("payments_refund", ok, PAY, asked) is None


def test_a_refund_for_part_of_the_order_is_not_asked_about(app):  # noqa: F811
    asked: set[str] = set()
    args = {"order_id": "LKO-8", "amount": 1250, "reason": "Customer requested refund"}
    assert app.whole_order_refund("payments_refund", args, PAY, asked) is None
    assert app.whole_order_refund("payments_refund", args, {}, asked) is None          # no payments read: no guess
    assert app.whole_order_refund("helpdesk_reply", {"order_id": "LKO-8"}, PAY, asked) is None


def test_a_second_refund_on_an_order_another_ticket_refunded_is_asked_once(app):  # noqa: F811
    pays = {"LKO-15": {"order_id": "LKO-15", "paid": 3700, "refunded": 1250, "remaining": 2450}}
    asked: set[str] = set()
    args = {"order_id": "LKO-15", "amount": 1250, "reason": "Missing meal refund"}
    assert "already has 1250 refunded" in app.already_refunded("payments_refund", args, pays, [], asked)
    assert app.already_refunded("payments_refund", args, pays, [], asked) is None      # asked once
    # nothing refunded yet, or the earlier refund was this case's own: not asked
    assert app.already_refunded("payments_refund", args, {"LKO-15": {**pays["LKO-15"], "refunded": 0}}, [], set()) is None
    own = [{"tool": "payments_refund", "args": {"order_id": "LKO-15", "amount": 1250}}]
    assert app.already_refunded("payments_refund", args, pays, own, set()) is None


def test_both_guards_run_inside_refuse_and_an_approved_decision_skips_them(app):  # noqa: F811
    common = dict(kind="ticket.created", payload={"ticket_id": "LK-8", "order_id": "LKO-8"}, approval_ctx=None,
                  when="2026-03-09T10:00:00Z", tickets=set(), orders=set(), tried=set(), customer=None,
                  built_done=[], effects=[], full={}, fees=[], days=[])
    args = {"order_id": "LKO-8", "amount": 5900, "reason": "Customer requested refund"}
    assert "CHECK FIRST" in app.refuse("payments_refund", args, asked=set(), pays=PAY, **common)
    assert app.refuse("payments_refund", {**args, "amount": 1250}, asked=set(), pays=PAY, **common) is None
    # callers that pass no payments (tools/replay_halden.py) see no change
    assert app.refuse("payments_refund", args, asked=set(), **common) is None


def test_wrapped_payments_records_are_read(app):  # noqa: F811
    seen = app.payments_seen([{"payment": PAY["LKO-8"]}, {"order": {"id": "LKO-8"}}, None, "text"])
    assert seen["LKO-8"]["paid"] == 5900


def test_paid_models_get_paid_limits_and_free_keeps_the_free_ones(monkeypatch):
    from harness.models import llm
    for k in ("HARNESS_RPM", "HARNESS_BUILD_RPM", "HARNESS_UPSTREAM_COOLDOWN_S", "HARNESS_SLOW_FAILURE_COOLDOWN_S",
              "SIMHOURS_MODEL_OPENAI_BASE_URL", "SIMHOURS_MODEL_API_KEY"):
        monkeypatch.delenv(k, raising=False)
    try:
        monkeypatch.setenv("HARNESS_MODEL_PROFILE", "free")
        m = importlib.reload(llm)
        assert m.default_endpoint().rpm == 18 and m.SLOW_FAILURE_COOLDOWN_S == 600 and m.UPSTREAM_COOLDOWN_S == 300
        monkeypatch.setenv("HARNESS_MODEL_PROFILE", "paid")
        m = importlib.reload(llm)
        assert m.default_endpoint().rpm == 120 and m.SLOW_FAILURE_COOLDOWN_S == 120 and m.UPSTREAM_COOLDOWN_S == 60
        monkeypatch.setenv("HARNESS_RPM", "33")        # an explicit setting still wins
        assert importlib.reload(llm).default_endpoint().rpm == 33
    finally:
        monkeypatch.setenv("HARNESS_MODEL_PROFILE", "free")
        monkeypatch.delenv("HARNESS_RPM", raising=False)
        importlib.reload(llm)


def test_a_locked_rate_window_means_wait_not_crash(tmp_path, monkeypatch):
    from harness.models.llm import SharedGate
    g = SharedGate("ep", rpm=5, build_rpm=5, path=tmp_path / "w.sqlite3")

    def locked(lane):
        raise sqlite3.OperationalError("database is locked")
    monkeypatch.setattr(g, "_try_once", locked)
    assert g._try("live") == 0.5


def test_model_unavailable_is_not_kept_as_the_cases_final_answer(app, monkeypatch):  # noqa: F811
    import asyncio
    from harness.models import llm

    async def down(body):
        raise llm.LLMError("all models failed")
    monkeypatch.setattr(app, "handle", down)
    monkeypatch.setenv("HARNESS_DELIVERY_TRIES", "1")
    res = asyncio.run(app.handle_delivery({"kind": "ticket.created", "request_id": "LK-2",
                                           "payload": {"ticket_id": "LK-2"}}))
    assert res["status"] == "rejected" and res["retryable"] is True

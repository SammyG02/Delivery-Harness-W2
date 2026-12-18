"""18 Dec: the contract check scored 0. Sim Hours closed the order phase after its real limit (1 hour; Halden's was 6)
while the harness timed itself by the 2-hour token expiry. One test per step; each failed before its fix."""
from harness.factory import orders


def _view(limit_s):
    return {"run": {"phase": {"id": "order", "title": "Order and build", "real_limit_s": limit_s}}}


def test_the_order_phase_closing_time_is_read_from_the_view():
    assert orders.phase_ends_at(_view(3600), "2026-12-18T06:34:51Z") == "2026-12-18T07:34:51+00:00"
    assert orders.phase_ends_at(_view(21600), "2026-12-16T15:23:08.000Z") == "2026-12-16T21:23:08+00:00"
    assert orders.phase_ends_at({"run": {"phase": {"id": "order"}}}, "2026-12-18T06:34:51Z") is None   # not said
    assert orders.phase_ends_at({"run": {"phase": {"id": "acceptance", "real_limit_s": 600}}},
                                "2026-12-18T06:34:51Z") is None                                    # another phase
    assert orders.phase_ends_at(_view(3600), "") is None


def _product(monkeypatch, data, released=False):
    monkeypatch.setattr(orders.store, "get_product", lambda pid: {"data": data})
    monkeypatch.setattr(orders.store, "versions_of", lambda pid: [{"commit_sha": "abc"}] if released else [])


def test_building_works_to_the_phase_limit_when_it_comes_first(monkeypatch):
    from datetime import datetime, timedelta, timezone
    now = datetime.now(timezone.utc)
    iso = lambda m: (now + timedelta(minutes=m)).isoformat()                                   # noqa: E731
    # the contract check: tokens for 120 minutes, but the phase closes after 60
    _product(monkeypatch, {"expires_at": iso(120), "phase_ends_at": iso(60)})
    left = orders.build_left_s("p")
    assert abs(left - (60 * 60 - orders.PHASE_MARGIN_S)) < 5
    assert orders.round_time_s("p") <= left - orders.GATE_S + 1
    _product(monkeypatch, {"expires_at": iso(120), "phase_ends_at": iso(5)})
    assert orders.out_of_time("p")                                                             # 5 minutes left
    # Halden-like: a 6-hour phase but 2-hour tokens: the tokens decide
    _product(monkeypatch, {"expires_at": iso(120), "phase_ends_at": iso(360)})
    assert abs(orders.build_left_s("p") - (120 * 60 - orders.EXPIRY_MARGIN_S)) < 5
    # after the first release the order phase is over: a change order is not held to it
    _product(monkeypatch, {"expires_at": iso(120), "phase_ends_at": iso(-30)}, released=True)
    assert not orders.out_of_time("p")
    _product(monkeypatch, {})
    assert orders.build_left_s("p") is None and not orders.out_of_time("p")


def test_a_real_client_builds_while_a_round_and_the_gate_still_fit(monkeypatch):
    """No early shortcut to the general app (it skips the gate and is close to the no-app agent): building starts
    whenever one short round and the gate still fit before the release is due; only then does the last resort apply."""
    from datetime import datetime, timedelta, timezone
    now = datetime.now(timezone.utc)
    iso = lambda m: (now + timedelta(minutes=m)).isoformat()                                   # noqa: E731
    _product(monkeypatch, {"expires_at": iso(120), "phase_ends_at": iso(45)})                 # 35 minutes to build
    assert orders.time_to_build("p")
    _product(monkeypatch, {"expires_at": iso(120), "phase_ends_at": iso(25)})                 # 15: no round fits
    assert not orders.time_to_build("p")
    _product(monkeypatch, {"expires_at": iso(480), "phase_ends_at": iso(360)})                # hours
    assert orders.time_to_build("p")
    _product(monkeypatch, {})
    assert orders.time_to_build("p")                                                           # nothing known


def test_writing_the_checks_leaves_time_for_a_round_and_the_gate(monkeypatch):
    from datetime import datetime, timedelta, timezone
    now = datetime.now(timezone.utc)
    iso = lambda m: (now + timedelta(minutes=m)).isoformat()                                   # noqa: E731
    _product(monkeypatch, {"expires_at": iso(480), "phase_ends_at": iso(100)})
    left = orders.build_left_s("p")
    assert abs(orders.examine_time_s("p") - (left - orders.MIN_BUILD_ROUND_S - orders.GATE_S)) < 5
    _product(monkeypatch, {})
    assert orders.examine_time_s("p") is None


def test_the_contract_check_scenario_is_told_apart_from_a_real_client():
    assert orders.is_contract_check({"scenario": {"id": "factory-contract-check", "title": "Factory contract check"}})
    assert not orders.is_contract_check({"scenario": {"id": "larkspur-pantry", "title": "Larkspur Pantry box desk"}})
    assert not orders.is_contract_check({"scenario": {"id": "halden-trail"}})
    assert not orders.is_contract_check({}) and not orders.is_contract_check(None)


def test_a_safe_build_made_before_a_failure_is_shipped_instead_of_the_general_app(monkeypatch, tmp_path):
    """A model outage or the request cap in a later round used to lose the best safe build of an earlier one: the
    error left the build loop, and the general app went out (no gate, close to the no-app agent)."""
    import asyncio
    shipped = []

    async def ship_best(order, product_id, best_ship, info, brief, samples, mold):
        shipped.append(best_ship[0])
        return best_ship[1], {**info, "shipped_best": True}
    monkeypatch.setattr(orders, "_ship_best", ship_best)
    keep = {"best_ship": (38, tmp_path / "b1", {"gate": "38/41"})}
    staging, info = asyncio.run(orders._salvage({"order_id": "o1"}, "p", keep, {"error": "BudgetStop"}, "", {}, {}))
    assert staging == tmp_path / "b1" and info["shipped_best"] and shipped == [38]
    staging, info = asyncio.run(orders._salvage({"order_id": "o1"}, "p", {}, {"error": "x"}, "", {}, {}))
    assert staging is None and info == {"error": "x"}                                          # nothing safe: as before


def test_a_world_reply_with_new_envelope_keys_is_still_opened():
    """18 Dec 10:55: Sim Hours added "scoring" to every reply. The envelope was no longer opened: the view showed no
    people (0 questions), no scenario and no phase limit, and every record reached the app still wrapped."""
    from harness.world import unwrap_envelope
    reply = {"ok": True, "data": {"personas": [{"id": "sam"}], "run": {}}, "error": None, "grade": {}, "scoring": {}}
    assert unwrap_envelope(reply) == ({"personas": [{"id": "sam"}], "run": {}}, None)
    err = {"ok": False, "data": None, "error": {"code": "run_ended", "message": "the run has ended"}, "scoring": {}}
    assert unwrap_envelope(err) == (None, "run_ended: the run has ended")
    record = {"ok": True, "refund_id": "rf_1", "status": "pending"}          # a record, not an envelope
    assert unwrap_envelope(record) == (record, None)
    assert orders.unwrap_view(reply)["personas"] == [{"id": "sam"}]

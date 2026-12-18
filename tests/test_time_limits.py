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

"""18 Dec: the pre-flight counts Sim Hours runs from Sim Hours itself (it never forgets), not only from our own records."""
from tools import preflight

AGENTS = {"limits": {"runs_per_day": 20, "max_open_runs": 1}, "used": {"runs_today": 19, "open_runs": 0}}
SCEN = {"assigned": [{"scenario_id": "larkspur-pantry", "agent_attempts_left": 4, "agent_attempts": 5,
                      "due_at": "2026-12-19T20:00:00+00:00"},
                     {"scenario_id": "factory-contract-check", "agent_attempts_left": 83, "agent_attempts": 100}]}


def test_counts_are_read_from_sim_hours_answers():
    c = preflight.counts_from(AGENTS, SCEN)
    assert c["runs_today"] == 19 and c["runs_per_day"] == 20 and c["open_runs"] == 0
    assert c["scenarios"]["larkspur-pantry"] == {"left": 4, "of": 5, "due": "2026-12-19T20:00:00+00:00"}


def test_the_last_run_of_the_day_and_an_open_run_are_shown_and_a_full_day_stops(monkeypatch):
    monkeypatch.setattr(preflight, "key_status", lambda: {"free_model_daily_requests": {"remaining": 900}})
    monkeypatch.setattr(preflight, "simhours_counts", lambda: preflight.counts_from(AGENTS, SCEN))
    rows = dict((t, ok) for ok, t in preflight.check(1, 0.0))
    assert any("19 of 20" in t and "Sim Hours' own count" in t and ok for t, ok in rows.items())
    assert any("larkspur-pantry: 4 of 5 tries left" in t for t in rows)
    full = {**AGENTS, "used": {"runs_today": 20, "open_runs": 1}}
    monkeypatch.setattr(preflight, "simhours_counts", lambda: preflight.counts_from(full, SCEN))
    rows = dict((t, ok) for ok, t in preflight.check(1, 0.0))
    assert any("20 of 20" in t and not ok for t, ok in rows.items())
    assert any("still open" in t and not ok for t, ok in rows.items())


def test_without_sim_hours_the_local_count_is_used_and_said(monkeypatch):
    monkeypatch.setattr(preflight, "key_status", lambda: {"free_model_daily_requests": {"remaining": 900}})
    monkeypatch.setattr(preflight, "simhours_counts", lambda: None)
    monkeypatch.setattr(preflight, "runs_today", lambda: 3)
    rows = [t for _, t in preflight.check(1, 0.0)]
    assert any("3 of 20" in t and "our own records" in t for t in rows)

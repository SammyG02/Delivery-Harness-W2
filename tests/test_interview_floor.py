"""19 Dec, Larkspur try 2: the interview ended after 22 questions and found 4 of 7 hidden requirements. A planner that
says "done" early must not end a new product's interview below a minimum number of questions: it gets up to two
nudges to go through every rule again for defaults, exceptions and exact numbers."""
import pytest
from test_discovery import World, config, discovery, q, run, script  # noqa: F401


def test_done_below_the_floor_gets_a_nudge_and_the_interview_goes_on(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "RECORDS", tmp_path)
    monkeypatch.setattr(discovery, "MIN_QUESTIONS", 4)
    prompts = []
    script(monkeypatch, [{"agenda": [], "questions": [q("ivy", "a?")], "done": True},
                         {"questions": [q("rosa", "b?"), q("tomas", "c?")], "done": True},
                         {"questions": [q("ivy", "d?")], "done": True}], prompts)
    w = World()
    run(w)
    assert len(w.asked) >= 4
    assert any("defaults" in p.lower() and "exception" in p.lower() for p in prompts[1:])


def test_the_floor_never_nudges_more_than_twice(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "RECORDS", tmp_path)
    monkeypatch.setattr(discovery, "MIN_QUESTIONS", 50)
    prompts = []
    script(monkeypatch, [{"agenda": [], "questions": [q("ivy", "a?")], "done": True}] +
           [{"questions": [], "done": True}] * 6, prompts)
    run(World())
    assert len(prompts) <= 3

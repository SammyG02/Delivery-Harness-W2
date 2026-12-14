import asyncio
import json
from types import SimpleNamespace

from harness.core import config
from harness.factory import discovery
from harness.models import llm

VIEW = {"people": [{"persona_id": "rosa"}, {"persona_id": "tomas"}, {"persona_id": "ivy"}]}


class World:
    def __init__(self):
        self.asked = []

    async def call(self, tool, args, **k):
        assert tool == "ask_person" and len(args["question"]) <= 500
        self.asked.append((args["persona_id"], args["question"]))
        return {"answer": f"answer to {args['question'][:20]}"}


def script(monkeypatch, rounds, prompts=None):
    """Scripted model: one reply per planning call, then a mold."""
    it = iter(rounds)

    async def chat(messages, purpose, **k):
        if purpose == "discovery.mold":
            return SimpleNamespace(text=json.dumps({"rules": []}))
        if prompts is not None:
            prompts.append(messages[-1]["content"])
        nxt = next(it, {"questions": [], "done": True})
        if isinstance(nxt, Exception):
            raise nxt
        return SimpleNamespace(text=json.dumps(nxt))
    monkeypatch.setattr(llm, "chat", chat)


def run(w, order="o1"):
    return asyncio.run(discovery.discover(w, "p", order, "request", "Client", VIEW, [], ""))


def q(pid, text):
    return {"persona_id": pid, "question": text}


def test_limits_are_enforced_in_code(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "RECORDS", tmp_path)
    monkeypatch.setattr(discovery, "MAX_QUESTIONS", 7)
    many = [q("rosa", f"rosa question {i}") for i in range(20)] + [q("ghost", "who?"), q("ivy", "rosa question 1")]
    script(monkeypatch, [{"agenda": [{"persona_id": "rosa", "area": "x"}], "questions": many},
                         {"questions": [q("tomas", "fees?"), q("ivy", "windows?"), q("rosa", "rosa question 0")]},
                         {"questions": [q("tomas", "limits?"), q("ivy", "kits?")]}])
    w = World()
    run(w)
    assert len(w.asked) <= 7                                            # never above the cap
    assert sum(1 for p, _ in w.asked if p == "rosa") <= 4               # per-person cap: ceil(7*0.4)=3, min 4
    assert all(p != "ghost" for p, _ in w.asked)                        # unknown people are never asked
    pairs = [(p, t.lower()) for p, t in w.asked]
    assert len(pairs) == len(set(pairs))                                # no question repeated to the same person
    assert {"tomas", "ivy"} <= {p for p, _ in w.asked}                  # follow-up rounds reached the others


def test_stops_when_done_and_records_agenda(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "RECORDS", tmp_path)
    prompts = []
    script(monkeypatch, [{"agenda": [{"persona_id": "ivy", "area": "returns"}], "questions": [q("ivy", "a?")],
                          "done": True}], prompts)
    w = World()
    run(w)
    assert w.asked == [("ivy", "a?")] and len(prompts) == 1
    assert json.loads((tmp_path / "conversations/p/o1.agenda.json").read_text())["agenda"][0]["area"] == "returns"
    assert "coverage checklist" in prompts[0].lower()


def test_planning_failure_falls_back_to_one_question_per_person(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "RECORDS", tmp_path)
    script(monkeypatch, [llm.LLMError("down"), llm.LLMError("down")])
    w = World()
    run(w)
    assert sorted(p for p, _ in w.asked) == ["ivy", "rosa", "tomas"]


def test_resume_never_asks_again(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "RECORDS", tmp_path)
    script(monkeypatch, [{"agenda": [], "questions": [q("ivy", "a?"), q("rosa", "b?")]}, llm.LLMError("crash")])
    w1 = World()
    run(w1, "o2")
    prompts = []
    script(monkeypatch, [{"questions": [q("ivy", "a?"), q("tomas", "c?")], "done": True}], prompts)
    w2 = World()
    run(w2, "o2")                                                       # same order after a restart
    assert w2.asked == [("tomas", "c?")]                                # "a?" was already answered
    assert "2 of" in prompts[0] and "answer to a?" in prompts[0]        # the plan sees earlier answers


def test_time_cap(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "RECORDS", tmp_path)
    monkeypatch.setattr(discovery, "TIME_CAP_S", -1)
    script(monkeypatch, [{"questions": [q("ivy", "a?")]}])
    w = World()
    run(w)
    assert w.asked == []

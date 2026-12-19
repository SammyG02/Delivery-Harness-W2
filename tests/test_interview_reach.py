"""19 Dec, Larkspur try 2: the interview stopped after 22 questions although every planning call succeeded.
Sim Hours' people repeat a stock answer when a question misses their topics; our filter then treated them as
"stale" and dropped nearly every new question. Roisin said "Ask me about anything specific": the topic became
"anything specific", no question could contain it, and she was never asked again. Declan's "what goes in a box"
was dropped as too long. When every proposal was filtered out, the interview ended."""
from harness.factory import discovery as d


class Conv:
    def __init__(self, log):
        self.log = log


def e(pid, q, a, rnd=1):
    return {"persona_id": pid, "question": q, "answer": a, "round": rnd, "error": None}


def test_a_phrase_that_starts_with_a_generic_word_is_not_a_topic():
    assert d._topics("anything specific") == []
    assert d._topics("anything else") == []


def test_a_what_goes_in_phrase_keeps_its_noun():
    assert "box" in d._topics("the kitchen, cutoffs or what goes in a box")


def test_a_person_with_no_usable_topic_is_not_blocked():
    a = "We want every customer sorted the same day. Ask me about anything specific."
    conv = Conv([e("roisin", "Which topics should we ask you about?", a, 0),
                 e("roisin", "What is the exact rule on anything specific?", a)])
    out = d.accept([{"persona_id": "roisin", "question": "How should a complaint about a late box be answered?"}],
                   conv, {"roisin"}, 5, 10)
    assert out and out[0]["persona_id"] == "roisin"


def test_a_stale_person_still_gets_questions_on_a_word_of_their_topics():
    a = "Ask me about the kitchen, cutoffs or what goes in a box."
    conv = Conv([e("declan", "Which topics?", a, 0), e("declan", "What is the exact rule on kitchen?", a)])
    ok = d.accept([{"persona_id": "declan", "question": "Which meals can never go in the same box for allergy customers?"}],
                  conv, {"declan"}, 5, 10)
    assert ok
    off = d.accept([{"persona_id": "declan", "question": "How are office invoices paid?"}], conv, {"declan"}, 5, 10)
    assert off == []


def test_tool_topics_come_from_the_world_tools_that_change_things():
    tools = [{"name": n} for n in ("view", "ask_person", "helpdesk_get_ticket", "orders_search", "policy_read",
                                   "orders_subscription_skip", "orders_update_address", "payments_issue_credit",
                                   "helpdesk_merge", "kitchen_file_packing_report", "mark_build_complete")]
    t = d.tool_topics(tools)
    assert {"subscription skip", "update address", "issue credit", "merge", "file packing report"} <= set(t)
    assert not any(x in t for x in ("view", "ask person", "get ticket", "search", "read", "build complete"))


def test_when_every_proposal_is_filtered_the_world_topics_are_asked_instead():
    a = "Ask me about refunds, credits or invoices."
    conv = Conv([e("aoife", "Which topics?", a, 0), e("aoife", "What is the exact rule on refunds?", a),
                 e("roisin", "Which topics?", "We want every customer sorted the same day.", 0)])
    tools = [{"name": "orders_subscription_skip"}, {"name": "payments_issue_credit"}]
    qs = d.topic_questions(tools, conv, {"aoife", "roisin"}, 10, 10)
    asked = {(q["persona_id"], q["question"]) for q in qs}
    assert ("roisin", "What is the exact rule on subscription skip?") in asked
    assert ("aoife", "What is the exact rule on issue credit?") in asked        # "credit" is one of her topics
    assert ("aoife", "What is the exact rule on subscription skip?") not in asked

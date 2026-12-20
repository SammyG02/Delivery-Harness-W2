"""tools/trace.py: a mold rule with no source and no marked default, a default without a reason, or a decision
without a reason is reported as a problem (and `--check` fails on it)."""
import yaml

from tools import trace


def _mold(tmp_path, rules, decisions):
    f = tmp_path / "molds" / "shop-x" / "1.0.0.yaml"
    f.parent.mkdir(parents=True)
    f.write_text(yaml.safe_dump({"rules": rules, "decisions": decisions}))
    return f


def test_a_well_formed_mold_has_no_problems(tmp_path):
    f = _mold(tmp_path, [{"id": "R1", "text": "Refunds over 300 need approval.", "source": "aoife", "default": False},
                         {"id": "R2", "text": "Pause for one week.", "source": "default", "default": True,
                          "reason": "no one said how long"}],
              [{"decision": "Hand off disputes", "default": True, "reason": "safer"}])
    text, problems = trace.molds_md([f])
    assert problems == [] and "Problems found: 0" in text


def test_unsourced_rules_and_reasonless_defaults_and_decisions_are_problems(tmp_path):
    f = _mold(tmp_path, [{"id": "R1", "text": "Something."},
                         {"id": "R2", "text": "Pause for one week.", "default": True}],
              [{"decision": "Hand off disputes", "default": True}])
    _, problems = trace.molds_md([f])
    assert len(problems) == 3
    assert any("R1: no source" in p for p in problems) and any("R2: default without a reason" in p for p in problems)
    assert any("decision without a reason" in p for p in problems)

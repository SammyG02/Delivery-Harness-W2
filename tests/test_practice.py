"""Practice cases: the builder sees a few solved cases; the gate never counts them, and no hidden check leaks."""
import json

from harness.core import config
from harness.factory import builder, examiner


def c(cid, rule, **k):
    return {"id": cid, "rules": [rule], "steps": [{"delivery": {"kind": "ticket.created"}, "expect": {}}], "fixtures": {}, "working": "w", **k}


def test_one_practice_case_per_rule_that_keeps_a_hidden_check():
    checks = [c("a1", "R1"), c("a2", "R1"), c("b1", "R2"), c("d1", "R3", set_aside=["x"]), c("d2", "R3")]
    examiner.mark_practice(checks)
    assert [x["id"] for x in checks if x.get("practice")] == ["a1"]      # R2 and R3 have one usable check: hidden
    checks += [c("e1", "R5"), c("e2", "R5")]
    examiner.mark_practice(checks)                                       # after a change: nothing hidden is opened
    assert [x["id"] for x in checks if x.get("practice")] == ["a1"]
    shown = examiner.practice(checks)
    assert len(shown) == 1 and "id" not in shown[0]
    checks[0]["superseded_by"] = "change-1"
    assert examiner.practice(checks) == []


def test_the_builder_gets_the_practice_cases_and_the_gate_skips_them(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "DATA", tmp_path)
    _, wd = builder.prepare("p", {"rules": []}, [], {}, [], None, None, practice=[{"title": "open case"}])
    assert "open case" in builder.first_message(wd)[0]
    _, wd = builder.prepare("p", {"rules": []}, [], {}, [], None, None)
    assert not (wd / "PRACTICE.json").exists()

    import subprocess
    import sys
    stage = tmp_path / "stage"
    (stage / "app").mkdir(parents=True)
    (stage / "mold").mkdir()
    (stage / "app" / "__init__.py").write_text("")
    (stage / "app" / "handlers.py").write_text(builder.STUB)
    (stage / "mold" / "mold.yaml").write_text("rules: []")
    (tmp_path / "checks.json").write_text(json.dumps([c("open", "R1", practice=True), c("hidden", "R1")]))
    (tmp_path / "tools.json").write_text("[]")
    subprocess.run([sys.executable, "-m", "harness.factory.checkrun", str(stage), str(tmp_path / "checks.json"),
                    str(tmp_path / "tools.json"), str(tmp_path / "out.json")], cwd=config.ROOT, check=True)
    out = json.loads((tmp_path / "out.json").read_text())
    assert [r["id"] for r in out["results"]] == ["hidden"] and out["complete"]

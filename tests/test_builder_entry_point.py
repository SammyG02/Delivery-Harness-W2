"""19 Dec, Larkspur tries 3 and 4: three different builders (Nemotron, DeepSeek, Claude Haiku) all passed 0 of 18
checks. Each wrote its logic in other files but left app/handlers.py as the placeholder that answers
"deferred: not built yet", so every check saw "deferred" and no action. The builder must not finish while the
entry point is still the placeholder."""
from harness.factory import builder
from harness.factory.builder import BuildResult


def _wd(tmp_path, handlers):
    (tmp_path / "app").mkdir()
    (tmp_path / "app" / "handlers.py").write_text(handlers)
    return tmp_path


def test_finish_is_refused_while_handlers_is_the_placeholder(tmp_path):
    wd = _wd(tmp_path, builder.STUB)
    res = BuildResult("b", wd, False, "")
    out = builder._do(wd, "finish", {"summary": "done"}, res)
    assert "REFUSED" in out and "handlers.py" in out and not res.finished


def test_finish_is_accepted_once_handlers_calls_the_logic(tmp_path):
    wd = _wd(tmp_path, "from harness.apphost import Ctx\nfrom app.decide import run\n\n\nasync def handle(ctx: Ctx) -> dict:\n    return await run(ctx)\n")
    res = BuildResult("b", wd, False, "")
    assert builder._do(wd, "finish", {"summary": "done"}, res) == "ok" and res.finished

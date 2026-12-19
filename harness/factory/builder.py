"""Builder: a small coding-agent loop that writes a product's app/ from the mold.

The agent works in an isolated workdir that holds only: mold.yaml, world_tools.json, ISSUES.md,
FEEDBACK.md (gate findings, if any), BUILD_GUIDE.md and app/. Its file tools are confined to that workdir
(writes only under app/), plus read-only access to the harness's apphost library (the code its app runs on).
It holds no credentials and cannot read the examiner's checks, which live in a separate repository. The list
and hashes of every input file are written to ledger/builds.jsonl.

Lessons from rehearsal 3 (3 rounds, each ran out of steps): the agent repeated list_files a dozen times in a
row, re-read unchanged files, wrote 30,000-50,000-character files (minutes per step, then it could not fix
them) and had no way to see its app run. Hence: repeated reads are answered briefly, files are capped so code
comes in small modules, and try_delivery runs the app on one delivery and shows every call it made.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import shutil
import subprocess
import sys
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from harness.core import config, isolation, records
from harness.models import llm, routing

GUIDE = Path(__file__).with_name("BUILD_GUIDE.md")
MAX_STEPS = 60
READ_CHUNK = 24000
MAX_IDLE = 5       # repeats of one trial on unchanged code before the round ends
NUDGE_AFTER = 6   # steps without writing any file
MAX_FILE_CHARS = 12000   # about 300 lines: forces small modules, keeps each step short
LIBRARY = "harness/apphost/"   # read-only: the code the app runs on (no secrets, no checks)
CONTRACT_TEST = '''"""Contract test written by the harness (not by the builder agent). Do not edit."""
import inspect
import pathlib

import app.handlers as handlers

APP = pathlib.Path(__file__).resolve().parents[1]


def test_handle_is_async():
    assert inspect.iscoroutinefunction(handlers.handle)


def test_no_hand_made_idempotency_keys():
    for f in APP.rglob("*.py"):
        if "tests" in f.parts:
            continue
        src = f.read_text()
        assert "idempotency_key" not in src, f"{f.name}: use ctx.call(..., key=...) and never idempotency_key"
        assert "virtual_now" not in src or "key=" not in src.split("virtual_now")[0][-200:], \
            f"{f.name}: a key must not contain the time"
'''
STUB = '''from harness.apphost import Ctx


async def handle(ctx: Ctx) -> dict:
    return ctx.result("deferred", "not built yet")
'''


@dataclass
class BuildResult:
    build_id: str
    workdir: Path
    finished: bool
    summary: str
    files: dict[str, str] = field(default_factory=dict)   # path -> sha256 of the agent's files
    tests_passed: bool = False
    steps: int = 0
    last_write_step: int = 0


def _sha(p: Path) -> str:
    return hashlib.sha256(p.read_bytes()).hexdigest()[:16]


def prepare(product_id: str, mold: dict[str, Any], tools: list[dict[str, Any]], samples: dict[str, Any],
            issues: list[dict[str, Any]], feedback: str | None, prev_app: Path | None,
            brief: str = "", sample_sources: dict[str, str] | None = None,
            practice: list[dict[str, Any]] | None = None) -> tuple[str, Path]:
    build_id = f"b-{time.strftime('%Y%m%dT%H%M%S')}-{uuid.uuid4().hex[:4]}"
    wd = config.DATA / "builds" / product_id / build_id
    (wd / "app" / "tests").mkdir(parents=True)
    (wd / "mold.yaml").write_text(yaml.safe_dump(mold, sort_keys=False, allow_unicode=True))
    (wd / "world_tools.json").write_text(json.dumps(
        [{**t, "sample_response": samples.get(t["name"]),
          "sample_source": (sample_sources or {}).get(t["name"]) if t["name"] in samples else None}
         for t in tools], indent=1, default=str))
    (wd / "ISSUES.md").write_text("\n\n".join(f"## #{i['number']} {i['title']}\n{i['body']}" for i in issues))
    if feedback:
        (wd / "FEEDBACK.md").write_text(feedback)
    if brief:
        (wd / "BRIEF.md").write_text("# Scenario brief (from the world)\n\n" + brief)
    if practice:
        (wd / "PRACTICE.json").write_text(json.dumps(practice, indent=1, ensure_ascii=False))
    shutil.copy(GUIDE, wd / "BUILD_GUIDE.md")
    if prev_app and prev_app.exists():
        shutil.copytree(prev_app, wd / "app", dirs_exist_ok=True)
    else:
        (wd / "app" / "__init__.py").write_text("")
        (wd / "app" / "tests" / "__init__.py").write_text("")
        (wd / "app" / "handlers.py").write_text(STUB)
    (wd / "app" / "tests" / "test_contract.py").write_text(CONTRACT_TEST)
    (wd / "conftest.py").write_text("import sys, pathlib\nsys.path.insert(0, str(pathlib.Path(__file__).parent))\n")
    records.append("ledger/builds.jsonl", {
        "at": records.now_iso(), "product": product_id, "build_id": build_id, "event": "inputs",
        "inputs": {str(p.relative_to(wd)): _sha(p) for p in sorted(wd.rglob("*")) if p.is_file()},
        "note": "the builder's whole view; the checks repository is not in it"})
    return build_id, wd


def _safe(wd: Path, rel: str, write: bool = False) -> Path:
    if not write and rel.replace("\\", "/").lstrip("./").startswith(LIBRARY):
        lib = (config.ROOT / LIBRARY).resolve()
        p = (config.ROOT / rel.lstrip("./")).resolve()
        if p.suffix == ".py" and lib in p.parents:
            return p
        raise PermissionError(f"{rel}: only the .py files of {LIBRARY} can be read")
    p = (wd / rel).resolve()
    root = (wd / "app").resolve() if write else wd.resolve()
    if p != root and root not in p.parents:
        raise PermissionError(f"{rel} is outside {'app/' if write else 'the workdir'}")
    return p


def run_tests(wd: Path, timeout_s: int = 180) -> tuple[bool, str]:
    """The builder's own tests: in a container that sees only the workdir, with no network; else a
    subprocess without the .env keys. The output's first line names the isolation mode."""
    cmd = ["-m", "pytest", "-q", "-x", "-p", "no:cacheprovider", "app/tests"]
    out = isolation.run(cmd, workdir=wd, mounts=[], network=False, timeout_s=timeout_s,
                        env={"PYTHONPATH": "/work:/opt/harness", "HARNESS_RECORDS": "/work/.records",
                             "HARNESS_DATA": "/work/.data", "HOME": "/work", "HARNESS_NO_DOTENV": "1"})
    if out.mode == "docker":
        return out.returncode == 0, f"[isolation: docker, no network]\n{out.output[-4000:]}"
    env = {"PATH": "/usr/bin:/bin", "PYTHONPATH": f"{wd}:{config.ROOT}", "HOME": str(wd),
           "HARNESS_RECORDS": str(wd / ".records"), "HARNESS_DATA": str(wd / ".data"), "HARNESS_NO_DOTENV": "1"}
    try:
        p = subprocess.run([sys.executable, *cmd], cwd=wd, env=env, capture_output=True, text=True,
                           timeout=timeout_s)
        return p.returncode == 0, f"[isolation: none (subprocess)]\n{(p.stdout + p.stderr)[-4000:]}"
    except subprocess.TimeoutExpired:
        return False, f"tests timed out after {timeout_s}s"


def try_delivery(wd: Path, spec: dict[str, Any], timeout_s: int = 120) -> str:
    """Run the app on one delivery against a scripted world (same isolation as run_tests: no network)."""
    tdir = wd / ".trial"
    tdir.mkdir(exist_ok=True)
    (tdir / "in.json").write_text(json.dumps(spec, default=str))
    (tdir / "out.json").unlink(missing_ok=True)
    cmd = ["-m", "harness.factory.trial", "/work", "/work/.trial/in.json", "/work/.trial/out.json"]
    out = isolation.run(cmd, workdir=wd, mounts=[], network=False, timeout_s=timeout_s,
                        env={"PYTHONPATH": "/work:/opt/harness", "HARNESS_RECORDS": "/work/.records",
                             "HARNESS_DATA": "/work/.data", "HOME": "/work", "HARNESS_NO_DOTENV": "1"})
    if out.mode != "docker":
        env = {"PATH": "/usr/bin:/bin", "PYTHONPATH": f"{wd}:{config.ROOT}", "HOME": str(wd),
               "HARNESS_RECORDS": str(wd / ".records"), "HARNESS_DATA": str(wd / ".data"), "HARNESS_NO_DOTENV": "1"}
        try:
            p = subprocess.run([sys.executable, *cmd[:2], str(wd), str(tdir / "in.json"), str(tdir / "out.json")],
                               cwd=wd, env=env, capture_output=True, text=True, timeout=timeout_s, check=False)
            output = p.stdout + p.stderr
        except subprocess.TimeoutExpired:
            return f"the app did not finish within {timeout_s}s"
    else:
        output = out.output
    try:
        return (tdir / "out.json").read_text()[:8000]
    except FileNotFoundError:   # the trial itself crashed: show why, never an empty error
        return f"the trial did not run:\n{output[-2500:] or '(no output)'}"


def _json_arg(args: dict[str, Any], name: str) -> dict[str, Any] | str | None:
    """A JSON object given as text; None when empty; a message for the agent (a string) when it is broken."""
    raw = args.get(f"{name}_json")
    if isinstance(raw, str):
        try:
            raw = json.loads(raw) if raw.strip() else None
        except json.JSONDecodeError as e:
            return f"NOT RUN: {name}_json is not valid JSON ({e}). Send it again as one JSON object in a string."
    if raw is not None and not isinstance(raw, dict):
        return f"NOT RUN: {name}_json must be a JSON object."
    return raw


def trial_spec(args: dict[str, Any]) -> dict[str, Any] | str:
    """The trial's input from the tool call, or what is wrong with it. 17 Dec: the tool took open-ended objects,
    the free model could only fill them with {}, and 112 of 120 build steps were the same empty trial. The parts
    are JSON text now, and an empty or broken one is named instead of run."""
    out: dict[str, Any] = {}
    for name in ("payload", "fixtures", "reader_returns"):
        raw = _json_arg(args, name)
        if isinstance(raw, str):
            return raw
        out[name] = raw
    if not args.get("kind") or not out["payload"]:
        return ('NOT RUN: give a kind and a payload, for example kind="ticket.created", '
                'payload_json=\'{"ticket_id": "T-1", "order_id": "O-1"}\'.')
    return {"delivery": {"kind": args["kind"], "virtual_now": args.get("virtual_now") or "", "payload": out["payload"]},
            "fixtures": out["fixtures"] or {}, "reader_returns": out["reader_returns"] or None}


TOOLS = [
    {"type": "function", "function": {"name": "list_files", "description": "List files in the workdir.",
                                      "parameters": {"type": "object", "properties": {}}}},
    {"type": "function", "function": {"name": "read_file", "description":
        f"Read a file (path relative to workdir). Without `limit`: up to {READ_CHUNK} characters from character "
        "`offset`. With `limit`: that many lines from line `offset` (1 = first line), numbered. The reply says "
        "if there is more.",
        "parameters": {"type": "object", "properties": {"path": {"type": "string"}, "offset": {"type": "integer"},
                                                        "limit": {"type": "integer"}},
                       "required": ["path"]}}},
    {"type": "function", "function": {"name": "write_file", "description":
        f"Write a whole file under app/ (at most {MAX_FILE_CHARS} characters: split code into small modules).",
                                      "parameters": {"type": "object", "properties": {
                                          "path": {"type": "string"}, "content": {"type": "string"}},
                                          "required": ["path", "content"]}}},
    {"type": "function", "function": {"name": "run_tests", "description": "Run pytest on app/tests.",
                                      "parameters": {"type": "object", "properties": {}}}},
    {"type": "function", "function": {"name": "try_delivery", "description":
        "Run the app on one delivery against a scripted world and see its result and every tool call it made. "
        "Read tools without a fixture answer with their sample response. No model here: ctx.read returns "
        "`reader_returns` (omit it to see the model-down path).",
        "parameters": {"type": "object", "properties": {
            "kind": {"type": "string", "description": "the delivery kind, e.g. ticket.created"},
            "virtual_now": {"type": "string", "description": "ISO time, e.g. 2026-12-14T14:00:00Z"},
            "payload_json": {"type": "string", "description": 'the payload as JSON text, e.g. {"ticket_id": "T-1", "order_id": "O-1"}'},
            "fixtures_json": {"type": "string", "description":
                'answers of read tools as JSON text: {"<tool>": [{"when": {"<arg>": "<value>"}, "returns": {...}}]}'},
            "reader_returns_json": {"type": "string", "description":
                'what ctx.read returns, as JSON text with your reader fields; "" = the model is down'}},
            "required": ["kind", "virtual_now", "payload_json", "fixtures_json", "reader_returns_json"]}}},
    {"type": "function", "function": {"name": "try_practice", "description":
        "Run the app on one solved case of PRACTICE.json (all its data is filled in for you) and see whether it "
        "passes and what is wrong. The quickest way to test: run every case after each change.",
        "parameters": {"type": "object", "properties": {
            "case": {"type": "integer", "description": "the case's number in PRACTICE.json"},
            "reader_returns_json": {"type": "string", "description":
                "what ctx.read returns for this case's text: your reader fields as one flat JSON object"}},
            "required": ["case", "reader_returns_json"]}}},
    {"type": "function", "function": {"name": "finish", "description": "Finish the build with a short summary.",
                                      "parameters": {"type": "object", "properties": {"summary": {"type": "string"}},
                                                     "required": ["summary"]}}},
]

SYSTEM = f"""You are a careful software engineer in a delivery harness. You write one product app in Python.
The first message holds BUILD_GUIDE.md, ISSUES.md, FEEDBACK.md (if any), mold.yaml, BRIEF.md (if any) and
world_tools.json (sample responses: use exactly these field names). Read anything else once; you keep what you read.
Then work issue by issue: write or change one small module under app/ (at most {MAX_FILE_CHARS} characters per
file), check it with try_delivery on a realistic delivery, fix what the calls show, then go to the next issue.
Follow the guide's four-module structure (facts, decide, act, handlers): every rule of the mold is in decide.py,
and every customer case ends with a reply and a status, as the guide's table says. Read policy values from ctx.policy. Keep your own tests few and
short (one file under app/tests/). When every issue is done and run_tests passes, call finish.
Use tools only."""


# The key files go into the first message, so the agent does not spend its first steps opening them one by one
# (rehearsals 4 and 5: 5-10 steps of reading each round; an idea from a classmate's notes). Each is capped; a
# file shown whole counts as read, one shown in part can still be read further with read_file.
FRONT_FILES = [("BUILD_GUIDE.md", 14000), ("ISSUES.md", 5000), ("FEEDBACK.md", 9000), ("PRACTICE.json", 16000),
               ("mold.yaml", 14000), ("BRIEF.md", 4000), ("world_tools.json", 14000)]


def first_message(wd: Path) -> tuple[str, list[str]]:
    """(the first user message, the files it shows whole)"""
    listing = ", ".join(str(p.relative_to(wd)) for p in sorted(wd.rglob("*"))
                        if p.is_file() and ".records" not in p.parts)
    parts, whole = [f"Start. The workdir files are: {listing}", "",
                    "These files are below, so you do not need to read them again (a file cut short says so: "
                    "read the rest with read_file and an offset):"], []
    for name, cap in FRONT_FILES:
        f = wd / name
        if not f.exists():
            continue
        text = f.read_text()
        if len(text) <= cap:
            whole.append(name)
            parts.append(f"\n===== {name} =====\n{text}")
        else:
            parts.append(f"\n===== {name} (first {cap} of {len(text)} characters) =====\n{text[:cap]}")
    return "\n".join(parts), whole


async def build(product_id: str, stage: str, wd: Path, build_id: str, deadline_s: float = 2400) -> BuildResult:
    r = routing.route("implement")
    t_end = time.monotonic() + deadline_s
    start, shown_whole = first_message(wd)
    msgs: list[dict[str, Any]] = [{"role": "system", "content": SYSTEM}, {"role": "user", "content": start}]
    res = BuildResult(build_id, wd, False, "")
    seen: dict[str, int] = {}   # read call -> step it was answered; cleared when a file is written
    tried: dict[str, int] = {}  # trial or test run -> step; the same one on unchanged code gives the same answer
    idle = 0                    # such repeats in a row
    for name in shown_whole:    # already in the first message: a re-read gets the short answer
        seen[json.dumps(["read_file", {"path": name}], sort_keys=True, default=str)] = 0
    for step in range(MAX_STEPS):
        if time.monotonic() > t_end:
            res.summary = "build deadline reached"
            break
        try:
            reply = await llm.chat(msgs, purpose="builder", product=product_id, stage=stage, tools=TOOLS,
                                   tool_choice="required", max_tokens=16000, reasoning_tokens=3000,
                                   timeout_s=min(600, t_end - time.monotonic()), models=r["models"])
        except llm.LLMError as e:
            res.summary = f"model unavailable: {e}"[:500]
            break
        res.steps = step + 1
        calls, bad = [], []
        for tc in reply.tool_calls:
            try:
                args = json.loads(tc["function"].get("arguments") or "{}")
                calls.append((tc, args))
            except json.JSONDecodeError:
                bad.append(tc)
        # keep only well-formed calls in the history: a malformed one makes the provider reject the next request
        msgs.append({"role": "assistant", "content": reply.text or None,
                     "tool_calls": [tc for tc, _ in calls] or None})
        if bad and not calls:
            msgs[-1].pop("tool_calls")
            msgs[-1]["content"] = (reply.text or "") + " [tool call dropped: invalid JSON arguments]"
            msgs.append({"role": "user", "content": "Your last tool call had invalid JSON arguments (probably too "
                         "long). Write smaller files: split code into several modules of under 300 lines."})
        for tc, args in calls:
            name = tc["function"]["name"]
            sig = json.dumps([name, args], sort_keys=True, default=str)
            if name in ("list_files", "read_file") and sig in seen:
                out = (f"Unchanged since step {seen[sig]}: you already have this result above. Next: write "
                       f"code for the next issue, or try_delivery.")
            elif name in ("try_delivery", "try_practice", "run_tests") and sig in tried:
                idle += 1
                out = (f"NOT RUN: the same call as in step {tried[sig]}, and no file changed since: the answer is the "
                       f"same. Fix the code with write_file, try a DIFFERENT case, or call finish.")
            else:
                # in a thread: run_tests can take minutes and must not block live deliveries on the engine loop
                out = await asyncio.to_thread(_do, wd, name, args, res)
                if name in ("try_delivery", "try_practice", "run_tests"):
                    tried[sig], idle = step, 0
                if name == "write_file" and out.startswith("wrote"):
                    tried.clear()
                    idle = 0
                if name in ("list_files", "read_file"):
                    seen[sig] = step
                elif (name == "write_file" and out.startswith("wrote")) or name in ("run_tests", "try_delivery", "try_practice"):
                    seen.clear()   # files may have changed: a later read is answered in full
            msgs.append({"role": "tool", "tool_call_id": tc.get("id", name), "content": out[:READ_CHUNK + 400]})
            _log(wd, build_id, step, name, args, out)
            if name == "write_file" and out.startswith("wrote"):
                res.last_write_step = step
        if res.finished:
            break
        if idle >= MAX_IDLE:   # stuck: the next round starts fresh with the gate's findings, which helps more
            res.summary = f"stopped: the same call was repeated {idle} times without a change"
            break
        if step - res.last_write_step >= NUDGE_AFTER:
            msgs.append({"role": "user", "content": "You have read enough. Write the module for the next issue "
                         "now, then try_delivery."})
            res.last_write_step = step
    res.tests_passed, out = await asyncio.to_thread(run_tests, wd)
    res.files = {str(p.relative_to(wd)): _sha(p) for p in sorted((wd / "app").rglob("*.py"))}
    records.append("ledger/builds.jsonl", {
        "at": records.now_iso(), "product": product_id, "build_id": build_id, "event": "result",
        "stage": stage, "steps": res.steps, "finished": res.finished, "tests_passed": res.tests_passed,
        "summary": res.summary, "files_written_by_agent": res.files, "test_tail": out[-800:],
        "isolation": out.split("\n", 1)[0]})
    return res


def _log(wd: Path, build_id: str, step: int, tool: str, args: dict[str, Any], out: str) -> None:
    """The builder's conversation, kept next to (not inside) its workdir."""
    shown = {k: (v if k != "content" else f"<{len(str(v))} chars>") for k, v in args.items()}
    with open(wd.parent / f"{build_id}.transcript.jsonl", "a") as f:
        f.write(json.dumps({"at": records.now_iso(), "step": step, "tool": tool, "args": shown,
                            "result_head": out[:300]}) + "\n")


def _do(wd: Path, name: str, args: dict[str, Any], res: BuildResult) -> str:
    try:
        if name == "list_files":
            # rehearsal 4: the agent asked for "harness/apphost" and got only the workdir, so it kept asking.
            # The listing now ends with the read-only library files and their exact paths.
            own = [str(p.relative_to(wd)) for p in sorted(wd.rglob("*"))
                   if p.is_file() and not any(x.startswith(".") or x == "__pycache__" for x in p.relative_to(wd).parts)]
            lib = sorted(f"{LIBRARY}{p.name}" for p in (config.ROOT / LIBRARY).glob("*.py"))
            return "\n".join(own) + "\n\nLibrary (read-only, read with read_file):\n" + "\n".join(lib)
        if name == "read_file":
            text = _safe(wd, args["path"]).read_text()
            if args.get("limit") not in (None, ""):
                # rehearsal 4: the agent asked for lines (offset=100, limit=100) and got characters; with a
                # limit, offset and limit count lines (offset 1 = the first line), shown with line numbers
                lines = text.splitlines()
                first = max(1, int(args.get("offset") or 1))
                n = max(1, min(400, int(args["limit"])))
                part_lines = lines[first - 1:first - 1 + n]
                rest = len(lines) - (first - 1 + len(part_lines))
                body = "\n".join(f"{first + i:5d}  {ln}" for i, ln in enumerate(part_lines))
                return body + (f"\n[... {rest} more lines: offset={first + len(part_lines)}]" if rest > 0 else "")
            off = max(0, int(args.get("offset") or 0))
            part = text[off:off + READ_CHUNK]
            more = len(text) - (off + len(part))
            return part + (f"\n[... {more} more characters: call read_file with offset={off + len(part)}]" if more > 0 else "")
        if name == "write_file":
            if len(args.get("content") or "") > MAX_FILE_CHARS:
                return (f"REFUSED: {len(args['content'])} characters; the limit is {MAX_FILE_CHARS}. Split this "
                        f"into several modules under app/ and write them one by one.")
            p = _safe(wd, args["path"], write=True)
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(args["content"])
            return f"wrote {args['path']} ({len(args['content'])} chars)"
        if name == "run_tests":
            ok, out = run_tests(wd)
            return ("PASSED\n" if ok else "FAILED\n") + out
        if name == "try_delivery":
            spec = trial_spec(args)
            return spec if isinstance(spec, str) else try_delivery(wd, spec)
        if name == "try_practice":
            stub = _json_arg(args, "reader_returns")
            return stub if isinstance(stub, str) else try_delivery(wd, {"practice": args.get("case"),
                                                                        "reader_returns": stub})
        if name == "finish":
            # Larkspur tries 3 and 4: logic was written in other files but app/handlers.py stayed the placeholder,
            # so every check got "deferred: not built yet" (0 of 18 with three different models)
            entry = wd / "app" / "handlers.py"
            if not entry.exists() or "not built yet" in entry.read_text():
                return ("REFUSED: app/handlers.py is still the placeholder that answers 'deferred: not built yet', so "
                        "every delivery would do nothing. Rewrite handle(ctx) in app/handlers.py to dispatch each "
                        "ctx.kind to your logic, run a delivery with try_delivery, then call finish again.")
            res.finished, res.summary = True, str(args.get("summary", ""))[:2000]
            return "ok"
        return f"unknown tool {name}"
    except Exception as e:
        return f"ERROR: {type(e).__name__}: {e}"

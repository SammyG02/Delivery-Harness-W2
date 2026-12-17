"""Run one built Halden app on the client brief's ten solved examples (bench/halden_examples.json).

    python -m tools.bench_app <folder with app/ and mold/mold.yaml (or a builder workdir)>

These answers come from the client, not from a model, so they show whether an app is really right and whether the
examiner's checks agree with the truth. They measure only: no agent in the pipeline is ever shown them.
The customer texts are read by the live reader model (about 10 small requests); HARNESS_CHECK_READER=off uses none.
"""
from __future__ import annotations

import json
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

from harness.core import config


def _app_env() -> dict[str, str]:
    """What agent-written code may see: the model settings, never the other keys of .env (as gate.py does)."""
    import os

    from harness import deploy
    kept = ("PATH", "HOME", "LANG", "HARNESS_CHECK_READER", "HARNESS_READER_CACHE", "HARNESS_DATA", "HARNESS_RECORDS")
    return {**{k: os.environ[k] for k in kept if k in os.environ}, **deploy.model_env(),
            "PYTHONPATH": str(config.ROOT), "HARNESS_NO_DOTENV": "1"}


def run(app_dir: Path, examples: Path | None = None) -> list[dict]:
    with tempfile.TemporaryDirectory() as tmp:
        stage = Path(tmp) / "stage"
        shutil.copytree(app_dir / "app", stage / "app")
        (stage / "mold").mkdir()
        mold = app_dir / "mold" / "mold.yaml"
        shutil.copy(mold if mold.exists() else app_dir / "mold.yaml", stage / "mold" / "mold.yaml")
        tools = next(p for p in (app_dir / "world_tools.json", config.ROOT / "bench" / "halden_tools.json") if p.exists())
        out = Path(tmp) / "out.json"
        p = subprocess.run([sys.executable, "-m", "harness.factory.checkrun", str(stage),
                            str(examples or config.ROOT / "bench" / "halden_examples.json"), str(tools), str(out),
                            "--repeat-money", "1"], cwd=config.ROOT, capture_output=True, text=True, check=False,
                           env=_app_env())
        if not out.exists():
            raise SystemExit(p.stderr[-2000:])
        data = json.loads(out.read_text())
        if data.get("import_error"):
            raise SystemExit(data["import_error"])
        return data["results"]


def main() -> None:
    results = run(Path(sys.argv[1]).resolve())
    for r in results:
        print(("ok   " if r["ok"] else "FAIL ") + r["id"] + ("  WRONG MONEY" if r.get("wrong_money") else ""))
        for p in r["problems"]:
            print("       " + p[:500])
    print(f"{sum(r['ok'] for r in results)}/{len(results)} of the client's solved examples")


if __name__ == "__main__":
    main()

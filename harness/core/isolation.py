"""Run agent-written code in isolation: a Docker container that sees only what it is given.

Used for the builder's own tests (only its workdir, no network) and for gate runs (only the staged app and
the checks, read-only). Where Docker is not available (for example inside the Sim Hours sandbox), it falls
back to a plain subprocess, and every run records which mode it used, so the gap is visible, not hidden.
"""
from __future__ import annotations

import os
import shutil
import subprocess
import uuid
from dataclasses import dataclass
from pathlib import Path

from harness.core import config

IMAGE = config.env("HARNESS_ISOLATION_IMAGE", "delivery-harness:dev")


@dataclass
class Mount:
    host: Path
    container: str
    read_only: bool = True


@dataclass
class Outcome:
    returncode: int
    output: str
    mode: str          # "docker" or "subprocess (no isolation)"


def docker_available() -> bool:
    if config.env("HARNESS_ISOLATION", "auto") == "off" or not shutil.which("docker"):
        return False
    try:
        return subprocess.run(["docker", "image", "inspect", IMAGE], capture_output=True, timeout=20).returncode == 0
    except (subprocess.TimeoutExpired, OSError):
        return False


def run(cmd: list[str], *, workdir: Path, mounts: list[Mount], env: dict[str, str], network: bool,
        timeout_s: int, fallback_env: dict[str, str] | None = None) -> Outcome:
    """Run `cmd` inside a container (cwd = /work = workdir). Paths in cmd must be container paths when
    Docker is used; `fallback_env` / host paths are used for the subprocess fallback by the caller."""
    if docker_available():
        name = f"harness-{uuid.uuid4().hex[:12]}"
        args = ["docker", "run", "--rm", "--name", name, "--user", f"{os.getuid()}:{os.getgid()}", "--workdir", "/work",
                "--memory", "1g", "--cpus", "1", "--pids-limit", "256",
                "-v", f"{workdir}:/work:rw", "-v", f"{config.ROOT / 'harness'}:/opt/harness/harness:ro",
                "-v", f"{config.ROOT / 'routing.yaml'}:/opt/harness/routing.yaml:ro"]
        if not network:
            args += ["--network", "none"]
        for m in mounts:
            args += ["-v", f"{m.host}:{m.container}:{'ro' if m.read_only else 'rw'}"]
        for k, v in env.items():
            args += ["-e", f"{k}={v}"]
        args += ["--entrypoint", "python", IMAGE] + cmd
        try:
            p = subprocess.run(args, capture_output=True, text=True, timeout=timeout_s)
            return Outcome(p.returncode, (p.stdout + p.stderr)[-6000:], "docker")
        except subprocess.TimeoutExpired:
            # rehearsal 4: the client timed out but the container kept running (and spending model requests)
            subprocess.run(["docker", "kill", name], capture_output=True, timeout=30, check=False)
            return Outcome(124, f"timed out after {timeout_s}s", "docker")
    return Outcome(-1, "", "subprocess (no isolation)")   # caller runs its own subprocess fallback

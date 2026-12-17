"""GitHubForge: product (and checks) repositories in a GitHub organisation, made by the harness's GitHub App.

The brief: "A repository per product with issues, created by the harness under its own identity (for example
a GitHub App). Each commit names its issue and the run that made it." The App (installed on the org) needs
Repository permissions Administration (create repos), Contents (push), Issues: read and write.

Same methods as LocalForge, and the same local working repository: every commit is made locally (the
harness exports versions from it) and then pushed to github.com/<org>/<repo>. Issues are GitHub issues, so the
"Refs #n" in each commit message points at the real issue.

Auth: a JWT signed with the App's private key (private/github-app.pem, git-ignored, never given to builders or
apps) buys a one-hour installation token. The token reaches git through the environment (GIT_CONFIG_*), never
the command line or .git/config.

A GitHub hiccup must not lose a release: calls are retried; if a push still fails it is logged
(ledger/forge-errors.jsonl) and the next commit's push carries it, or `python -m harness.forge.github sync`
pushes every repository by hand. An issue that cannot be created falls back to a local number (logged).
"""
from __future__ import annotations

import base64
import os
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

import httpx

from harness.core import config, records
from harness.forge.local import BOT_EMAIL, BOT_NAME, LocalForge, _git

API = "https://api.github.com"
_repo_locks: dict[str, threading.Lock] = {}
_locks_guard = threading.Lock()


class ForgeError(Exception):
    pass


class GitHubForge(LocalForge):
    def __init__(self, org: str, app_id: str, installation_id: str, key_path: Path, root: Path | None = None,
                 private: bool = True):
        super().__init__(root)
        self.org, self.app_id, self.installation_id = org, str(app_id), str(installation_id)
        self.key_path, self.private = key_path, private
        self._tok: tuple[str, float] | None = None

    # ---------------- auth
    def _jwt(self) -> str:
        import jwt   # PyJWT (with cryptography for RS256)
        now = int(time.time())
        return jwt.encode({"iat": now - 60, "exp": now + 540, "iss": self.app_id},
                          self.key_path.read_text(), algorithm="RS256")

    def token(self) -> str:
        if self._tok and self._tok[1] - time.time() > 300:
            return self._tok[0]
        r = httpx.post(f"{API}/app/installations/{self.installation_id}/access_tokens",
                       headers={"Authorization": f"Bearer {self._jwt()}", "Accept": "application/vnd.github+json",
                                "X-GitHub-Api-Version": "2022-11-28"}, timeout=30)
        if r.status_code != 201:
            raise ForgeError(f"installation token: HTTP {r.status_code}: {r.text[:300]}")
        self._tok = (r.json()["token"], time.time() + 3600)
        return self._tok[0]

    def api(self, method: str, path: str, body: dict[str, Any] | None = None,
            ok: tuple[int, ...] = (200, 201)) -> httpx.Response:
        last = ""
        for attempt in range(4):
            try:
                r = httpx.request(method, f"{API}{path}", json=body, timeout=30, headers={
                    "Authorization": f"Bearer {self.token()}", "Accept": "application/vnd.github+json",
                    "X-GitHub-Api-Version": "2022-11-28"})
                if r.status_code in ok:
                    return r
                last = f"HTTP {r.status_code}: {r.text[:300]}"
                if r.status_code < 500 and r.status_code != 429:
                    break
            except httpx.HTTPError as e:
                last = f"{type(e).__name__}: {e}"
            time.sleep(2 ** attempt)
        raise ForgeError(f"{method} {path}: {last}")

    # ---------------- git over https with the installation token (environment only)
    def _remote(self, repo: str) -> str:
        return f"https://github.com/{self.org}/{repo}.git"

    def _git_env(self) -> dict[str, str]:
        basic = base64.b64encode(f"x-access-token:{self.token()}".encode()).decode()
        return {**os.environ, "GIT_TERMINAL_PROMPT": "0", "GIT_CONFIG_COUNT": "1",
                "GIT_CONFIG_KEY_0": "http.https://github.com/.extraheader",
                "GIT_CONFIG_VALUE_0": f"AUTHORIZATION: basic {basic}"}

    def _git_auth(self, cwd: Path, *args: str) -> None:
        subprocess.run(["git", "-c", f"user.name={BOT_NAME}", "-c", f"user.email={BOT_EMAIL}", *args], cwd=cwd,
                       env=self._git_env(), check=True, capture_output=True, text=True, timeout=120)

    def push(self, repo: str, tries: int = 3) -> bool:
        for attempt in range(tries):
            try:
                self._git_auth(self.repo_path(repo), "push", "-q", self._remote(repo), "HEAD:main")
                return True
            except (subprocess.CalledProcessError, subprocess.TimeoutExpired, ForgeError, httpx.HTTPError) as e:
                err = getattr(e, "stderr", "") or f"{type(e).__name__}: {e}"
                if attempt == tries - 1:
                    records.append("ledger/forge-errors.jsonl", {"at": records.now_iso(), "repo": repo,
                                                                 "op": "push", "error": str(err)[-500:]})
                time.sleep(min(2 ** attempt, 30))
        return False

    # ---------------- the LocalForge methods
    def repo_url(self, repo: str) -> str:
        return f"https://github.com/{self.org}/{repo}"

    def ensure_repo(self, repo: str, description: str = "") -> tuple[Path, str]:
        path = self.repo_path(repo)
        exists = self.api("GET", f"/repos/{self.org}/{repo}", ok=(200, 404)).status_code == 200
        if not exists:
            self.api("POST", f"/orgs/{self.org}/repos", {
                "name": repo, "description": (description or "Made by the delivery harness.")[:300],
                "private": self.private, "has_issues": True, "has_wiki": False, "auto_init": False})
        if not (path / ".git").exists() and exists and self._remote_has_commits(repo):
            # an earlier run (another data folder) made this repo: continue its history, never overwrite it
            path.parent.mkdir(parents=True, exist_ok=True)
            self._git_auth(path.parent, "clone", "-q", self._remote(repo), str(path))
        super().ensure_repo(repo, description)
        if not exists or _git(path, "rev-list", "--count", "HEAD") == "1":
            self.push(repo)
        return path, self.repo_url(repo)

    def _remote_has_commits(self, repo: str) -> bool:
        return self.api("GET", f"/repos/{self.org}/{repo}/commits?per_page=1", ok=(200, 409)).status_code == 200

    def create_issue(self, repo: str, title: str, body: str) -> int:
        try:
            r = self.api("POST", f"/repos/{self.org}/{repo}/issues", {"title": title[:250], "body": body[:60000]})
            return int(r.json()["number"])
        except ForgeError as e:
            records.append("ledger/forge-errors.jsonl", {"at": records.now_iso(), "repo": repo, "op": "issue",
                                                         "error": str(e)[:500], "fallback": "local issue number"})
            return super().create_issue(repo, title, body)

    def close_issue(self, repo: str, number: int, comment: str = "") -> None:
        self._background(self._close_issue, repo, number, comment)   # not on the release's critical path

    def _close_issue(self, repo: str, number: int, comment: str = "") -> None:
        try:
            if comment:
                self.api("POST", f"/repos/{self.org}/{repo}/issues/{number}/comments", {"body": comment})
            self.api("PATCH", f"/repos/{self.org}/{repo}/issues/{number}",
                     {"state": "closed", "state_reason": "completed"})
        except ForgeError as e:
            records.append("ledger/forge-errors.jsonl", {"at": records.now_iso(), "repo": repo, "op": "close_issue",
                                                         "issue": number, "error": str(e)[:500]})

    def commit(self, repo: str, message: str) -> str:
        """Commit locally and push in the background: the version is exported from the local repo at once, so a
        release (and a change going live) never waits on GitHub. Real contract check, 16 Dec: ~60 s of GitHub
        work before the switch kept the old version serving after a change, and two refunds broke the new rule."""
        sha = super().commit(repo, message)
        self._background(self.push, repo, 6)   # in the background: about a minute and a half of tries
        return sha

    def _background(self, fn: Any, *args: Any) -> None:
        def run() -> None:
            with self._repo_lock(args[0]):   # one GitHub operation per repo at a time, in order
                try:
                    fn(*args)
                except Exception as e:   # noqa: BLE001 - a thread dies silently: say why
                    records.append("ledger/forge-errors.jsonl", {"at": records.now_iso(), "repo": args[0],
                                                                 "op": getattr(fn, "__name__", "background"),
                                                                 "error": f"{type(e).__name__}: {e}"[:500]})
        threading.Thread(target=run, name=f"forge-{args[0]}", daemon=True).start()

    def _repo_lock(self, repo: str) -> threading.Lock:
        with _locks_guard:
            return _repo_locks.setdefault(repo, threading.Lock())

    def has_commit(self, repo: str, sha: str) -> bool:
        return self.api("GET", f"/repos/{self.org}/{repo}/commits/{sha}", ok=(200, 404, 422)).status_code == 200


def from_env(root: Path | None = None, private: bool | None = None) -> GitHubForge | None:
    """The GitHub forge only when asked for (HARNESS_FORGE=github) and the App is configured (GITHUB_ORG,
    GITHUB_APP_ID, GITHUB_INSTALLATION_ID and the key file); else None and the harness uses LocalForge.
    Opt-in on purpose: a rehearsal on the fake world must never push to the real organisation, where the
    graded product repositories live."""
    if config.env("HARNESS_FORGE", "local") != "github":
        return None
    org, app, inst = config.env("GITHUB_ORG"), config.env("GITHUB_APP_ID"), config.env("GITHUB_INSTALLATION_ID")
    key = Path(config.env("GITHUB_APP_KEY") or str(config.ROOT / "private" / "github-app.pem"))
    if not (org and app and inst and key.exists()):
        raise SystemExit("HARNESS_FORGE=github needs GITHUB_ORG, GITHUB_APP_ID, GITHUB_INSTALLATION_ID and the key")
    if private is None:
        private = config.env("GITHUB_REPO_VISIBILITY", "private") != "public"
    return GitHubForge(org, app, inst, key, root, private)


def main() -> None:
    """python -m harness.forge.github check | sync"""
    os.environ["HARNESS_FORGE"] = "github"
    f = from_env()
    assert f is not None
    cmd = sys.argv[1] if len(sys.argv) > 1 else "check"
    if cmd == "check":   # read-only: the token works and the App can see the org
        f.token()
        r = f.api("GET", "/installation/repositories?per_page=100")
        print(f"token ok; org {f.org}; repositories the App can see: "
              f"{[x['name'] for x in r.json().get('repositories', [])]}")
    elif cmd == "sync":  # push every local repository that exists on GitHub
        for p in sorted(f.root.iterdir()):
            if (p / ".git").exists():
                print(p.name, "pushed" if f.push(p.name) else "FAILED")


if __name__ == "__main__":
    main()

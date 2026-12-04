"""Run an approved fix: revert the blamed commit in a git repository, if the policy allows it.

Facts about the commit come from git itself, never from the incident: the incident only says
which commit to look at. Every attempt ends up in the audit log (blocked, failed or executed).

Settings (environment variables):
  OPSPILOT_REPO   path of the git checkout OpsPilot may change. Not set = nothing can run.
  OPSPILOT_PUSH   "1" to `git push` after the revert commit. Default: commit locally only.
  POLICY_FILE     defaults to policies/execute.rego in this repository.
"""
from __future__ import annotations

import os
import re
import subprocess
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

from .policy import Decision, evaluate

REPO_ROOT = Path(__file__).resolve().parents[2]
SHA = re.compile(r"^[0-9a-f]{7,40}$")
GIT_ENV = {**os.environ, "GIT_TERMINAL_PROMPT": "0", "LC_ALL": "C"}
_run_lock = threading.Lock()


@dataclass
class Settings:
    repo: Path | None
    push: bool
    policy_file: Path

    @classmethod
    def from_env(cls) -> "Settings":
        repo = os.environ.get("OPSPILOT_REPO", "").strip()
        return cls(Path(repo).expanduser().resolve() if repo else None,
                   os.environ.get("OPSPILOT_PUSH") == "1",
                   Path(os.environ.get("POLICY_FILE", REPO_ROOT / "policies" / "execute.rego")))


@dataclass
class Outcome:
    ran: bool
    decision: Decision
    revert_commit: str | None = None
    pushed: bool = False
    notes: list[str] = field(default_factory=list)


def git(repo: Path, *args: str, stdin: str | None = None, timeout: float = 60) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", str(repo), *args], input=stdin, capture_output=True, text=True,
                          encoding="utf-8", errors="replace", env=GIT_ENV, timeout=timeout)


def repo_facts(repo: Path | None) -> dict:
    if repo is None or not repo.is_dir():
        return {"configured": False}
    top = git(repo, "rev-parse", "--show-toplevel")
    if top.returncode != 0:
        return {"configured": False}
    return {
        "configured": True,
        "clean": git(repo, "status", "--porcelain").stdout.strip() == "",
        "branch": git(repo, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip(),
    }


def commit_facts(repo: Path | None, target: str) -> dict:
    if repo is None or not SHA.match(target or ""):
        return {"exists": False, "files": []}
    r = git(repo, "rev-parse", "--verify", "--quiet", f"{target}^{{commit}}")
    if r.returncode != 0:
        return {"exists": False, "files": []}
    full = r.stdout.strip()
    parents = git(repo, "rev-list", "--parents", "-n", "1", full).stdout.split()[1:]
    files = git(repo, "diff-tree", "--no-commit-id", "--name-only", "-r", "--root", full).stdout.splitlines()
    reverted = git(repo, "log", "--format=%H", "-F", f"--grep=This reverts commit {full}", "HEAD").stdout.strip()
    when = git(repo, "show", "-s", "--format=%ct", full).stdout.strip()
    return {
        "exists": True,
        "sha": full,
        "subject": git(repo, "show", "-s", "--format=%s", full).stdout.strip(),
        "in_history": git(repo, "merge-base", "--is-ancestor", full, "HEAD").returncode == 0,
        "parents": len(parents),
        "files": [f for f in files if f],
        "already_reverted": bool(reverted),
        "age_hours": round((time.time() - int(when)) / 3600, 2) if when.isdigit() else None,
    }


def policy_input(incident: dict, approver: str | None, settings: Settings) -> dict:
    d = incident["diagnosis"]
    return {
        "action": {"kind": d["action"]["kind"], "target": d["action"]["target"]},
        "incident": {"status": incident["status"], "verdict": d["verdict"],
                     "confidence": d["confidence"], "suspect_commit": d["suspect_commit"]},
        "approval": {"actor": approver or ""},
        "repo": repo_facts(settings.repo),
        "commit": commit_facts(settings.repo, d["action"]["target"]),
    }


def check(incident: dict, approver: str | None, settings: Settings) -> tuple[Decision, dict]:
    data = policy_input(incident, approver, settings)
    return evaluate(settings.policy_file, data), data


def run(incident: dict, approver: str | None, requested_by: str, settings: Settings) -> Outcome:
    """Re-check the policy and, only if it allows, revert the commit. One run at a time."""
    with _run_lock:
        decision, data = check(incident, approver, settings)
        if not decision.allow:
            return Outcome(False, decision)
        repo, c = settings.repo, data["commit"]
        r = git(repo, "revert", "--no-commit", c["sha"])
        if r.returncode != 0:
            git(repo, "revert", "--abort")
            return Outcome(False, decision, notes=[f"git revert failed: {_last(r)}"])
        message = (f'Revert "{c["subject"]}"\n\nThis reverts commit {c["sha"]}.\n\n'
                   f'OpsPilot incident #{incident["id"]}: approved by {approver}, run by {requested_by}.\n'
                   f'Allowed by policies/execute.rego.\n')
        r = git(repo, "commit", "-q", "-F", "-", stdin=message)
        if r.returncode != 0:
            git(repo, "revert", "--abort")
            git(repo, "reset", "-q", "--hard", "HEAD")
            return Outcome(False, decision, notes=[f"git commit failed: {_last(r)}"])
        new = git(repo, "rev-parse", "--short", "HEAD").stdout.strip()
        out = Outcome(True, decision, revert_commit=new)
        if settings.push:
            p = git(repo, "push", timeout=120)
            out.pushed = p.returncode == 0
            if not out.pushed:
                out.notes.append(f"the revert is committed locally but git push failed: {_last(p)}")
        else:
            out.notes.append("committed locally (OPSPILOT_PUSH is not 1, so nothing was pushed)")
        return out


def _last(p: subprocess.CompletedProcess) -> str:
    return ((p.stderr or p.stdout).strip().splitlines() or ["no output"])[-1][:200]

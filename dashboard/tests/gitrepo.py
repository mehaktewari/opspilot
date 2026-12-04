"""Build small real git repositories for the executor tests."""
from __future__ import annotations

import subprocess
from pathlib import Path

VALUES = "deploy/helm/opspilot-app/values.yaml"


def git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True, text=True).stdout.strip()


def commit(repo: Path, files: dict[str, str], message: str) -> str:
    for name, text in files.items():
        (repo / name).parent.mkdir(parents=True, exist_ok=True)
        (repo / name).write_text(text, encoding="utf-8")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", message)
    return git(repo, "rev-parse", "--short", "HEAD")


def make_repo(path: Path) -> dict[str, str]:
    """main: base -> docs -> bad (BUGGY true). Returns the short SHAs."""
    path.mkdir(parents=True, exist_ok=True)
    git(path, "init", "-q", "-b", "main")
    git(path, "config", "user.name", "Test")
    git(path, "config", "user.email", "test@example.invalid")
    base = commit(path, {VALUES: 'services:\n  inventory:\n    env:\n      BUGGY: "false"\n', "README.md": "old\n"},
                  "chore: base")
    docs = commit(path, {"README.md": "new\n"}, "docs: fix typo")
    bad = commit(path, {VALUES: 'services:\n  inventory:\n    env:\n      BUGGY: "true"\n'}, "feat: bad release")
    return {"base": base, "docs": docs, "bad": bad}


def incident(target: str, status: str = "approved", iid: int = 1, verdict: str = "bad_deploy",
             confidence: float = 0.9) -> dict:
    return {"id": iid, "status": status,
            "diagnosis": {"verdict": verdict, "confidence": confidence, "suspect_commit": target,
                          "action": {"kind": "git_revert", "target": target, "reason": ""}}}

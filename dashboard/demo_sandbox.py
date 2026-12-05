"""Make a throwaway git repo with a real "bad deploy" commit, and send its incident to the dashboard.

Lets you try the whole flow (diagnose -> approve -> policy check -> revert) without touching
your real repository:

    python dashboard/demo_sandbox.py ../opspilot-sandbox --dashboard http://localhost:8080

The dashboard must be started with OPSPILOT_REPO pointing at the same folder, and with
OPSPILOT_API_TOKEN set (in .env); this script sends that token to create the incident.
Nothing is pushed anywhere: the sandbox has no remote.
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import urllib.error
import urllib.request
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
VALUES = "deploy/helm/opspilot-app/values.yaml"
SCENARIO = REPO / "agent" / "scenarios" / "bad-deploy.json"


def git(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


def commit(cwd: Path, message: str) -> str:
    git(cwd, "add", "-A")
    git(cwd, "commit", "-q", "-m", message)
    return git(cwd, "rev-parse", "--short", "HEAD")


def build(sandbox: Path) -> dict:
    if sandbox.exists() and any(sandbox.iterdir()):
        sys.exit(f"{sandbox} already exists and is not empty. Pick a new folder or delete it first.")
    sandbox.mkdir(parents=True, exist_ok=True)
    git(sandbox, "init", "-q", "-b", "main")
    git(sandbox, "config", "user.name", "OpsPilot Sandbox")
    git(sandbox, "config", "user.email", "sandbox@opspilot.invalid")

    (sandbox / "deploy/helm/opspilot-app").mkdir(parents=True)
    shutil.copy(REPO / VALUES, sandbox / VALUES)
    (sandbox / "README.md").write_text("# OpsPilot sandbox\nOld intro\n", encoding="utf-8")
    commit(sandbox, "chore: sandbox copy of the Helm values")

    (sandbox / "README.md").write_text("# OpsPilot sandbox\nNew intro\n", encoding="utf-8")
    docs = commit(sandbox, "docs: fix typo in README")

    values = (sandbox / VALUES).read_text(encoding="utf-8")
    assert 'BUGGY: "false"' in values, "values.yaml no longer has the BUGGY flag"
    (sandbox / VALUES).write_text(values.replace('BUGGY: "false"', 'BUGGY: "true"', 1), encoding="utf-8")
    bad = commit(sandbox, "feat(inventory): enable the new stock cache")

    # Same metrics and timing as the recorded bad-deploy incident, but with the sandbox's real commits.
    incident = json.loads(SCENARIO.read_text(encoding="utf-8"))
    incident.pop("expected", None)
    real = {"9e8d7c6": (docs, "README.md"), "a1b2c3d": (bad, VALUES)}
    for d in incident["deploys"]:
        sha, path = real[d["commit"]]
        d["commit"] = sha
        d["message"] = git(sandbox, "show", "-s", "--format=%s", sha)
        d["author"] = "OpsPilot Sandbox"
        d["changes"] = [{"path": path, "diff": git(sandbox, "show", "-U1000", "--format=", sha, "--", path)}]
    return incident


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("folder", type=Path, help="new folder for the sandbox repo, e.g. ../opspilot-sandbox")
    ap.add_argument("--dashboard", help="dashboard URL to send the incident to, e.g. http://localhost:8080")
    args = ap.parse_args()

    incident = build(args.folder.resolve())
    bad = incident["deploys"][-1]["commit"]
    print(f"Sandbox repo: {args.folder.resolve()}")
    print(f"Bad commit:   {bad} (sets BUGGY to \"true\" for inventory)")
    if not args.dashboard:
        # Written next to the sandbox, not inside it: a new file would make the repo "dirty".
        out = args.folder.resolve().with_name(args.folder.resolve().name + "-incident.json")
        out.write_text(json.dumps(incident, indent=1), encoding="utf-8")
        print(f"Incident written to {out}")
        return
    sys.path.insert(0, str(REPO / "agent"))
    from opspilot_agent import envfile
    envfile.load(REPO / ".env")
    token = os.environ.get("OPSPILOT_API_TOKEN")
    if not token:
        sys.exit("Set OPSPILOT_API_TOKEN in .env (any long random text), restart the dashboard, and run this again.")
    req = urllib.request.Request(args.dashboard.rstrip("/") + "/api/incidents", method="POST",
                                 data=json.dumps(incident).encode(),
                                 headers={"Content-Type": "application/json", "Authorization": f"Bearer {token}"})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            created = json.load(r)
    except urllib.error.HTTPError as e:
        sys.exit(f"The dashboard said HTTP {e.code}. Is OPSPILOT_API_TOKEN the same in .env and in the running dashboard?")
    d = created["diagnosis"]
    print(f"Incident #{created['id']}: {d['verdict']}, suspect commit {d['suspect_commit']}, "
          f"confidence {d['confidence']:.0%}")
    print(f"Open {args.dashboard.rstrip('/')}/app/incidents/{created['id']}, approve it, then run the revert.")


if __name__ == "__main__":
    main()

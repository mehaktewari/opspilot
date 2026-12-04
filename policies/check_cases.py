"""Run every case in policies/testdata/cases.json through a Rego engine and compare.

    python policies/check_cases.py opa      # the official OPA binary (used in CI)
    python policies/check_cases.py regopy   # the engine the dashboard uses

Both must give exactly the expected allow/deny for every case, so the two engines agree.
"""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
POLICY = HERE / "execute.rego"


def with_opa(inp: dict) -> dict:
    p = subprocess.run(["opa", "eval", "--format", "json", "--data", str(POLICY), "--stdin-input",
                        "data.opspilot.execute"], input=json.dumps(inp), capture_output=True, text=True, check=True)
    return json.loads(p.stdout)["result"][0]["expressions"][0]["value"]


def with_regopy(inp: dict) -> dict:
    sys.path.insert(0, str(HERE.parent / "dashboard"))
    from app.policy import raw
    return raw(POLICY, inp)


def main() -> int:
    engine = {"opa": with_opa, "regopy": with_regopy}[sys.argv[1]]
    cases = json.loads((HERE / "testdata" / "cases.json").read_text(encoding="utf-8"))["cases"]
    failed = 0
    for c in cases:
        got = engine(c["input"])
        ok = got.get("allow") is c["allow"] and sorted(got.get("deny", [])) == c["deny"]
        failed += not ok
        print(f"{'ok  ' if ok else 'FAIL'} {c['name']}" + ("" if ok else f"\n     expected {c['allow']} {c['deny']}\n     got      {got.get('allow')} {sorted(got.get('deny', []))}"))
    print(f"\n{len(cases) - failed}/{len(cases)} cases match ({sys.argv[1]})")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())

"""Ask the OPA policy (policies/execute.rego) whether an action may run.

The policy is evaluated with regopy (Microsoft's rego-cpp, a Rego engine compatible with OPA)
in a separate child process. Whatever goes wrong there (an error, a crash, a timeout, output
we cannot read) becomes a NO. CI also runs the same policy with the official `opa` binary.
"""
from __future__ import annotations

import json
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path

QUERY = 'x = {"allow": data.opspilot.execute.allow, "deny": data.opspilot.execute.deny}'

# Runs in the child process. Kept tiny on purpose: read policy + input, print the decision.
CHILD = r"""
import json, sys
from regopy import Interpreter
req = json.loads(sys.stdin.buffer.read().decode("utf-8"))
i = Interpreter()
i.add_module("execute.rego", req["policy"])
i.set_input_term(json.dumps(req["input"]))
out = json.loads(str(i.query(req["query"])))
print(json.dumps(out["bindings"]["x"]))
"""


@dataclass
class Decision:
    allow: bool
    reasons: list[str] = field(default_factory=list)


def raw(policy_file: Path, data: dict, timeout: float = 20) -> dict:
    """The policy's own answer: {"allow": ..., "deny": [...]}. Raises on any engine problem."""
    req = json.dumps({"policy": policy_file.read_text(encoding="utf-8"), "input": data, "query": QUERY})
    p = subprocess.run([sys.executable, "-I", "-c", CHILD], input=req, capture_output=True,
                       text=True, encoding="utf-8", timeout=timeout)
    if p.returncode != 0:
        raise RuntimeError(f"policy engine failed (exit code {p.returncode})")
    out = json.loads(p.stdout)
    if not isinstance(out, dict):
        raise ValueError("not an object")
    return out


def evaluate(policy_file: Path, data: dict, timeout: float = 20) -> Decision:
    """Fail closed: anything other than allow == true with no deny reasons is a NO."""
    try:
        out = raw(policy_file, data, timeout)
    except (OSError, subprocess.TimeoutExpired) as e:
        return Decision(False, [f"policy engine did not run ({type(e).__name__}), so nothing was changed"])
    except RuntimeError as e:
        return Decision(False, [f"{e}, so nothing was changed"])
    except ValueError:
        return Decision(False, ["policy engine returned something unreadable, so nothing was changed"])
    allow, reasons = out.get("allow"), out.get("deny")
    if not isinstance(reasons, list) or not all(isinstance(r, str) for r in reasons):
        return Decision(False, ["policy engine returned something unreadable, so nothing was changed"])
    # Only an explicit true with no reasons counts as yes.
    if allow is True and not reasons:
        return Decision(True, [])
    return Decision(False, sorted(reasons) or ["the policy did not allow it"])

"""Turn a Diagnosis into a short markdown incident report a human can act on."""
from __future__ import annotations

from .models import Diagnosis, Incident

_VERDICT = {
    "bad_deploy": "Bad deploy",
    "dependency_failure": "Upstream dependency failure",
    "resource_pressure": "Resource pressure / restarts",
    "false_alarm": "False alarm",
    "unknown": "Unknown cause",
}


def render(incident: Incident, d: Diagnosis) -> str:
    a = incident.alert
    lines = [
        f"## Incident: {a.name} on {a.service}",
        "",
        f"**Verdict:** {_VERDICT.get(d.verdict, d.verdict)} (confidence {d.confidence:.0%})",
        "",
        d.summary,
        "",
    ]
    if d.root_cause_service:
        lines.append(f"- **Root cause service:** {d.root_cause_service}")
    if d.collateral_services:
        lines.append(f"- **Also affected (side effect):** {', '.join(d.collateral_services)}")
    if d.suspect_commit:
        lines.append(f"- **Suspect commit:** `{d.suspect_commit}`")
    lines += ["", "### Proposed action", ""]
    if d.action.kind == "git_revert":
        lines += [
            f"Revert `{d.action.target}` ({d.action.reason}). Needs human approval:",
            "",
            "```bash",
            f"git revert --no-edit {d.action.target} && git push",
            "```",
        ]
    elif d.action.kind == "investigate":
        lines.append(f"Investigate **{d.action.target}**: {d.action.reason}.")
    else:
        lines.append(f"None: {d.action.reason}.")
    lines += ["", "### Evidence", ""]
    lines += [f"- [{e.kind}] {e.detail}" for e in d.evidence] or ["- (none)"]
    lines += ["", f"Runbook: `{d.runbook}`", ""]
    return "\n".join(lines)

"""Load a recorded incident (JSON) so the agent can be developed and tested without a cluster."""
from __future__ import annotations

import json
from pathlib import Path

from .models import Alert, Deploy, FileChange, Incident, ServiceSignals

DEFAULT_DEPENDENCIES = {"inventory": [], "orders": ["inventory"]}


def _series(points) -> list[tuple[float, float]]:
    return [(float(t), float(v)) for t, v in (points or [])]


def load(path: str | Path) -> tuple[Incident, dict]:
    return parse(json.loads(Path(path).read_text(encoding="utf-8")))


def parse(data: dict) -> tuple[Incident, dict]:
    """Build an Incident from already-decoded JSON (a scenario file, or an API request body)."""
    services = {
        name: ServiceSignals(_series(s.get("error_rate")), _series(s.get("request_rate")), _series(s.get("restarts")))
        for name, s in data["services"].items()
    }
    deploys = [
        Deploy(d["commit"], float(d["time"]), d["message"], d.get("author", ""),
               [FileChange(c["path"], c.get("diff", "")) for c in d.get("changes", [])])
        for d in data.get("deploys", [])
    ]
    a = data["alert"]
    alert = Alert(a["name"], a["service"], float(a["fired_at"]), a.get("severity", "critical"), a.get("summary", ""))
    deps = data.get("dependencies") or DEFAULT_DEPENDENCIES
    return Incident(alert, services, deploys, deps), data.get("expected", {})

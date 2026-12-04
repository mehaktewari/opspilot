"""Build an Incident from the real world: Prometheus metrics + git history + Helm topology.

Used by the CLI (`python -m opspilot_agent live`) and by the dashboard when Alertmanager
sends an alert.
"""
from __future__ import annotations

import time
from pathlib import Path

from .models import Alert, Incident
from .sources import GitDeploySource, PrometheusSource
from .topology import load_dependencies

VALUES = "deploy/helm/opspilot-app/values.yaml"


def build_incident(service: str, prometheus: str, repo: str | Path, *,
                   alert_name: str = "OpsPilotHighErrorRate", fired_at: float | None = None,
                   minutes: int = 30, namespace: str = "opspilot", severity: str = "critical",
                   summary: str = "") -> Incident:
    """Look back `minutes` from now. Deploys are searched 15 minutes further back than metrics."""
    end = time.time()
    start = end - minutes * 60
    repo = Path(repo)
    return Incident(
        alert=Alert(alert_name, service, fired_at if fired_at is not None else end, severity, summary),
        services=PrometheusSource(prometheus, namespace=namespace).signals(start, end),
        deploys=GitDeploySource(repo).deploys(start - 900, end),
        dependencies=load_dependencies(repo / VALUES),
    )

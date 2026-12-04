"""Turn Alertmanager webhook calls into incidents.

Alertmanager (deploy/monitoring/prometheus-values.yaml) POSTs grouped alerts to
/api/alertmanager. For each firing alert we build a live incident (Prometheus + git, the same
path as `python -m opspilot_agent live`) and let the agent diagnose it. The same alert is only
turned into an incident once; when Alertmanager says it is resolved, that goes in the audit log.

Settings (environment variables):
  PROMETHEUS_URL       where the agent reads metrics, e.g. http://localhost:9090. Not set = the
                       incident is still recorded, with a note that it could not be diagnosed.
  AGENT_REPO           git checkout used for deploy history and topology (default: this repo).
  ALERTMANAGER_TOKEN   if set, requests must send "Authorization: Bearer <token>".
"""
from __future__ import annotations

import os
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from opspilot_agent.analyzer import diagnose
from opspilot_agent.models import Alert, Diagnosis, Evidence, Incident, ProposedAction

REPO_ROOT = Path(__file__).resolve().parents[2]
MAX_ALERTS = 50
SERVICE_LABELS = ("service", "app_kubernetes_io_name", "app")


@dataclass
class AlertSettings:
    prometheus: str | None
    repo: Path
    token: str | None

    @classmethod
    def from_env(cls) -> "AlertSettings":
        return cls(os.environ.get("PROMETHEUS_URL") or None,
                   Path(os.environ.get("AGENT_REPO") or REPO_ROOT),
                   os.environ.get("ALERTMANAGER_TOKEN") or None)


class BadPayload(ValueError):
    pass


def parse(body: object) -> list[dict]:
    """Validate an Alertmanager webhook body (version 4) and return its alerts."""
    if not isinstance(body, dict) or not isinstance(body.get("alerts"), list):
        raise BadPayload("expected an Alertmanager webhook body with an `alerts` list")
    alerts = body["alerts"]
    if len(alerts) > MAX_ALERTS:
        raise BadPayload(f"too many alerts in one call (max {MAX_ALERTS})")
    for a in alerts:
        if not isinstance(a, dict) or a.get("status") not in ("firing", "resolved") \
                or not isinstance(a.get("labels"), dict) or not isinstance(a.get("startsAt"), str):
            raise BadPayload("each alert needs status (firing|resolved), labels and startsAt")
        if not all(isinstance(k, str) and isinstance(v, str) for k, v in a["labels"].items()):
            raise BadPayload("labels must be strings")
    return alerts


def key(a: dict) -> str:
    """One incident per alert occurrence: same labels + same start time."""
    fp = a.get("fingerprint") or "|".join(f"{k}={v}" for k, v in sorted(a["labels"].items()))
    return f"{fp}@{a['startsAt']}"


def service_of(a: dict) -> str | None:
    return next((a["labels"][k] for k in SERVICE_LABELS if a["labels"].get(k)), None)


def _ts(text: str) -> float | None:
    try:
        return datetime.fromisoformat(text.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def build(a: dict, settings: AlertSettings) -> tuple[Incident, Diagnosis]:
    labels, notes = a["labels"], a.get("annotations") or {}
    service = service_of(a)
    alert = Alert(labels.get("alertname", "alert"), service, _ts(a["startsAt"]) or 0.0,
                  labels.get("severity", "critical"), str(notes.get("summary", ""))[:300])
    if settings.prometheus:
        from opspilot_agent.live import build_incident
        try:
            incident = build_incident(service, settings.prometheus, settings.repo,
                                      alert_name=alert.name, fired_at=alert.fired_at,
                                      namespace=labels.get("namespace", "opspilot"),
                                      severity=alert.severity, summary=alert.summary)
            if incident.services:
                return incident, diagnose(incident)
            reason = "Prometheus returned no OpsPilot metrics for the last 30 minutes"
        except Exception as e:  # network, git or parsing problems: record the alert anyway
            reason = f"could not read live data ({type(e).__name__})"
    else:
        reason = "PROMETHEUS_URL is not set, so OpsPilot could not look at the metrics"
    incident = Incident(alert, {}, [], {})
    return incident, Diagnosis(
        verdict="unknown",
        summary=f"{alert.name} fired for {service}, but it was not diagnosed: {reason}.",
        root_cause_service=None, collateral_services=[], suspect_commit=None, confidence=0.0,
        evidence=[Evidence("alert", f"{k}: {v}") for k, v in sorted(labels.items())]
                 + [Evidence("alert", f"{k}: {str(v)[:300]}") for k, v in sorted(notes.items())],
        action=ProposedAction("investigate", service, reason),
    )

"""Plain data types the agent works with. No external dependencies."""
from __future__ import annotations

from dataclasses import dataclass, field

# A time series is a list of (unix_seconds, value) points, oldest first.
Series = list[tuple[float, float]]


@dataclass
class Alert:
    name: str                      # e.g. "OpsPilotHighErrorRate"
    service: str                   # service the alert fired for
    fired_at: float                # unix seconds
    severity: str = "critical"
    summary: str = ""


@dataclass
class FileChange:
    path: str
    diff: str = ""                 # unified diff text (with context lines)


@dataclass
class Deploy:
    commit: str                    # short SHA
    time: float                    # unix seconds when it reached the cluster (or commit time)
    message: str
    author: str = ""
    changes: list[FileChange] = field(default_factory=list)


@dataclass
class ServiceSignals:
    error_rate: Series = field(default_factory=list)   # fraction of requests that were 5xx
    request_rate: Series = field(default_factory=list) # requests per second
    restarts: Series = field(default_factory=list)     # cumulative container restarts


@dataclass
class Incident:
    """Everything the agent knows when it starts investigating."""
    alert: Alert
    services: dict[str, ServiceSignals]
    deploys: list[Deploy]
    dependencies: dict[str, list[str]]  # service -> services it calls


@dataclass
class Evidence:
    kind: str                      # "metric", "deploy", "topology", "restarts"
    detail: str


@dataclass
class ProposedAction:
    kind: str                      # "git_revert", "investigate", "none"
    target: str = ""               # commit SHA for git_revert, service for investigate
    reason: str = ""


@dataclass
class Diagnosis:
    verdict: str                   # "bad_deploy", "dependency_failure", "resource_pressure", "false_alarm", "unknown"
    summary: str
    root_cause_service: str | None
    collateral_services: list[str]
    suspect_commit: str | None
    confidence: float              # 0..1
    evidence: list[Evidence]
    action: ProposedAction
    runbook: str = "docs/runbooks/high-error-rate.md"

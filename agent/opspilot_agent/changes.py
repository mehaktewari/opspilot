"""Which running services could a commit have affected? Decided from the paths and the diff."""
from __future__ import annotations

import re

from .models import Deploy, FileChange

CHART = "deploy/helm/opspilot-app/"
_TOP_KEY = re.compile(r"^([A-Za-z0-9_.-]+):")          # key at column 0
_SERVICE_KEY = re.compile(r"^  ([a-z0-9][a-z0-9-]*):\s*$")  # 2-space key under services:
_HUNK = re.compile(r"^@@ .* @@\s?(.*)$")


def _values_diff_services(diff: str, all_services: set[str]) -> set[str]:
    """Attribute changed lines in a values.yaml diff to the service block they sit in."""
    touched: set[str] = set()
    top: str | None = None
    current: str | None = None
    for raw in diff.splitlines():
        if raw.startswith(("+++", "---", "diff ", "index ")):
            continue
        hunk = _HUNK.match(raw)
        if hunk:
            # Hunk headers sometimes carry the enclosing key as context ("@@ ... @@ services:").
            ctx = hunk.group(1).strip()
            m = _TOP_KEY.match(ctx)
            top, current = (m.group(1), None) if m else (top, current)
            continue
        if not raw:
            continue
        mark, line = raw[0], raw[1:]
        if mark not in " +-":
            continue
        m = _TOP_KEY.match(line)
        if m:
            top, current = m.group(1), None
        elif top == "services":
            sk = _SERVICE_KEY.match(line)
            if sk:
                current = sk.group(1)
        if mark in "+-" and line.strip() and not line.strip().startswith("#"):
            if top == "services" and current in all_services:
                touched.add(current)
            elif top == "services" and current is None:
                touched |= all_services          # changed the services: block itself
            elif top is not None and top != "services":
                touched |= all_services          # global setting (image, replicas, resources...)
            else:
                touched |= all_services          # can't tell: assume it could affect everything
    return touched


def services_touched(change: FileChange, all_services: set[str]) -> set[str]:
    path = change.path.replace("\\", "/")
    m = re.match(r"^services/([^/]+)/", path)
    if m:
        return {m.group(1)} & all_services
    if path.startswith(CHART):
        name = path[len(CHART):]
        if re.match(r"^values[^/]*\.ya?ml$", name):
            if name not in ("values.yaml",):
                return set()                     # staging/prod values don't run in this cluster
            return _values_diff_services(change.diff, all_services) if change.diff else set(all_services)
        return set(all_services)                 # templates, Chart.yaml: everything
    return set()                                 # docs, CI, agent code, README...


def deploy_services(deploy: Deploy, all_services: set[str]) -> set[str]:
    out: set[str] = set()
    for c in deploy.changes:
        out |= services_touched(c, all_services)
    return out

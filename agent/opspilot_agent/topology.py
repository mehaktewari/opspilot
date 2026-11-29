"""Work out which service calls which, from the Helm values the cluster actually runs.

A service depends on another when one of its env vars ending in _URL points at it,
e.g. orders has INVENTORY_URL=http://inventory:8000, so orders -> inventory.
"""
from __future__ import annotations

import re
from pathlib import Path

_URL_HOST = re.compile(r"^[a-z][a-z0-9+.-]*://([a-z0-9-]+)(?:[.:/]|$)", re.IGNORECASE)


def dependencies_from_services(services: dict) -> dict[str, list[str]]:
    names = set(services)
    deps: dict[str, list[str]] = {name: [] for name in names}
    for name, svc in services.items():
        env = (svc or {}).get("env") or {}
        for key, value in env.items():
            if not key.upper().endswith("_URL"):
                continue
            m = _URL_HOST.match(str(value))
            if m and m.group(1) in names and m.group(1) != name:
                deps[name].append(m.group(1))
        deps[name] = sorted(set(deps[name]))
    return deps


def load_dependencies(values_path: str | Path) -> dict[str, list[str]]:
    """Read deploy/helm/opspilot-app/values.yaml (needs PyYAML, only used outside tests' core path)."""
    import yaml  # imported lazily so the analyzer itself has no dependencies

    data = yaml.safe_load(Path(values_path).read_text(encoding="utf-8")) or {}
    return dependencies_from_services(data.get("services") or {})

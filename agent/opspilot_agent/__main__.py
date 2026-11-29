"""Command line:

  python -m opspilot_agent scenario scenarios/bad-deploy.json        # recorded incident
  python -m opspilot_agent live --alert-service orders \\
      --prometheus http://localhost:9090 --repo ..                    # real cluster + git
Add --json for machine-readable output.
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from dataclasses import asdict
from pathlib import Path

from .analyzer import diagnose
from .models import Alert, Incident
from .report import render


def _emit(incident: Incident, args) -> int:
    d = diagnose(incident)
    if args.json:
        print(json.dumps(asdict(d), indent=2))
    else:
        print(render(incident, d))
    return 0


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="opspilot_agent", description="Diagnose an incident.")
    p.add_argument("--json", action="store_true", help="print the diagnosis as JSON")
    sub = p.add_subparsers(dest="cmd", required=True)

    sc = sub.add_parser("scenario", help="diagnose a recorded incident file")
    sc.add_argument("path")

    lv = sub.add_parser("live", help="diagnose using Prometheus + git history")
    lv.add_argument("--alert-service", required=True)
    lv.add_argument("--alert-name", default="OpsPilotHighErrorRate")
    lv.add_argument("--prometheus", default="http://localhost:9090")
    lv.add_argument("--repo", default=".")
    lv.add_argument("--minutes", type=int, default=30, help="how far back to look")

    args = p.parse_args(argv)
    if args.cmd == "scenario":
        from .scenario import load
        incident, _ = load(args.path)
        return _emit(incident, args)

    from .sources import GitDeploySource, PrometheusSource
    from .topology import load_dependencies
    end = time.time()
    start = end - args.minutes * 60
    repo = Path(args.repo)
    incident = Incident(
        alert=Alert(args.alert_name, args.alert_service, end),
        services=PrometheusSource(args.prometheus).signals(start, end),
        deploys=GitDeploySource(repo).deploys(start - 900, end),
        dependencies=load_dependencies(repo / "deploy/helm/opspilot-app/values.yaml"),
    )
    if not incident.services:
        print("Prometheus returned no OpsPilot metrics for that window.", file=sys.stderr)
        return 2
    return _emit(incident, args)


if __name__ == "__main__":
    raise SystemExit(main())

"""Command line:

  python -m opspilot_agent scenario scenarios/bad-deploy.json        # recorded incident
  python -m opspilot_agent live --alert-service orders \\
      --prometheus http://localhost:9090 --repo ..                    # real cluster + git
Add --json for machine-readable output, --explain for an AI-written explanation
(set LLM_PROVIDER and its API key first, see opspilot_agent/llm.py).
"""
from __future__ import annotations

import argparse
import json
import sys
from dataclasses import asdict

from .analyzer import diagnose
from .models import Incident
from .report import render


def _emit(incident: Incident, args) -> int:
    d = diagnose(incident)
    if args.json:
        print(json.dumps(asdict(d), indent=2))
    else:
        print(render(incident, d))
    if args.explain:
        from . import envfile, explain, llm
        envfile.load()
        try:
            cfg = llm.from_env()
        except llm.LLMError as e:
            print(f"\nAI explanation: {e}", file=sys.stderr)
            return 1
        if cfg is None:
            print("\nAI explanation: LLM_PROVIDER is not set.", file=sys.stderr)
            return 1
        e = explain.explain(asdict(d), incident.alert.name, incident.alert.service, cfg)
        if e.ok:
            print(f"\n## AI explanation ({e.provider})\n\n{e.text}")
        else:
            print(f"\nAI explanation not shown ({e.provider}): " + "; ".join(e.issues), file=sys.stderr)
    return 0


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="opspilot_agent", description="Diagnose an incident.")
    p.add_argument("--json", action="store_true", help="print the diagnosis as JSON")
    p.add_argument("--explain", action="store_true", help="add an AI-written explanation (needs LLM_PROVIDER)")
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

    from .live import build_incident
    incident = build_incident(args.alert_service, args.prometheus, args.repo,
                              alert_name=args.alert_name, minutes=args.minutes)
    if not incident.services:
        print("Prometheus returned no OpsPilot metrics for that window.", file=sys.stderr)
        return 2
    return _emit(incident, args)


if __name__ == "__main__":
    raise SystemExit(main())

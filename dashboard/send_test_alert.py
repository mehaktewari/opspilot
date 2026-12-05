"""Send an Alertmanager-style alert to the dashboard, as if Prometheus had fired it.

    python dashboard/send_test_alert.py                          # inventory error-rate alert
    python dashboard/send_test_alert.py --service orders
    python dashboard/send_test_alert.py --resolve                # the same alert, resolved

Lets you try the webhook (POST /api/alertmanager) on the laptop without a cluster.
"""
from __future__ import annotations

import argparse
import json
import os
import urllib.request
from datetime import datetime, timezone


def payload(service: str, status: str, starts: str) -> dict:
    return {
        "version": "4", "status": status, "receiver": "opspilot",
        "groupLabels": {"alertname": "OpsPilotHighErrorRate"},
        "alerts": [{
            "status": status,
            "startsAt": starts,
            "fingerprint": f"test-{service}",
            "labels": {"alertname": "OpsPilotHighErrorRate", "severity": "critical",
                       "namespace": "opspilot", "app_kubernetes_io_name": service},
            "annotations": {"summary": f"{service} is failing 40% of requests (test alert)",
                            "runbook": "docs/runbooks/high-error-rate.md"},
        }],
    }


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--dashboard", default="http://localhost:8080")
    ap.add_argument("--service", default="inventory")
    ap.add_argument("--resolve", action="store_true", help="send it as resolved")
    ap.add_argument("--starts", help="startsAt (default: the start of this hour, so re-sends are duplicates)")
    args = ap.parse_args()
    starts = args.starts or datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0) \
        .strftime("%Y-%m-%dT%H:%M:%SZ")
    body = payload(args.service, "resolved" if args.resolve else "firing", starts)
    headers = {"Content-Type": "application/json"}
    if os.environ.get("ALERTMANAGER_TOKEN"):
        headers["Authorization"] = f"Bearer {os.environ['ALERTMANAGER_TOKEN']}"
    req = urllib.request.Request(args.dashboard.rstrip("/") + "/api/alertmanager", method="POST",
                                 data=json.dumps(body).encode(), headers=headers)
    with urllib.request.urlopen(req, timeout=60) as r:
        out = json.load(r)
    print(json.dumps(out))
    for iid in out.get("created", []):
        print(f"New incident: {args.dashboard.rstrip('/')}/app/incidents/{iid}")


if __name__ == "__main__":
    main()

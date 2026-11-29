"""Real data sources: deploy history from git, metrics from Prometheus.

Both use only the standard library, so the agent stays easy to run anywhere.
"""
from __future__ import annotations

import json
import subprocess
import urllib.parse
import urllib.request
from pathlib import Path

from .models import Deploy, FileChange, ServiceSignals

WATCHED_PATHS = ("services", "deploy/helm")


class GitDeploySource:
    """Recent commits that touched running code or config, with full-context diffs.

    Commit time is used as deploy time. With Argo CD the real rollout is usually seconds
    to a few minutes later, which the analyzer's lookback window allows for.
    """

    def __init__(self, repo: str | Path, paths: tuple[str, ...] = WATCHED_PATHS):
        self.repo = str(repo)
        self.paths = paths

    def _git(self, *args: str) -> str:
        return subprocess.run(["git", "-C", self.repo, *args], check=True,
                              capture_output=True, text=True, encoding="utf-8").stdout

    def deploys(self, since_unix: float, until_unix: float) -> list[Deploy]:
        sep = "\x1f"
        log = self._git("log", f"--since=@{int(since_unix)}", f"--until=@{int(until_unix)}",
                        f"--format=%h{sep}%ct{sep}%an{sep}%s", "--", *self.paths)
        out: list[Deploy] = []
        for line in log.splitlines():
            sha, ts, author, subject = line.split(sep, 3)
            files = [f for f in self._git("show", "--format=", "--name-only", sha).splitlines() if f]
            changes = []
            for f in files:
                # Full context so the analyzer can see which service block a values.yaml change sits in.
                diff = self._git("show", "--format=", "-U1000", sha, "--", f)
                changes.append(FileChange(f, diff))
            out.append(Deploy(sha, float(ts), subject, author, changes))
        return list(reversed(out))  # oldest first


class PrometheusSource:
    """Per-service error rate and traffic from the metrics the services already expose."""

    LABEL = "app_kubernetes_io_name"

    def __init__(self, base_url: str, namespace: str = "opspilot", timeout: float = 10.0):
        self.base = base_url.rstrip("/")
        self.ns = namespace
        self.timeout = timeout

    def _range(self, query: str, start: float, end: float, step: int) -> dict[str, list[tuple[float, float]]]:
        qs = urllib.parse.urlencode({"query": query, "start": start, "end": end, "step": step})
        with urllib.request.urlopen(f"{self.base}/api/v1/query_range?{qs}", timeout=self.timeout) as r:
            body = json.load(r)
        if body.get("status") != "success":
            raise RuntimeError(f"Prometheus query failed: {body.get('error', body)}")
        out: dict[str, list[tuple[float, float]]] = {}
        for res in body["data"]["result"]:
            name = res["metric"].get(self.LABEL)
            if not name:
                continue
            pts = []
            for t, v in res["values"]:
                try:
                    fv = float(v)
                except ValueError:
                    continue
                if fv == fv:  # drop NaN (0/0 when a service had no traffic)
                    pts.append((float(t), fv))
            out[name] = pts
        return out

    def signals(self, start: float, end: float, step: int = 15) -> dict[str, ServiceSignals]:
        sel = f'namespace="{self.ns}"'
        by = f"sum by ({self.LABEL})"
        req = f"{by} (rate(http_requests_total{{{sel}}}[2m]))"
        err = f'{by} (rate(http_requests_total{{{sel},status="5xx"}}[2m])) / {req}'
        errors = self._range(err, start, end, step)
        traffic = self._range(req, start, end, step)
        # Restarts need kube-state-metrics, which is off on laptops; left empty for now.
        return {name: ServiceSignals(errors.get(name, []), traffic.get(name, []), [])
                for name in sorted(set(errors) | set(traffic))}

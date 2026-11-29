"""The real 'live' path end to end, without a cluster:
a temporary git repo with a BUGGY commit + a fake Prometheus HTTP server -> CLI -> diagnosis."""
import json
import os
import shutil
import subprocess
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import parse_qs, urlparse

import pytest

from conftest import REPO
from opspilot_agent.__main__ import main
from opspilot_agent.sources import GitDeploySource, PrometheusSource

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="git not installed")


def git(repo, *args, env=None):
    subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, env=env)


@pytest.fixture
def repo(tmp_path):
    r = tmp_path / "repo"
    chart = r / "deploy/helm/opspilot-app"
    chart.mkdir(parents=True)
    shutil.copy(REPO / "deploy/helm/opspilot-app/values.yaml", chart / "values.yaml")
    (r / "README.md").write_text("hi\n")
    git(r, "init", "-q", "-b", "main")
    git(r, "config", "user.email", "t@t")
    git(r, "config", "user.name", "Test")
    git(r, "add", ".")
    git(r, "commit", "-qm", "initial")
    values = (chart / "values.yaml").read_text()
    assert 'BUGGY: "false"' in values
    (chart / "values.yaml").write_text(values.replace('BUGGY: "false"', 'BUGGY: "true"', 1))
    # Only in this throwaway test repo: date the bad commit 5 minutes ago so the incident has a timeline.
    when = f"@{int(time.time()) - 300} +0000"
    env = {**os.environ, "GIT_AUTHOR_DATE": when, "GIT_COMMITTER_DATE": when}
    git(r, "commit", "-qam", "test(demo): simulate a bad inventory release", env=env)
    return r


class FakePrometheus(BaseHTTPRequestHandler):
    onset = 0.0

    def do_GET(self):
        q = parse_qs(urlparse(self.path).query)
        query, start, end, step = q["query"][0], float(q["start"][0]), float(q["end"][0]), float(q["step"][0])
        is_errors = 'status="5xx"' in query
        result = []
        for svc, err, rps in (("inventory", 0.4, 6.0), ("orders", 0.2, 2.0)):
            pts, t = [], start
            while t <= end:
                v = (err if t >= self.onset else 0.0) if is_errors else rps
                pts.append([t, str(v)])
                t += step
            result.append({"metric": {"app_kubernetes_io_name": svc}, "values": pts})
        body = json.dumps({"status": "success", "data": {"resultType": "matrix", "result": result}}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a):
        pass


@pytest.fixture
def prometheus():
    FakePrometheus.onset = time.time() - 120   # errors started 2 minutes ago
    srv = HTTPServer(("127.0.0.1", 0), FakePrometheus)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_port}"
    srv.shutdown()


def test_git_source_reads_commit_with_full_context(repo):
    deploys = GitDeploySource(repo).deploys(time.time() - 3600, time.time() + 60)
    assert [d.message for d in deploys][-1] == "test(demo): simulate a bad inventory release"
    values_change = deploys[-1].changes[0]
    assert values_change.path == "deploy/helm/opspilot-app/values.yaml"
    assert "  inventory:" in values_change.diff        # full context reaches the service key


def test_prometheus_source_parses_matrix(prometheus):
    now = time.time()
    sig = PrometheusSource(prometheus).signals(now - 600, now)
    assert set(sig) == {"inventory", "orders"}
    assert max(v for _, v in sig["inventory"].error_rate) == pytest.approx(0.4)


def test_live_cli_blames_the_buggy_commit(repo, prometheus, capsys):
    FakePrometheus.onset = time.time() - 240   # errors began 1 minute after the bad commit
    code = main(["--json", "live", "--alert-service", "orders", "--prometheus", prometheus,
                 "--repo", str(repo), "--minutes", "10"])
    assert code == 0
    d = json.loads(capsys.readouterr().out)
    sha = subprocess.run(["git", "-C", str(repo), "rev-parse", "--short", "HEAD"],
                         capture_output=True, text=True, check=True).stdout.strip()
    assert d["verdict"] == "bad_deploy"
    assert d["root_cause_service"] == "inventory"
    assert d["collateral_services"] == ["orders"]
    assert d["suspect_commit"] == sha
    assert d["action"] == {"kind": "git_revert", "target": sha,
                           "reason": d["action"]["reason"]}

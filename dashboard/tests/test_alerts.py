"""Alertmanager webhook -> incidents."""
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import opspilot_agent.live
from opspilot_agent.scenario import load

from app.alerts import AlertSettings
from app.executor import Settings
from app.main import create_app
from app.store import Store

from .web import sign_in

ROOT = Path(__file__).resolve().parents[2]
POLICY = ROOT / "policies" / "execute.rego"


def firing(service="inventory", status="firing", starts="2026-12-05T10:00:00Z", **labels):
    return {"status": status, "startsAt": starts, "fingerprint": f"fp-{service}",
            "labels": {"alertname": "OpsPilotHighErrorRate", "severity": "critical",
                       "namespace": "opspilot", "app_kubernetes_io_name": service, **labels},
            "annotations": {"summary": f"{service} is failing 40% of requests",
                            "runbook": "docs/runbooks/high-error-rate.md"}}


def body(*alerts):
    return {"version": "4", "status": "firing", "receiver": "opspilot", "alerts": list(alerts)}


def make(prometheus=None, token=None):
    app = create_app(Store(":memory:"), ROOT / "agent" / "scenarios", seed=False,
                     settings=Settings(None, False, POLICY),
                     alert_settings=AlertSettings(prometheus, ROOT, token))
    c = TestClient(app)
    sign_in(c, "mehak", "approver")
    return c


def test_alert_without_prometheus_is_recorded_not_guessed():
    with make() as c:
        r = c.post("/api/alertmanager", json=body(firing()))
        assert r.status_code == 200 and len(r.json()["created"]) == 1
        inc = c.get(f"/api/incidents/{r.json()['created'][0]}").json()
        assert inc["source"] == "alertmanager" and inc["status"] == "open"
        assert inc["service"] == "inventory"
        d = inc["diagnosis"]
        assert d["verdict"] == "unknown" and d["confidence"] == 0
        assert "PROMETHEUS_URL is not set" in d["summary"]
        assert d["action"] == {"kind": "investigate", "target": "inventory",
                               "reason": "PROMETHEUS_URL is not set, so OpsPilot could not look at the metrics"}
        assert any(e["detail"] == "summary: inventory is failing 40% of requests" for e in d["evidence"])


def test_live_diagnosis_when_prometheus_is_set(monkeypatch):
    calls = {}

    def fake_build(service, prometheus, repo, **kw):
        calls.update(service=service, prometheus=prometheus, **kw)
        incident, _ = load(ROOT / "agent" / "scenarios" / "bad-deploy.json")
        return incident

    monkeypatch.setattr(opspilot_agent.live, "build_incident", fake_build)
    with make(prometheus="http://prom:9090") as c:
        iid = c.post("/api/alertmanager", json=body(firing("orders"))).json()["created"][0]
        d = c.get(f"/api/incidents/{iid}").json()["diagnosis"]
    assert d["verdict"] == "bad_deploy" and d["suspect_commit"] == "a1b2c3d"
    assert calls["service"] == "orders" and calls["prometheus"] == "http://prom:9090"
    assert calls["namespace"] == "opspilot" and calls["alert_name"] == "OpsPilotHighErrorRate"
    assert calls["fired_at"] == 1796464800.0   # 2026-12-05T10:00:00Z


def test_live_failure_still_records_the_alert(monkeypatch):
    def boom(*a, **kw):
        raise ConnectionError("no route")
    monkeypatch.setattr(opspilot_agent.live, "build_incident", boom)
    with make(prometheus="http://prom:9090") as c:
        iid = c.post("/api/alertmanager", json=body(firing())).json()["created"][0]
        d = c.get(f"/api/incidents/{iid}").json()["diagnosis"]
    assert d["verdict"] == "unknown" and "could not read live data (ConnectionError)" in d["summary"]


def test_same_alert_only_once_and_resolution_is_audited():
    with make() as c:
        first = c.post("/api/alertmanager", json=body(firing())).json()
        again = c.post("/api/alertmanager", json=body(firing())).json()
        assert again == {"created": [], "duplicates": 1, "resolved": 0, "ignored": 0}
        later = c.post("/api/alertmanager", json=body(firing(starts="2026-12-05T11:00:00Z"))).json()
        assert len(later["created"]) == 1                      # a new occurrence is a new incident
        done = c.post("/api/alertmanager", json=body(firing(status="resolved"))).json()
        assert done["resolved"] == 1
        assert c.post("/api/alertmanager", json=body(firing(status="resolved"))).json()["resolved"] == 0
        audit = c.get(f"/api/incidents/{first['created'][0]}").json()["audit"]
        assert [(a["actor"], a["action"]) for a in audit] == [("opspilot-agent", "created"),
                                                              ("alertmanager", "resolved")]


def test_resolved_alert_we_never_saw_is_ignored_quietly():
    with make() as c:
        out = c.post("/api/alertmanager", json=body(firing(status="resolved"))).json()
    assert out == {"created": [], "duplicates": 0, "resolved": 0, "ignored": 0}


def test_alert_without_a_service_is_ignored():
    a = firing()
    del a["labels"]["app_kubernetes_io_name"]
    with make() as c:
        assert c.post("/api/alertmanager", json=body(a)).json()["ignored"] == 1
        assert c.get("/api/incidents").json() == []


def test_token_is_required_when_configured():
    with make(token="s3cret") as c:
        assert c.post("/api/alertmanager", json=body(firing())).status_code == 401
        bad = {"Authorization": "Bearer nope"}
        assert c.post("/api/alertmanager", json=body(firing()), headers=bad).status_code == 401
        ok = {"Authorization": "Bearer s3cret"}
        assert c.post("/api/alertmanager", json=body(firing()), headers=ok).status_code == 200


@pytest.mark.parametrize("payload", [
    [], {"alerts": "x"}, {"alerts": [{"status": "firing"}]},
    {"alerts": [{**firing(), "status": "weird"}]},
    {"alerts": [{**firing(), "labels": {"severity": 1}}]},
    {"alerts": [firing()] * 51},
])
def test_bad_payloads_are_rejected(payload):
    with make() as c:
        assert c.post("/api/alertmanager", json=payload).status_code == 400
        assert c.get("/api/incidents").json() == []


def test_html_shows_alertmanager_incident():
    with make() as c:
        iid = c.post("/api/alertmanager", json=body(firing())).json()["created"][0]
        page = c.get(f"/app/incidents/{iid}").text
    assert "from alertmanager" in page and "Unknown" in page


def test_database_from_step_13_is_upgraded(tmp_path):
    import sqlite3
    db = tmp_path / "old.db"
    con = sqlite3.connect(db)
    con.executescript("""CREATE TABLE incidents (id INTEGER PRIMARY KEY AUTOINCREMENT, created_at REAL NOT NULL,
        alert_name TEXT NOT NULL, service TEXT NOT NULL, source TEXT NOT NULL, status TEXT NOT NULL,
        diagnosis TEXT NOT NULL);
        INSERT INTO incidents (created_at, alert_name, service, source, status, diagnosis)
        VALUES (1, 'A', 'inventory', 'scenario:x', 'open', '{}');""")
    con.commit(); con.close()
    s = Store(str(db))
    assert s.get(1)["alert_key"] is None and s.get(1)["status"] == "open"


def test_send_test_alert_payload_is_accepted():
    import importlib.util
    spec = importlib.util.spec_from_file_location("send_test_alert", ROOT / "dashboard" / "send_test_alert.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    with make() as c:
        out = c.post("/api/alertmanager", json=mod.payload("orders", "firing", "2026-12-05T10:00:00Z")).json()
        assert len(out["created"]) == 1
        again = c.post("/api/alertmanager", json=mod.payload("orders", "resolved", "2026-12-05T10:00:00Z")).json()
        assert again["resolved"] == 1

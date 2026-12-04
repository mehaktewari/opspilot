from markupsafe import escape
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.executor import Settings
from app.main import create_app
from app.store import Store

SCENARIOS = Path(__file__).resolve().parents[2] / "agent" / "scenarios"
POLICY = Path(__file__).resolve().parents[2] / "policies" / "execute.rego"
NO_REPO = Settings(None, False, POLICY)


@pytest.fixture
def client():
    app = create_app(Store(":memory:"), SCENARIOS, seed=False, settings=NO_REPO)
    with TestClient(app) as c:
        yield c


def add(client, name):
    r = client.post("/api/incidents", json={"scenario": name})
    assert r.status_code == 201, r.text
    return r.json()


def test_health(client):
    assert client.get("/healthz").json() == {"status": "ok"}


def test_empty_list_page(client):
    r = client.get("/")
    assert r.status_code == 200
    assert "No incidents yet" in r.text


def test_scenario_is_diagnosed_and_listed(client):
    inc = add(client, "bad-deploy")
    assert inc["status"] == "open"
    assert inc["diagnosis"]["verdict"] == "bad_deploy"
    assert inc["diagnosis"]["action"]["kind"] == "git_revert"
    page = client.get("/").text
    assert inc["alert_name"] in page and "Bad deploy" in page


def test_detail_page_shows_evidence_and_buttons(client):
    inc = add(client, "bad-deploy")
    page = client.get(f"/incidents/{inc['id']}").text
    assert str(escape(inc["diagnosis"]["summary"])) in page
    for e in inc["diagnosis"]["evidence"]:
        assert str(escape(e["detail"])) in page
    assert "Approve" in page and "Reject" in page
    assert inc["diagnosis"]["suspect_commit"] in page


def test_approve_records_who_and_shows_revert_command(client):
    inc = add(client, "bad-deploy")
    r = client.post(f"/incidents/{inc['id']}/approve", data={"approver": "Mehak", "note": "matches the deploy"},
                    follow_redirects=False)
    assert r.status_code == 303
    got = client.get(f"/api/incidents/{inc['id']}").json()
    assert got["status"] == "approved"
    assert [a["action"] for a in got["audit"]] == ["created", "approved"]
    assert got["audit"][-1]["actor"] == "Mehak"
    assert got["audit"][-1]["note"] == "matches the deploy"
    page = client.get(f"/incidents/{inc['id']}").text
    assert f"git revert --no-edit {inc['diagnosis']['action']['target']}" in page
    assert "<form" not in page


def test_cannot_decide_twice(client):
    inc = add(client, "bad-deploy")
    assert client.post(f"/incidents/{inc['id']}/approve", data={"approver": "a"}).status_code == 200
    r = client.post(f"/incidents/{inc['id']}/reject", data={"approver": "b"})
    assert r.status_code == 409
    assert client.get(f"/api/incidents/{inc['id']}").json()["status"] == "approved"


def test_reject(client):
    inc = add(client, "dependency-failure")
    r = client.post(f"/api/incidents/{inc['id']}/decision", json={"approver": "Mehak", "approve": False})
    assert r.status_code == 200
    assert r.json()["status"] == "rejected"
    assert "git revert" not in client.get(f"/incidents/{inc['id']}").text


def test_false_alarm_is_closed_and_cannot_be_approved(client):
    inc = add(client, "false-alarm")
    assert inc["status"] == "closed"
    r = client.post(f"/incidents/{inc['id']}/approve", data={"approver": "Mehak"})
    assert r.status_code == 409


@pytest.mark.parametrize("approver", ["", "   ", "<script>", "x" * 65])
def test_approver_is_required_and_validated(client, approver):
    inc = add(client, "bad-deploy")
    r = client.post(f"/incidents/{inc['id']}/approve", data={"approver": approver})
    assert r.status_code in (400, 422)
    assert client.get(f"/api/incidents/{inc['id']}").json()["status"] == "open"


def test_unknown_incident_is_404(client):
    assert client.get("/incidents/999").status_code == 404
    assert client.post("/incidents/999/approve", data={"approver": "a"}).status_code == 404


@pytest.mark.parametrize("name", ["../../etc/passwd", "bad-deploy.json", "BAD", "a/b"])
def test_scenario_name_cannot_escape_the_folder(client, name):
    assert client.post("/api/incidents", json={"scenario": name}).status_code == 400


def test_missing_scenario_is_404(client):
    assert client.post("/api/incidents", json={"scenario": "nope"}).status_code == 404


def test_raw_incident_json_is_accepted(client):
    import json
    body = json.loads((SCENARIOS / "orders-code-bug.json").read_text())
    r = client.post("/api/incidents", json=body)
    assert r.status_code == 201
    assert r.json()["source"] == "api"
    assert r.json()["diagnosis"]["root_cause_service"] == "orders"


def test_bad_incident_json_is_400(client):
    assert client.post("/api/incidents", json={"alert": {}}).status_code == 400


def test_seeding_loads_every_scenario_once():
    store = Store(":memory:")
    create_app(store, SCENARIOS, seed=True, settings=NO_REPO)
    create_app(store, SCENARIOS, seed=True, settings=NO_REPO)   # a restart must not duplicate them
    assert len(store.list()) == len(list(SCENARIOS.glob("*.json")))


def test_html_escapes_untrusted_text(client):
    import json
    body = json.loads((SCENARIOS / "bad-deploy.json").read_text())
    body["alert"]["name"] = "<img src=x onerror=alert(1)>"
    iid = client.post("/api/incidents", json=body).json()["id"]
    for page in (client.get("/").text, client.get(f"/incidents/{iid}").text):
        assert "<img src=x" not in page and "&lt;img src=x" in page

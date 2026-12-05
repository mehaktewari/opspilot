from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from markupsafe import escape

from app.executor import Settings
from app.main import create_app
from app.store import Store

from .web import sign_in

SCENARIOS = Path(__file__).resolve().parents[2] / "agent" / "scenarios"
POLICY = Path(__file__).resolve().parents[2] / "policies" / "execute.rego"
NO_REPO = Settings(None, False, POLICY)


@pytest.fixture
def client():
    app = create_app(Store(":memory:"), SCENARIOS, seed=False, settings=NO_REPO, llm_config=None, api_token=None)
    with TestClient(app) as c:
        c.csrf = sign_in(c, "mehak", "approver")
        yield c


def add(client, name):
    r = client.post("/api/incidents", json={"scenario": name})
    assert r.status_code == 201, r.text
    return r.json()


def approve(client, iid, note="", decision="approve"):
    return client.post(f"/app/incidents/{iid}/{decision}", data={"note": note, "csrf": client.csrf},
                       follow_redirects=False)


def test_health(client):
    assert client.get("/healthz").json() == {"status": "ok"}


def test_empty_dashboard(client):
    page = client.get("/app").text
    assert "No incidents yet" in page and "Mehak" in page


def test_scenario_is_diagnosed_and_listed(client):
    inc = add(client, "bad-deploy")
    assert inc["status"] == "open"
    assert inc["diagnosis"]["verdict"] == "bad_deploy"
    assert inc["diagnosis"]["action"]["kind"] == "git_revert"
    page = client.get("/app").text
    assert inc["alert_name"] in page and "Bad deploy" in page and "Needs a decision" in page


def test_detail_page_shows_evidence_and_buttons(client):
    inc = add(client, "bad-deploy")
    page = client.get(f"/app/incidents/{inc['id']}").text
    assert str(escape(inc["diagnosis"]["summary"])) in page
    for e in inc["diagnosis"]["evidence"]:
        assert str(escape(e["detail"])) in page
    assert "Approve" in page and "Reject" in page and "You approve as <b>mehak</b>" in page
    assert inc["diagnosis"]["suspect_commit"] in page


def test_old_links_still_work(client):
    inc = add(client, "bad-deploy")
    r = client.get(f"/incidents/{inc['id']}", follow_redirects=False)
    assert r.status_code == 301 and r.headers["location"] == f"/app/incidents/{inc['id']}"


def test_approve_records_the_signed_in_user(client):
    inc = add(client, "bad-deploy")
    assert approve(client, inc["id"], "matches the deploy").status_code == 303
    got = client.get(f"/api/incidents/{inc['id']}").json()
    assert got["status"] == "approved"
    assert [(a["actor"], a["action"], a["note"]) for a in got["audit"]][-1] == ("mehak", "approved", "matches the deploy")
    page = client.get(f"/app/incidents/{inc['id']}").text
    assert f"git revert --no-edit {inc['diagnosis']['action']['target']}" in page
    assert "Note for the record" not in page


def test_cannot_decide_twice(client):
    inc = add(client, "bad-deploy")
    approve(client, inc["id"])
    assert approve(client, inc["id"], decision="reject").status_code == 409
    assert client.get(f"/api/incidents/{inc['id']}").json()["status"] == "approved"


def test_reject_through_the_api(client):
    inc = add(client, "dependency-failure")
    r = client.post(f"/api/incidents/{inc['id']}/decision", json={"approve": False, "note": "not now"})
    assert r.status_code == 200 and r.json()["status"] == "rejected"
    assert r.json()["audit"][-1]["actor"] == "mehak"


def test_false_alarm_is_closed_and_cannot_be_approved(client):
    inc = add(client, "false-alarm")
    assert inc["status"] == "closed"
    assert approve(client, inc["id"]).status_code == 409


def test_note_is_limited(client):
    inc = add(client, "bad-deploy")
    assert approve(client, inc["id"], "x" * 501).status_code == 400
    assert client.get(f"/api/incidents/{inc['id']}").json()["status"] == "open"


def test_unknown_incident_is_404(client):
    assert client.get("/app/incidents/999").status_code == 404
    assert approve(client, 999).status_code == 404
    assert client.get("/api/incidents/999").status_code == 404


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


def test_search_and_filters(client):
    for n in ("bad-deploy", "dependency-failure", "orders-code-bug"):
        add(client, n)
    page = client.get("/app?q=c0ffee1").text          # "from scenario:..." only appears in the table
    assert "scenario:orders-code-bug" in page and "scenario:bad-deploy" not in page
    page = client.get("/app?verdict=dependency_failure").text
    assert "Upstream failure" in page and "scenario:bad-deploy" not in page
    assert "No incident matches" in client.get("/app?q=nothing-like-this").text


def test_seeding_loads_every_scenario_once():
    store = Store(":memory:")
    create_app(store, SCENARIOS, seed=True, settings=NO_REPO, llm_config=None)
    create_app(store, SCENARIOS, seed=True, settings=NO_REPO, llm_config=None)   # a restart must not duplicate
    assert len(store.list()) == len(list(SCENARIOS.glob("*.json")))


def test_html_escapes_untrusted_text(client):
    import json
    body = json.loads((SCENARIOS / "bad-deploy.json").read_text())
    body["alert"]["name"] = "<img src=x onerror=alert(1)>"
    iid = client.post("/api/incidents", json=body).json()["id"]
    for page in (client.get("/app").text, client.get(f"/app/incidents/{iid}").text):
        assert "<img src=x" not in page and "&lt;img src=x" in page

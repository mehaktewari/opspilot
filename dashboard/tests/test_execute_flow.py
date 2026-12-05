"""The whole flow through the dashboard: sandbox repo -> diagnose -> approve -> policy -> revert."""
import importlib.util
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.executor import Settings
from app.main import create_app
from app.store import Store

from .web import sign_in

ROOT = Path(__file__).resolve().parents[2]
POLICY = ROOT / "policies" / "execute.rego"
spec = importlib.util.spec_from_file_location("demo_sandbox", ROOT / "dashboard" / "demo_sandbox.py")
demo_sandbox = importlib.util.module_from_spec(spec)
spec.loader.exec_module(demo_sandbox)


@pytest.fixture
def setup(tmp_path):
    sandbox = tmp_path / "sandbox"
    body = demo_sandbox.build(sandbox)
    app = create_app(Store(":memory:"), ROOT / "agent" / "scenarios", seed=False,
                     settings=Settings(sandbox, False, POLICY), llm_config=None, api_token=None)
    with TestClient(app) as c:
        c.csrf = sign_in(c, "mehak", "approver")
        inc = c.post("/api/incidents", json=body).json()
        yield c, inc, sandbox


def approve(c, iid):
    assert c.post(f"/app/incidents/{iid}/approve", data={"csrf": c.csrf}).status_code == 200


def test_sandbox_incident_blames_the_real_bad_commit(setup):
    c, inc, sandbox = setup
    d = inc["diagnosis"]
    assert d["verdict"] == "bad_deploy" and d["root_cause_service"] == "inventory"
    assert d["suspect_commit"] == demo_sandbox.git(sandbox, "rev-parse", "--short", "HEAD")


def test_no_run_button_before_approval(setup):
    c, inc, _ = setup
    page = c.get(f"/app/incidents/{inc['id']}").text
    assert "Safety check" not in page and "Run the revert" not in page
    r = c.post(f"/api/incidents/{inc['id']}/execute", json={})
    assert r.status_code == 403
    assert any("must be approved" in x for x in r.json()["reasons"])


def test_full_flow(setup):
    c, inc, sandbox = setup
    iid = inc["id"]
    approve(c, iid)
    page = c.get(f"/app/incidents/{iid}").text
    assert "policies/execute.rego allows this revert." in page and "Run the revert" in page

    r = c.post(f"/app/incidents/{iid}/execute", data={"csrf": c.csrf}, follow_redirects=False)
    assert r.status_code == 303
    got = c.get(f"/api/incidents/{iid}").json()
    assert got["status"] == "fixed"
    assert [a["action"] for a in got["audit"]] == ["created", "approved", "executed"]
    assert got["audit"][-1]["actor"] == "opspilot-executor"
    assert "requested by mehak" in got["audit"][-1]["note"]
    assert 'BUGGY: "false"' in (sandbox / demo_sandbox.VALUES).read_text()
    assert "Fixed: OpsPilot reverted" in c.get(f"/app/incidents/{iid}").text

    again = c.post(f"/api/incidents/{iid}/execute", json={})
    assert again.status_code == 403 and not again.json()["ran"]
    assert c.get(f"/api/incidents/{iid}").json()["audit"][-1]["action"] == "blocked"


def test_blocked_run_is_audited_and_changes_nothing(setup):
    c, inc, sandbox = setup
    iid = inc["id"]
    approve(c, iid)
    (sandbox / "scratch.txt").write_text("uncommitted")
    page = c.get(f"/app/incidents/{iid}").text
    assert "policies/execute.rego blocks this revert" in page and "the repository has uncommitted changes" in page
    assert "Run the revert" not in page
    r = c.post(f"/api/incidents/{iid}/execute", json={})
    assert r.status_code == 403
    got = c.get(f"/api/incidents/{iid}").json()
    assert got["status"] == "approved" and got["audit"][-1]["action"] == "blocked"
    assert 'BUGGY: "true"' in (sandbox / demo_sandbox.VALUES).read_text()


def test_only_approvers_can_run_it(setup):
    c, inc, sandbox = setup
    approve(c, inc["id"])
    sign_in(c, "viewer1", "viewer")
    assert c.post(f"/api/incidents/{inc['id']}/execute", json={}).status_code == 403
    assert 'BUGGY: "true"' in (sandbox / demo_sandbox.VALUES).read_text()


def test_unknown_incident(setup):
    c, _, _ = setup
    assert c.post("/api/incidents/999/execute", json={}).status_code == 404


def test_sandbox_refuses_a_non_empty_folder(tmp_path):
    (tmp_path / "x").mkdir()
    (tmp_path / "x" / "file").write_text("keep me")
    with pytest.raises(SystemExit):
        demo_sandbox.build(tmp_path / "x")
    assert (tmp_path / "x" / "file").read_text() == "keep me"

"""Slack: messages, signatures, linking accounts, and the buttons doing exactly what the web page does."""
from __future__ import annotations

import importlib.util
import json
import re
import time
from pathlib import Path
from urllib.parse import urlencode

from fastapi.testclient import TestClient

from app import slack
from app.alerts import AlertSettings
from app.executor import Settings
from app.main import create_app
from app.store import Store

from .web import sign_in

ROOT = Path(__file__).resolve().parents[2]
POLICY = ROOT / "policies" / "execute.rego"
SECRET = "test-signing-secret"
TEAM, ME, OTHER = "T0TEAM", "U0MEHAK", "U0OTHER"
spec = importlib.util.spec_from_file_location("demo_sandbox", ROOT / "dashboard" / "demo_sandbox.py")
demo_sandbox = importlib.util.module_from_spec(spec)
spec.loader.exec_module(demo_sandbox)


class FakeSlack:
    """Stands in for the Slack Web API: records every call, answers like Slack does."""

    def __init__(self):
        self.calls: list[tuple[str, dict]] = []
        self.fail: str | None = None
        self.n = 0

    def __call__(self, method: str, payload: dict) -> dict:
        self.calls.append((method, json.loads(json.dumps(payload))))
        if self.fail:
            return {"ok": False, "error": self.fail}
        self.n += 1
        return {"ok": True, "channel": payload.get("channel", "C0CHAN"), "ts": f"1700000000.{self.n:06d}"}

    def of(self, method: str) -> list[dict]:
        return [p for m, p in self.calls if m == method]


SETTINGS = slack.SlackSettings(bot_token="xoxb-test", channel="C0CHAN", signing_secret=SECRET,
                               base_url="https://opspilot.test")


def make(settings=SETTINGS, repo=None, alert_settings=None):
    fake = FakeSlack()
    app = create_app(Store(":memory:"), ROOT / "agent" / "scenarios", seed=False,
                     settings=Settings(repo, False, POLICY), llm_config=None, api_token=None,
                     alert_settings=alert_settings, slack_settings=settings, slack_transport=fake,
                     slack_sync=True, slack_socket=False)
    c = TestClient(app)
    c.fake = fake
    return c


def blocks_text(blocks) -> str:
    return json.dumps(blocks)


def buttons(blocks) -> list[str]:
    return [e["action_id"] for b in blocks if b["type"] == "actions" for e in b["elements"]]


def press(c, action: str, iid: int, user: str = ME, team: str = TEAM, ts: int | None = None,
          secret: str = SECRET, trigger: str = "trig-1"):
    payload = {"type": "block_actions", "user": {"id": user, "team_id": team}, "team": {"id": team},
               "trigger_id": trigger, "channel": {"id": "C0CHAN"},
               "actions": [{"action_id": action, "value": str(iid)}]}
    return post_payload(c, payload, ts=ts, secret=secret)


def submit_code(c, code: str, user: str = ME, team: str = TEAM):
    payload = {"type": "view_submission", "user": {"id": user, "team_id": team}, "team": {"id": team},
               "view": {"callback_id": slack.LINK_VIEW,
                        "state": {"values": {"code_block": {"code": {"type": "plain_text_input", "value": code}}}}}}
    return post_payload(c, payload)


def post_payload(c, payload: dict, ts: int | None = None, secret: str = SECRET):
    body = urlencode({"payload": json.dumps(payload)}).encode()
    stamp = str(ts if ts is not None else int(time.time()))
    return c.post("/api/slack/actions", content=body, headers={
        "Content-Type": "application/x-www-form-urlencoded",
        "X-Slack-Request-Timestamp": stamp, "X-Slack-Signature": slack.sign(secret, stamp, body)})


def get_code(c) -> str:
    csrf = c.headers["X-CSRF-Token"]
    page = c.post("/app/account/slack-code", data={"csrf": csrf}).text
    return re.search(r"OPS-[A-Z0-9]{5}-[A-Z0-9]{5}", page).group(0)


def link(c, username="mehak", role="approver", user=ME) -> None:
    sign_in(c, username, role)
    r = submit_code(c, get_code(c), user=user)
    assert r.status_code == 200 and r.json()["response_action"] == "update", r.text


def new_incident(c, scenario="bad-deploy") -> int:
    if "X-CSRF-Token" not in c.headers:
        sign_in(c, "mehak", "approver")
    r = c.post("/api/incidents", json={"scenario": scenario})
    assert r.status_code == 201, r.text
    return r.json()["id"]


# ---------- settings ----------
def test_misconfigured_slack_keeps_the_app_running(monkeypatch):
    monkeypatch.setenv("SLACK_BOT_TOKEN", "not-a-bot-token")
    monkeypatch.setenv("SLACK_CHANNEL", "C0123ABC")
    app = create_app(Store(":memory:"), seed=False, llm_config=None, api_token=None, slack_socket=False)
    assert app.state.slack_status.startswith("off (SLACK_BOT_TOKEN must be")


# ---------- signatures ----------
def test_endpoint_rejects_unsigned_old_and_forged_requests():
    with make() as c:
        iid = new_incident(c)
        assert press(c, "opspilot_approve", iid, secret="guessed").status_code == 401
        assert press(c, "opspilot_approve", iid, ts=int(time.time()) - 600).status_code == 401
        r = c.post("/api/slack/actions", content=b"payload={}", headers={"Content-Type": "application/x-www-form-urlencoded"})
        assert r.status_code == 401
        assert c.get(f"/api/incidents/{iid}").json()["status"] == "open"
        assert not c.fake.of("views.open")


def test_endpoint_is_off_without_a_signing_secret():
    settings = slack.SlackSettings(bot_token="xoxb-test", channel="C0CHAN", app_token="xapp-x")
    with make(settings) as c:
        assert press(c, "opspilot_approve", 1).status_code == 404


def test_endpoint_rejects_junk_even_when_signed():
    with make() as c:
        body = b"nothing=here"
        stamp = str(int(time.time()))
        r = c.post("/api/slack/actions", content=body, headers={
            "Content-Type": "application/x-www-form-urlencoded",
            "X-Slack-Request-Timestamp": stamp, "X-Slack-Signature": slack.sign(SECRET, stamp, body)})
        assert r.status_code == 400


# ---------- messages ----------
def test_new_incident_is_posted_with_buttons():
    with make() as c:
        iid = new_incident(c)
        posts = c.fake.of("chat.postMessage")
        assert len(posts) == 1
        p = posts[0]
        assert p["channel"] == "C0CHAN" and p["unfurl_links"] is False
        assert p["text"].startswith(f"OpsPilot #{iid}: ")
        assert buttons(p["blocks"]) == ["opspilot_approve", "opspilot_reject", "opspilot_open"]
        assert f"https://opspilot.test/app/incidents/{iid}" in blocks_text(p["blocks"])
        assert "Bad deploy" in blocks_text(p["blocks"])
        assert c.app.state.store.slack_message(iid) == {"channel": "C0CHAN", "ts": "1700000000.000001"}


def test_false_alarms_are_not_posted():
    with make() as c:
        new_incident(c, "false-alarm")
        assert not c.fake.of("chat.postMessage")


# ---------- linking ----------
def test_unlinked_person_gets_the_link_form_and_nothing_changes():
    with make() as c:
        iid = new_incident(c)
        assert press(c, "opspilot_approve", iid).status_code == 200
        opened = c.fake.of("views.open")
        assert len(opened) == 1 and opened[0]["trigger_id"] == "trig-1"
        assert opened[0]["view"]["callback_id"] == slack.LINK_VIEW
        assert "https://opspilot.test/app/account" in json.dumps(opened[0]["view"])
        assert c.get(f"/api/incidents/{iid}").json()["status"] == "open"


def test_link_with_a_code_then_approve_counts_as_that_person():
    with make() as c:
        iid = new_incident(c)
        link(c, "mehak", "approver")
        assert c.app.state.store.user_by_slack(f"{TEAM}:{ME}")["username"] == "mehak"

        assert press(c, "opspilot_approve", iid).status_code == 200
        got = c.get(f"/api/incidents/{iid}").json()
        assert got["status"] == "approved"
        assert got["audit"][-1] == {**got["audit"][-1], "actor": "mehak", "action": "approved", "note": "via Slack"}
        update = c.fake.of("chat.update")[-1]
        assert update["ts"] == "1700000000.000001" and buttons(update["blocks"]) == ["opspilot_run", "opspilot_open"]

        # a second press (or a press on an old message) does not decide twice
        press(c, "opspilot_reject", iid)
        assert c.get(f"/api/incidents/{iid}").json()["status"] == "approved"
        assert "already decided" in c.fake.of("chat.postEphemeral")[-1]["text"]


def test_reject_from_slack():
    with make() as c:
        iid = new_incident(c)
        link(c)
        press(c, "opspilot_reject", iid)
        assert c.get(f"/api/incidents/{iid}").json()["status"] == "rejected"
        assert buttons(c.fake.of("chat.update")[-1]["blocks"]) == ["opspilot_open"]


def test_viewer_in_slack_cannot_approve():
    with make() as c:
        iid = new_incident(c)
        link(c, "riya", "viewer", user=OTHER)
        press(c, "opspilot_approve", iid, user=OTHER)
        assert c.get(f"/api/incidents/{iid}").json()["status"] == "open"
        msg = c.fake.of("chat.postEphemeral")[-1]
        assert msg["user"] == OTHER and "viewer" in msg["text"]


def test_same_slack_user_in_another_workspace_is_not_the_same_person():
    with make() as c:
        iid = new_incident(c)
        link(c)
        press(c, "opspilot_approve", iid, team="T0ELSE")
        assert c.get(f"/api/incidents/{iid}").json()["status"] == "open"
        assert c.fake.of("views.open")


def test_codes_work_once_and_expire():
    with make() as c:
        sign_in(c, "mehak", "approver")
        code = get_code(c)
        assert submit_code(c, code).json()["response_action"] == "update"
        assert submit_code(c, code, user=OTHER).json()["response_action"] == "errors"   # used already
        assert c.app.state.store.user_by_slack(f"{TEAM}:{OTHER}") is None
        r = c.post("/app/account/slack-code", data={"csrf": c.headers["X-CSRF-Token"]})
        assert r.status_code == 409 and "already linked" in r.text
        c.post("/app/account/slack/unlink", data={"csrf": c.headers["X-CSRF-Token"]})

        code = get_code(c)
        store = c.app.state.store
        with store.db:
            store.db.execute("UPDATE slack_codes SET expires_at = ?", (time.time() - 1,))
        assert submit_code(c, code).json()["response_action"] == "errors"          # too old

        first, second = get_code(c), get_code(c)                                      # a new code replaces the old
        assert submit_code(c, first).json()["response_action"] == "errors"
        assert submit_code(c, second).json()["response_action"] == "update"


def test_codes_are_typed_loosely_but_stored_hashed():
    with make() as c:
        sign_in(c, "mehak", "approver")
        code = get_code(c)
        rows = c.app.state.store.db.execute("SELECT code_hash FROM slack_codes").fetchall()
        assert code not in json.dumps([tuple(r) for r in rows])
        assert submit_code(c, "  " + code.lower().replace("-", " ") + " ").json()["response_action"] == "update"


def test_wrong_codes_are_throttled():
    with make() as c:
        sign_in(c, "mehak", "approver")
        for _ in range(5):
            assert "wrong" in submit_code(c, "OPS-AAAAA-AAAAA").json()["errors"]["code_block"]
        good = get_code(c)
        r = submit_code(c, good).json()
        assert r["response_action"] == "errors" and "Too many" in r["errors"]["code_block"]
        assert c.app.state.store.user_by_slack(f"{TEAM}:{ME}") is None


def test_a_slack_account_belongs_to_one_person():
    with make() as c:
        link(c, "mehak", "approver")
        sign_in(c, "riya", "approver")
        r = submit_code(c, get_code(c)).json()
        assert r["response_action"] == "errors" and "already linked" in r["errors"]["code_block"]
        assert c.app.state.store.user_by_slack(f"{TEAM}:{ME}")["username"] == "mehak"


def test_code_is_never_in_a_url_and_needs_csrf():
    with make() as c:
        sign_in(c, "mehak", "approver")
        r = c.post("/app/account/slack-code", data={"csrf": "wrong"})
        assert r.status_code == 403
        r = c.post("/app/account/slack-code", data={"csrf": c.headers["X-CSRF-Token"]}, follow_redirects=False)
        assert r.status_code == 200 and "location" not in r.headers
        assert r.headers["cache-control"] == "no-store"


def test_account_page_without_slack():
    app = create_app(Store(":memory:"), seed=False, llm_config=None, api_token=None, slack_settings=None)
    with TestClient(app) as c:
        sign_in(c, "mehak", "viewer")
        assert "Slack is not set up" in c.get("/app/account").text
        assert c.post("/app/account/slack-code", data={"csrf": c.headers["X-CSRF-Token"]}).status_code == 409
        # and every Slack route is simply off
        assert c.post("/api/slack/actions", content=b"").status_code == 404


def test_unlink_yourself_and_by_an_admin():
    with make() as c:
        link(c, "mehak", "approver")
        store = c.app.state.store
        assert "Linked to Slack user" in c.get("/app/account").text
        c.post("/app/account/slack/unlink", data={"csrf": c.headers["X-CSRF-Token"]})
        assert store.user_by_slack(f"{TEAM}:{ME}") is None

        link(c, "mehak", "approver")
        uid = store.user_by_name("mehak")["id"]
        sign_in(c, "mehak", "approver")
        assert c.post(f"/app/users/{uid}/slack/unlink", data={"csrf": c.headers["X-CSRF-Token"]}).status_code == 403
        sign_in(c, "boss", "admin")
        page = c.get("/app/users").text
        assert "U0MEHAK" in page and "Slack: <b>on (channel C0CHAN" in page
        c.post(f"/app/users/{uid}/slack/unlink", data={"csrf": c.headers["X-CSRF-Token"]})
        assert store.user_by_slack(f"{TEAM}:{ME}") is None


# ---------- the web and Slack stay in step ----------
def test_web_decision_updates_the_slack_message():
    with make() as c:
        iid = new_incident(c)
        sign_in(c, "mehak", "approver")
        c.post(f"/app/incidents/{iid}/approve", data={"csrf": c.headers["X-CSRF-Token"]})
        update = c.fake.of("chat.update")[-1]
        assert "approved by *Mehak*" in blocks_text(update["blocks"])


def test_incidents_from_alertmanager_are_posted_and_resolutions_shown():
    alert = {"status": "firing", "startsAt": "2026-12-05T10:00:00Z", "fingerprint": "fp-1",
             "labels": {"alertname": "OpsPilotHighErrorRate", "severity": "critical", "namespace": "opspilot",
                        "app_kubernetes_io_name": "inventory"},
             "annotations": {"summary": "inventory is failing"}}
    with make(alert_settings=AlertSettings(None, ROOT, None)) as c:
        out = c.post("/api/alertmanager", json={"version": "4", "alerts": [alert]}).json()
        assert len(out["created"]) == 1 and len(c.fake.of("chat.postMessage")) == 1
        c.post("/api/alertmanager", json={"version": "4", "alerts": [{**alert, "status": "resolved"}]})
        assert "resolved" in blocks_text(c.fake.of("chat.update")[-1]["blocks"])


def test_slack_being_down_does_not_stop_incidents():
    with make() as c:
        c.fake.fail = "channel_not_found"
        iid = new_incident(c)
        assert c.get(f"/api/incidents/{iid}").json()["status"] == "open"
        sign_in(c, "boss", "admin")
        assert "Last Slack error: chat.postMessage: channel_not_found" in c.get("/app/users").text


def test_unknown_actions_and_payloads_are_ignored():
    with make() as c:
        iid = new_incident(c)
        link(c)
        before = len(c.fake.calls)
        assert press(c, "opspilot_open", iid).status_code == 200
        assert post_payload(c, {"type": "shortcut", "user": {"id": ME}}).status_code == 200
        assert post_payload(c, {"type": "block_actions", "user": {"id": "bad id!", "team_id": TEAM},
                                "actions": [{"action_id": "opspilot_approve", "value": str(iid)}]}).status_code == 200
        assert press(c, "opspilot_approve", "not-a-number").status_code == 200
        assert len(c.fake.calls) == before
        assert c.get(f"/api/incidents/{iid}").json()["status"] == "open"


# ---------- running the fix from Slack (real git repo, real policy) ----------
def test_run_the_fix_from_slack(tmp_path):
    sandbox = tmp_path / "sandbox"
    body = demo_sandbox.build(sandbox)
    with make(repo=sandbox) as c:
        sign_in(c, "mehak", "approver")
        iid = c.post("/api/incidents", json=body).json()["id"]
        link(c)
        press(c, "opspilot_run", iid)                         # not approved yet: the policy says no
        assert "safety policy said no" in c.fake.of("chat.postEphemeral")[-1]["text"]
        assert c.get(f"/api/incidents/{iid}").json()["status"] == "open"

        press(c, "opspilot_approve", iid)
        press(c, "opspilot_run", iid)
        got = c.get(f"/api/incidents/{iid}").json()
        assert got["status"] == "fixed"
        assert "requested by mehak" in got["audit"][-1]["note"]
        assert 'BUGGY: "false"' in (sandbox / demo_sandbox.VALUES).read_text()
        assert "reverted as" in c.fake.of("chat.postEphemeral")[-1]["text"]
        assert buttons(c.fake.of("chat.update")[-1]["blocks"]) == ["opspilot_open"]


# ---------- the real HTTP client and Socket Mode ----------
def test_app_starts_socket_mode_and_closes_it(monkeypatch):
    events = []

    class FakeSocket:
        def close(self):
            events.append("closed")

    monkeypatch.setattr(slack, "start_socket_mode", lambda s, b: events.append(("start", s.app_token)) or FakeSocket())
    s = slack.SlackSettings(bot_token="xoxb-1", channel="C0CHAN", app_token="xapp-1")
    app = create_app(Store(":memory:"), seed=False, llm_config=None, api_token=None, slack_settings=s,
                     slack_transport=FakeSlack(), slack_sync=True)
    with TestClient(app):
        assert events == [("start", "xapp-1")]
    assert events[-1] == "closed"

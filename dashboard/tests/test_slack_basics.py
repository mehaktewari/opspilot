"""Slack building blocks: settings, request signatures, message text, the HTTP client, Socket Mode."""
from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from app import slack

SECRET = "test-signing-secret"


def blocks_text(blocks) -> str:
    return json.dumps(blocks)


def buttons(blocks) -> list[str]:
    return [e["action_id"] for b in blocks if b["type"] == "actions" for e in b["elements"]]


def test_settings_from_env():
    assert not slack.SlackSettings.from_env({}).enabled
    s = slack.SlackSettings.from_env({"SLACK_BOT_TOKEN": "xoxb-1", "SLACK_CHANNEL": "C0123ABC",
                                      "SLACK_APP_TOKEN": "xapp-1", "OPSPILOT_URL": "https://ops.example.com/"})
    assert s.enabled and s.base_url == "https://ops.example.com" and s.mode == "Socket Mode"
    bad = [{"SLACK_BOT_TOKEN": "xoxp-user-token", "SLACK_CHANNEL": "C0123ABC"},
           {"SLACK_BOT_TOKEN": "xoxb-1", "SLACK_CHANNEL": "#incidents"},
           {"SLACK_BOT_TOKEN": "xoxb-1"},
           {"SLACK_BOT_TOKEN": "xoxb-1", "SLACK_CHANNEL": "C0123ABC", "SLACK_APP_TOKEN": "xoxb-2"},
           {"SLACK_BOT_TOKEN": "xoxb-1", "SLACK_CHANNEL": "C0123ABC", "OPSPILOT_URL": "javascript:alert(1)"},
           {"SLACK_BOT_TOKEN": "xoxb-1", "SLACK_CHANNEL": "C0123ABC", "OPSPILOT_URL": "https://a.com/x|<!channel>"}]
    for env in bad:
        with pytest.raises(slack.SlackConfigError):
            slack.SlackSettings.from_env(env)


def test_signature_checks():
    body, now = b"payload=%7B%7D", 1_800_000_000
    good = slack.sign(SECRET, str(now), body)
    assert slack.verify_signature(SECRET, str(now), good, body, now=now)
    assert slack.verify_signature(SECRET, str(now), good, body, now=now + 299)
    assert not slack.verify_signature(SECRET, str(now), good, body, now=now + 301)      # replayed later
    assert not slack.verify_signature(SECRET, str(now), good, body, now=now - 301)      # from the future
    assert not slack.verify_signature(SECRET, str(now), good, body + b"x", now=now)     # changed body
    assert not slack.verify_signature("other", str(now), good, body, now=now)           # wrong secret
    assert not slack.verify_signature(SECRET, str(now), good.upper(), body, now=now)
    assert not slack.verify_signature(SECRET, None, good, body, now=now)
    assert not slack.verify_signature(SECRET, "12ab", good, body, now=now)
    assert not slack.verify_signature(None, str(now), good, body, now=now)


def test_message_text_cannot_ping_everyone_or_add_links():
    inc = {"id": 7, "status": "open", "alert_name": "X", "service": "orders",
           "diagnosis": {"verdict": "bad_deploy", "summary": "boom <!channel> <https://evil.example|click> & more",
                         "confidence": 0.9, "root_cause_service": "<@U123>", "suspect_commit": "abc1234",
                         "action": {"kind": "git_revert", "target": "abc1234"}}}
    audit = [{"actor": "opspilot-agent", "action": "created", "note": "<!here> " + "x" * 5000}]
    text, blocks = slack.message(inc, audit, "http://h")
    dumped = blocks_text(blocks)
    assert "<!channel>" not in dumped and "<!here>" not in dumped and "<@U123>" not in dumped
    assert "<https://evil" not in dumped and "&lt;!channel&gt;" in dumped
    ctx = [b for b in blocks if b["type"] == "context"][0]["elements"][0]["text"]
    assert len(ctx) < 500


def test_plain_http_gets_a_link_not_a_link_button():
    inc = {"id": 4, "status": "fixed", "alert_name": "A", "service": "s",
           "diagnosis": {"verdict": "bad_deploy", "summary": "", "confidence": 0.9, "root_cause_service": "s",
                         "suspect_commit": "abc1234", "action": {"kind": "git_revert", "target": "abc1234"}}}
    _, blocks = slack.message(inc, [], "http://localhost:8080")
    assert buttons(blocks) == [] and "<http://localhost:8080/app/incidents/4|Open #4 in OpsPilot>" in blocks_text(blocks)
    _, blocks = slack.message({**inc, "status": "open"}, [], "http://localhost:8080")
    assert buttons(blocks) == ["opspilot_approve", "opspilot_reject"]


def test_message_follows_the_status():
    inc = {"id": 3, "status": "approved", "alert_name": "A", "service": "s",
           "diagnosis": {"verdict": "bad_deploy", "summary": "", "confidence": 0.9, "root_cause_service": "s",
                         "suspect_commit": "abc1234", "action": {"kind": "git_revert", "target": "abc1234"}}}
    audit = [{"actor": "mehak", "action": "approved", "note": "via Slack"}]
    _, blocks = slack.message(inc, audit, "https://h", display=lambda u: "Mehak T")
    assert buttons(blocks) == ["opspilot_run", "opspilot_open"]
    assert "approved by *Mehak T*" in blocks_text(blocks)
    for status in ("rejected", "fixed", "closed"):
        _, blocks = slack.message({**inc, "status": status}, audit, "https://h")
        assert buttons(blocks) == ["opspilot_open"]


def test_client_talks_to_the_slack_api_over_http():
    seen = {}

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            seen["path"] = self.path
            seen["auth"] = self.headers["Authorization"]
            seen["body"] = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            out = json.dumps({"ok": self.path.endswith("chat.postMessage"), "error": "invalid_auth",
                              "channel": "C1", "ts": "1.2"}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(out)

        def log_message(self, *a):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        s = slack.SlackSettings(bot_token="xoxb-abc", channel="C1", api_url=f"http://127.0.0.1:{server.server_port}/api")
        client = slack.SlackClient(s)
        assert client.call("chat.postMessage", channel="C1", text="hi")["ts"] == "1.2"
        assert seen == {"path": "/api/chat.postMessage", "auth": "Bearer xoxb-abc",
                        "body": {"channel": "C1", "text": "hi"}}
        with pytest.raises(slack.SlackError, match="chat.update: invalid_auth"):
            client.call("chat.update", channel="C1", ts="1.2", text="x")
    finally:
        server.shutdown()
        server.server_close()
    with pytest.raises(slack.SlackError, match=r"^chat.postMessage: \w+$"):   # no URL, no token in the error
        slack.SlackClient(s, timeout=2).call("chat.postMessage", channel="C1")


def test_socket_mode_acks_and_answers(monkeypatch):
    import slack_sdk.socket_mode as sm
    from slack_sdk.socket_mode.request import SocketModeRequest

    sent, made = [], {}

    class FakeSocketClient:
        def __init__(self, app_token, logger=None, web_client=None):
            made["token"] = app_token
            self.socket_mode_request_listeners = []

        def connect(self):
            made["connected"] = True

        def send_socket_mode_response(self, resp):
            sent.append(resp)

        def close(self):
            made["closed"] = True

    monkeypatch.setattr(sm, "SocketModeClient", FakeSocketClient)

    class FakeBridge:
        def handle(self, payload):
            return {"response_action": "errors"} if payload.get("type") == "view_submission" else None

    s = slack.SlackSettings(bot_token="xoxb-1", channel="C1", app_token="xapp-1")
    client = slack.start_socket_mode(s, FakeBridge())
    assert made == {"token": "xapp-1", "connected": True}
    listener = client.socket_mode_request_listeners[0]
    listener(client, SocketModeRequest("interactive", "env-1", {"type": "view_submission"}))
    listener(client, SocketModeRequest("interactive", "env-2", {"type": "block_actions"}))
    listener(client, SocketModeRequest("events_api", "env-3", {"type": "event_callback"}))
    assert [(r.envelope_id, r.payload) for r in sent] == [
        ("env-1", {"response_action": "errors"}), ("env-2", None), ("env-3", None)]

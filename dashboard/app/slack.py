"""Slack: post new incidents with Approve / Reject buttons, and act on the buttons.

What happens
  1. A new open incident is posted to SLACK_CHANNEL with the diagnosis and Approve / Reject buttons.
  2. Someone presses a button. OpsPilot looks up which OpsPilot account their Slack account is
     linked to, checks the role (approver or admin, exactly as on the web), and records the decision
     in the audit log under their OpsPilot username, with the note "via Slack".
  3. The Slack message is updated: who decided, and a "Run the fix" button once approved.
     Running the fix goes through the same safety policy (policies/execute.rego) as the web page.

How Slack reaches OpsPilot when a button is pressed (pick one, or both)
  Socket Mode: OpsPilot opens an outgoing connection to Slack (SLACK_APP_TOKEN, xapp-...).
    Nothing has to be reachable from the internet, so it works on a laptop or a private network.
  HTTP: Slack POSTs to https://<your OpsPilot>/api/slack/actions. Every request must carry a valid
    signature made with SLACK_SIGNING_SECRET and be at most 5 minutes old.

Linking accounts
  A Slack user counts for nothing until they link their account. The secret starts on the OpsPilot
  side: signed in, the person opens Account and presses "Get a Slack code" (single use, 10 minutes).
  Pressing any OpsPilot button in Slack while unlinked opens a small form that asks for that code.
  So nobody can tie their Slack account to someone else's OpsPilot account by sending them a link.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import Callable

log = logging.getLogger("opspilot.slack")

MAX_BODY = 64 * 1024
MAX_AGE = 300                 # seconds a signed request stays valid
CODE_TTL = 600                # seconds a link code stays valid
CODE_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"   # no 0/O, 1/I
ACTIONS = {"opspilot_approve", "opspilot_reject", "opspilot_run"}
LINK_VIEW = "opspilot_link"

VERDICT_LABEL = {
    "bad_deploy": "Bad deploy",
    "dependency_failure": "Upstream failure",
    "resource_pressure": "Restarts",
    "false_alarm": "False alarm",
    "unknown": "Unknown",
}
STATUS_LINE = {
    "open": ":rotating_light: Waiting for a decision",
    "approved": ":white_check_mark: Approved",
    "rejected": ":no_entry_sign: Rejected",
    "fixed": ":hammer_and_wrench: Fixed",
    "closed": ":white_circle: Closed",
}


class SlackConfigError(ValueError):
    pass


class SlackError(RuntimeError):
    pass


@dataclass(frozen=True)
class SlackSettings:
    bot_token: str | None = None        # xoxb-...  posts and updates messages
    channel: str | None = None          # channel ID, e.g. C0123456789 (the bot must be in it)
    app_token: str | None = None        # xapp-...  Socket Mode
    signing_secret: str | None = None   # HTTP mode: checks requests to /api/slack/actions
    base_url: str = "http://localhost:8080"   # where people open OpsPilot (links in messages)
    api_url: str = "https://slack.com/api"

    @property
    def enabled(self) -> bool:
        return bool(self.bot_token and self.channel)

    @property
    def mode(self) -> str:
        modes = [m for m, on in (("Socket Mode", self.app_token), ("HTTP", self.signing_secret)) if on]
        return " + ".join(modes) or "posts only, buttons need SLACK_APP_TOKEN or SLACK_SIGNING_SECRET"

    @classmethod
    def from_env(cls, env: dict | None = None) -> "SlackSettings":
        env = os.environ if env is None else env
        get = lambda k: (env.get(k) or "").strip() or None   # noqa: E731
        s = cls(bot_token=get("SLACK_BOT_TOKEN"), channel=get("SLACK_CHANNEL"), app_token=get("SLACK_APP_TOKEN"),
                signing_secret=get("SLACK_SIGNING_SECRET"),
                base_url=(get("OPSPILOT_URL") or "http://localhost:8080").rstrip("/"),
                api_url=(get("SLACK_API_URL") or "https://slack.com/api").rstrip("/"))
        if s.bot_token and not s.bot_token.startswith("xoxb-"):
            raise SlackConfigError("SLACK_BOT_TOKEN must be the bot token (starts with xoxb-)")
        if s.app_token and not s.app_token.startswith("xapp-"):
            raise SlackConfigError("SLACK_APP_TOKEN must be the app-level token (starts with xapp-)")
        if bool(s.bot_token) != bool(s.channel):
            raise SlackConfigError("set both SLACK_BOT_TOKEN and SLACK_CHANNEL")
        if s.channel and not re.fullmatch(r"[CGD][A-Z0-9]{6,}", s.channel):
            raise SlackConfigError("SLACK_CHANNEL must be a channel ID like C0123456789, not a #name")
        if not re.fullmatch(r"https?://[A-Za-z0-9.-]+(:\d{1,5})?(/[A-Za-z0-9._~/-]*)?", s.base_url):
            raise SlackConfigError("OPSPILOT_URL must be a plain http:// or https:// address, "
                                   "like http://localhost:8080 or https://opspilot.example.com")
        return s


class SlackClient:
    """Calls the Slack Web API with the bot token. `transport(method, payload) -> dict` replaces HTTP in tests."""

    def __init__(self, settings: SlackSettings, transport: Callable[[str, dict], dict] | None = None,
                 timeout: float = 10):
        self.settings, self.transport, self.timeout = settings, transport, timeout

    def call(self, method: str, **payload) -> dict:
        body = self.transport(method, payload) if self.transport else self._http(method, payload)
        if not body.get("ok"):
            raise SlackError(f"{method}: {body.get('error', 'unknown error')}")
        return body

    def _http(self, method: str, payload: dict) -> dict:
        req = urllib.request.Request(
            f"{self.settings.api_url}/{method}", data=json.dumps(payload).encode(), method="POST",
            headers={"Authorization": f"Bearer {self.settings.bot_token}",
                     "Content-Type": "application/json; charset=utf-8"})
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as r:   # noqa: S310 (https URL from settings)
                return json.loads(r.read(1_000_000) or b"{}")
        except urllib.error.HTTPError as e:
            raise SlackError(f"{method}: HTTP {e.code}" + (" (rate limited)" if e.code == 429 else "")) from None
        except (urllib.error.URLError, TimeoutError, OSError, ValueError) as e:
            raise SlackError(f"{method}: {type(e).__name__}") from None


# ---------- signatures (HTTP mode) ----------
def verify_signature(secret: str | None, timestamp: str | None, signature: str | None, body: bytes,
                     now: float | None = None) -> bool:
    """Slack's v0 signature: HMAC-SHA256 of "v0:<timestamp>:<body>", and at most MAX_AGE seconds old."""
    if not (secret and timestamp and signature) or not timestamp.isdigit():
        return False
    if abs((now if now is not None else time.time()) - int(timestamp)) > MAX_AGE:
        return False
    expected = "v0=" + hmac.new(secret.encode(), b"v0:" + timestamp.encode() + b":" + body,
                                hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected.encode(), signature.encode())


def sign(secret: str, timestamp: str, body: bytes) -> str:
    """What Slack sends. Used by tests and by scripts/slack_fake_click.py."""
    return "v0=" + hmac.new(secret.encode(), b"v0:" + timestamp.encode() + b":" + body, hashlib.sha256).hexdigest()


# ---------- link codes ----------
def new_code() -> str:
    raw = "".join(secrets.choice(CODE_ALPHABET) for _ in range(10))
    return f"OPS-{raw[:5]}-{raw[5:]}"


def normalize_code(text: str) -> str:
    t = re.sub(r"[\s-]", "", (text or "").upper())
    t = t[3:] if t.startswith("OPS") else t
    return t if re.fullmatch(f"[{CODE_ALPHABET}]{{10}}", t) else ""


def code_hash(code: str) -> str:
    return hashlib.sha256(normalize_code(code).encode()).hexdigest()


def slack_key(payload: dict) -> str | None:
    """'<team>:<user>' for the person who pressed the button."""
    user = payload.get("user") or {}
    team = user.get("team_id") or (payload.get("team") or {}).get("id")
    uid = user.get("id")
    if not (isinstance(team, str) and isinstance(uid, str) and re.fullmatch(r"[A-Z0-9]{2,20}", team)
            and re.fullmatch(r"[UW][A-Z0-9]{2,20}", uid)):
        return None
    return f"{team}:{uid}"


# ---------- messages ----------
def esc(text, limit: int = 500) -> str:
    """Slack mrkdwn: escape &, <, > (so nothing becomes a link or an @channel), and cap the length."""
    t = str(text or "")
    t = t if len(t) <= limit else t[: limit - 1] + "…"
    return t.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def plain(text, limit: int) -> str:
    t = " ".join(str(text or "").split())
    return t if len(t) <= limit else t[: limit - 1] + "…"


def message(inc: dict, audit: list[dict], base_url: str, display: Callable[[str], str] = str) -> tuple[str, list]:
    """The text and Block Kit blocks for one incident, in its current state."""
    d = inc["diagnosis"]
    act = d.get("action") or {}
    iid, status = inc["id"], inc["status"]
    verdict = VERDICT_LABEL.get(d.get("verdict"), d.get("verdict") or "?")
    url = f"{base_url}/app/incidents/{iid}"
    text = f"OpsPilot #{iid}: {plain(inc['alert_name'], 80)} on {plain(inc['service'], 60)} ({verdict})"

    if act.get("kind") == "git_revert":
        fix = f"Revert `{esc(act.get('target'), 40)}`"
    elif act.get("kind") == "investigate":
        fix = f"Investigate {esc(act.get('target'), 60)}"
    else:
        fix = "Nothing to do"
    fields = [f"*Verdict*\n{esc(verdict, 40)}", f"*Confidence*\n{float(d.get('confidence') or 0):.0%}",
              f"*Root cause*\n{esc(d.get('root_cause_service') or 'unknown', 60)}",
              f"*Proposed fix*\n{fix}"]
    if d.get("suspect_commit"):
        fields.insert(3, f"*Suspect commit*\n`{esc(d['suspect_commit'], 40)}`")

    blocks: list[dict] = [
        {"type": "header", "text": {"type": "plain_text", "emoji": True,
                                    "text": plain(f"#{iid} {inc['alert_name']} on {inc['service']}", 150)}},
        {"type": "section", "text": {"type": "mrkdwn", "text": esc(d.get("summary") or "", 900) or "_no summary_"}},
        {"type": "section", "fields": [{"type": "mrkdwn", "text": f} for f in fields]},
    ]

    decided = next((a for a in reversed(audit) if a["action"] in ("approved", "rejected")), None)
    line = STATUS_LINE.get(status, esc(status, 20))
    if decided and status in ("approved", "rejected", "fixed"):
        line += f" · {decided['action']} by *{esc(display(decided['actor']), 60)}*"
    line += f"  ·  <{url}|Open #{iid} in OpsPilot>"
    blocks.append({"type": "section", "text": {"type": "mrkdwn", "text": line}})

    # A link button only for https: Slack may refuse button links to plain http addresses like
    # http://localhost, and then the whole message would fail. The link in the line above always works.
    open_btn = [{"type": "button", "action_id": "opspilot_open", "url": url,
                 "text": {"type": "plain_text", "text": "Open in OpsPilot"}}] if url.startswith("https://") else []
    buttons: list[dict] = []
    if status == "open" and act.get("kind") in ("git_revert", "investigate"):
        what = f"revert {act.get('target')}" if act.get("kind") == "git_revert" else f"investigate {act.get('target')}"
        buttons += [
            {"type": "button", "action_id": "opspilot_approve", "value": str(iid), "style": "primary",
             "text": {"type": "plain_text", "text": "Approve"},
             "confirm": {"title": {"type": "plain_text", "text": "Approve the fix?"},
                         "text": {"type": "plain_text", "text": plain(f"Approve: {what}. It is recorded under your "
                                                                      "OpsPilot name.", 280)},
                         "confirm": {"type": "plain_text", "text": "Approve"},
                         "deny": {"type": "plain_text", "text": "Cancel"}}},
            {"type": "button", "action_id": "opspilot_reject", "value": str(iid), "style": "danger",
             "text": {"type": "plain_text", "text": "Reject"}},
        ]
    elif status == "approved" and act.get("kind") == "git_revert":
        buttons.append(
            {"type": "button", "action_id": "opspilot_run", "value": str(iid), "style": "primary",
             "text": {"type": "plain_text", "text": "Run the fix"},
             "confirm": {"title": {"type": "plain_text", "text": "Run the revert?"},
                         "text": {"type": "plain_text", "text": plain(
                             f"Revert {act.get('target')} now. The safety policy checks it first.", 280)},
                         "confirm": {"type": "plain_text", "text": "Run it"},
                         "deny": {"type": "plain_text", "text": "Cancel"}}})
    if buttons or open_btn:
        blocks.append({"type": "actions", "block_id": f"opspilot_{iid}", "elements": [*buttons, *open_btn]})

    last = audit[-1] if audit else None
    if last:
        note = f" — {esc(last['note'], 300)}" if last.get("note") else ""
        blocks.append({"type": "context", "elements": [{"type": "mrkdwn", "text": (
            f"Latest: {esc(display(last['actor']), 60)} *{esc(last['action'], 30)}*{note}")}]})
    return text, blocks


def link_view(base_url: str) -> dict:
    return {
        "type": "modal", "callback_id": LINK_VIEW,
        "title": {"type": "plain_text", "text": "Link to OpsPilot"},
        "submit": {"type": "plain_text", "text": "Link"},
        "close": {"type": "plain_text", "text": "Cancel"},
        "blocks": [
            {"type": "section", "text": {"type": "mrkdwn", "text": (
                "Your Slack account is not linked to OpsPilot yet, so OpsPilot does not know who you are.\n"
                f"1. Open <{base_url}/app/account|your OpsPilot account> (sign in if asked).\n"
                "2. Press *Get a Slack code*.\n3. Paste the code below.")}},
            {"type": "input", "block_id": "code_block", "label": {"type": "plain_text", "text": "Code"},
             "element": {"type": "plain_text_input", "action_id": "code", "max_length": 20,
                         "placeholder": {"type": "plain_text", "text": "OPS-XXXXX-XXXXX"}}},
        ],
    }


def done_view(text: str) -> dict:
    return {"type": "modal", "callback_id": LINK_VIEW + "_done",
            "title": {"type": "plain_text", "text": "Link to OpsPilot"},
            "close": {"type": "plain_text", "text": "Close"},
            "blocks": [{"type": "section", "text": {"type": "mrkdwn", "text": text}}]}


# ---------- posting and updating ----------
class Notifier:
    """Posts new incidents and keeps their Slack messages up to date. Never raises: Slack being down
    must not stop incidents from being created. One worker thread keeps posts and updates in order."""

    def __init__(self, settings: SlackSettings, store, client: SlackClient, sync: bool = False):
        self.settings, self.store, self.client = settings, store, client
        self._pool = None if sync else ThreadPoolExecutor(max_workers=1, thread_name_prefix="slack")
        self.last_error: str | None = None

    def submit(self, fn, *args) -> None:
        if self._pool:
            self._pool.submit(self._safe, fn, *args)
        else:
            self._safe(fn, *args)

    def _safe(self, fn, *args) -> None:
        try:
            fn(*args)
        except SlackError as e:
            self.last_error = str(e)
            log.warning("Slack: %s", e)
        except Exception:  # noqa: BLE001 (a bug here must not take the web app down)
            self.last_error = "internal error (see the server log)"
            log.exception("Slack: unexpected error")

    def display(self, username: str) -> str:
        u = self.store.user_by_name(username)
        return u["display_name"] if u else username

    def new(self, iid: int) -> None:
        self.submit(self._post, iid)

    def changed(self, iid: int) -> None:
        self.submit(self._update, iid)

    def _post(self, iid: int) -> None:
        inc = self.store.get(iid)
        if not inc or inc["status"] != "open" or self.store.slack_message(iid):
            return
        text, blocks = message(inc, self.store.audit(iid), self.settings.base_url, self.display)
        r = self.client.call("chat.postMessage", channel=self.settings.channel, text=text, blocks=blocks,
                             unfurl_links=False, unfurl_media=False)
        self.store.set_slack_message(iid, r["channel"], r["ts"])
        self.last_error = None

    def _update(self, iid: int) -> None:
        where = self.store.slack_message(iid)
        inc = self.store.get(iid)
        if not where or not inc:
            return
        text, blocks = message(inc, self.store.audit(iid), self.settings.base_url, self.display)
        self.client.call("chat.update", channel=where["channel"], ts=where["ts"], text=text, blocks=blocks)
        self.last_error = None


class Bridge:
    """Turns button presses into the same decide / execute calls the web page uses.

    decide(iid, user, note, approve) and execute(iid, user) -> (http_code, result) come from main.py,
    so roles, the audit log and the safety policy work exactly as on the web."""

    def __init__(self, settings: SlackSettings, store, notifier: Notifier, decide, execute, throttle):
        self.settings, self.store, self.notifier = settings, store, notifier
        self.decide, self.execute, self.throttle = decide, execute, throttle

    # Called by Socket Mode and by POST /api/slack/actions. Must return within 3 seconds:
    # button presses are handled on the worker thread; the link form is answered straight away.
    def handle(self, payload: dict) -> dict | None:
        kind = payload.get("type")
        if kind == "block_actions":
            pressed = [a for a in payload.get("actions") or [] if a.get("action_id") in ACTIONS]
            if pressed:
                self.notifier.submit(self._press, payload, pressed[0])
            return None
        if kind == "view_submission" and (payload.get("view") or {}).get("callback_id") == LINK_VIEW:
            return self._link(payload)
        return None

    def _tell(self, payload: dict, text: str) -> None:
        """A message only the person who pressed the button can see."""
        channel = (payload.get("channel") or {}).get("id") or (payload.get("container") or {}).get("channel_id")
        uid = (payload.get("user") or {}).get("id")
        if channel and uid:
            self.notifier.client.call("chat.postEphemeral", channel=channel, user=uid, text=text)

    def _press(self, payload: dict, action: dict) -> None:
        key = slack_key(payload)
        if not key:
            return
        user = self.store.user_by_slack(key)
        if not user:
            if payload.get("trigger_id"):
                self.notifier.client.call("views.open", trigger_id=payload["trigger_id"],
                                          view=link_view(self.settings.base_url))
            return
        if user["role"] not in ("approver", "admin"):
            self._tell(payload, f"You are signed up as *{esc(user['username'], 60)}* with the *{user['role']}* role. "
                                "Approving and running fixes needs the approver role: ask an admin.")
            return
        try:
            iid = int(str(action.get("value", "")))
        except ValueError:
            return
        name = action["action_id"]
        try:
            if name in ("opspilot_approve", "opspilot_reject"):
                self.decide(iid, user, "via Slack", name == "opspilot_approve")
                return   # the message update shows it to everyone
            code, out = self.execute(iid, user)
        except Exception as e:  # noqa: BLE001 (HTTPException from main.py carries a readable .detail)
            detail = getattr(e, "detail", None)
            if detail is None:
                raise
            self._tell(payload, f"#{iid}: {esc(detail, 300)}")
            return
        if out.get("ran"):
            msg = f"#{iid}: reverted as `{esc(out.get('revert_commit'), 40)}`" + (" and pushed." if out.get("pushed") else
                                                                                  " (not pushed: OPSPILOT_PUSH is off).")
        elif not out.get("allow"):
            msg = f"#{iid}: the safety policy said no:\n" + "\n".join(f"• {esc(r, 200)}" for r in out.get("reasons", [])[:8])
        else:
            msg = f"#{iid}: the revert failed: " + esc("; ".join(out.get("notes", [])), 400)
        self._tell(payload, msg)

    def _link(self, payload: dict) -> dict | None:
        key = slack_key(payload)
        if not key:
            return {"response_action": "errors", "errors": {"code_block": "Could not tell who you are."}}
        wait = self.throttle.blocked(f"slack:{key}")
        if wait:
            return {"response_action": "errors",
                    "errors": {"code_block": f"Too many wrong codes. Try again in {int(wait) + 1} seconds."}}
        try:
            raw = payload["view"]["state"]["values"]["code_block"]["code"]["value"] or ""
        except (KeyError, TypeError):
            raw = ""
        uid = self.store.use_slack_code(code_hash(raw)) if normalize_code(raw) else None
        if not uid:
            self.throttle.failed(f"slack:{key}")
            return {"response_action": "errors",
                    "errors": {"code_block": "That code is wrong, used or older than 10 minutes. Get a new one."}}
        try:
            user = self.store.link_slack(uid, key)
        except ValueError:
            return {"response_action": "errors", "errors": {"code_block": (
                "This Slack account is already linked to another OpsPilot account. "
                "Unlink it there (Account page) or ask an admin.")}}
        self.throttle.succeeded(f"slack:{key}")
        log.info("Slack: %s linked to OpsPilot user %s", key, user["username"])
        return {"response_action": "update", "view": done_view(
            f"Linked to *{esc(user['display_name'], 60)}* (`{esc(user['username'], 40)}`, role {user['role']}).\n"
            "Close this and press the button again.")}


# ---------- Socket Mode ----------
def start_socket_mode(settings: SlackSettings, bridge: Bridge):
    """Connect to Slack over an outgoing websocket. Returns the client (close() it on shutdown) or None."""
    try:
        from slack_sdk import WebClient
        from slack_sdk.socket_mode import SocketModeClient
        from slack_sdk.socket_mode.response import SocketModeResponse
    except ImportError:
        log.error("Slack: SLACK_APP_TOKEN is set but slack_sdk is not installed (pip install -r dashboard/requirements.txt)")
        return None

    def on_request(client, req) -> None:
        body = None
        if req.type == "interactive":
            try:
                body = bridge.handle(req.payload)
            except Exception:  # noqa: BLE001
                log.exception("Slack: could not handle a button press")
        client.send_socket_mode_response(SocketModeResponse(envelope_id=req.envelope_id, payload=body))

    client = SocketModeClient(app_token=settings.app_token, logger=log,
                              web_client=WebClient(token=settings.bot_token, base_url=settings.api_url + "/"))
    client.socket_mode_request_listeners.append(on_request)
    client.connect()
    return client

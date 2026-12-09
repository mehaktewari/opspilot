"""Sign in with Google: the whole round trip, and every check that keeps it safe."""
from __future__ import annotations

import base64
import json
import re
import time
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import pytest
from fastapi.testclient import TestClient

import create_admin
from app import auth, google
from app.main import create_app
from app.store import Store

from .web import PASSWORD, make_user, sign_in

ROOT = Path(__file__).resolve().parents[2]
CID = "123-test.apps.googleusercontent.com"


def settings(**kw) -> google.GoogleSettings:
    return google.GoogleSettings(**{"client_id": CID, "client_secret": "shh-secret", "base_url": "https://ops.test", **kw})


class FakeGoogle:
    """Google's token endpoint: remembers what it was sent, answers with an ID token for `person`."""

    def __init__(self):
        self.sent: list[dict] = []
        self.person = {"sub": "1001", "email": "mehak@acme.com", "email_verified": True, "name": "Mehak Tewari"}
        self.override: dict = {}
        self.nonce: str | None = None

    def __call__(self, url: str, data: dict) -> dict:
        self.sent.append({"url": url, **data})
        claims = {"iss": "https://accounts.google.com", "aud": CID, "exp": time.time() + 300,
                  "nonce": self.nonce, **self.person, **self.override}
        body = base64.urlsafe_b64encode(json.dumps(claims).encode()).rstrip(b"=").decode()
        return {"id_token": f"eyJhbGciOiJSUzI1NiJ9.{body}.c2ln", "access_token": "x"}


def make(registration=None, **kw):
    fake = FakeGoogle()
    app = create_app(Store(":memory:"), ROOT / "agent" / "scenarios", seed=False, llm_config=None, api_token=None,
                     slack_settings=None, registration=registration, google_settings=settings(**kw),
                     google_transport=fake)
    c = TestClient(app, base_url="https://ops.test")
    c.fake = fake
    return c


def start(c, path="/auth/google", **kw):
    r = c.get(path, follow_redirects=False, **kw) if path.startswith("/auth") else \
        c.post(path, data={"csrf": c.headers["X-CSRF-Token"]}, follow_redirects=False)
    assert r.status_code == 303, r.text
    q = {k: v[0] for k, v in parse_qs(urlparse(r.headers["location"]).query).items()}
    c.fake.nonce = q.get("nonce")
    return r, q


def finish(c, q, **extra):
    params = {"state": q["state"], "code": "4/one-time-code", **extra}
    return c.get(google.CALLBACK, params=params, follow_redirects=False)


def google_sign_in(c, **person):
    c.fake.person.update(person)
    _, q = start(c)
    return finish(c, q)


# ---------- the round trip ----------
def test_redirect_to_google_carries_state_nonce_and_pkce():
    with make() as c:
        r, q = start(c, "/auth/google?next=/app/audit")
        assert r.headers["location"].startswith(google.AUTH_URL + "?")
        assert q["client_id"] == CID and q["redirect_uri"] == "https://ops.test/auth/google/callback"
        assert q["response_type"] == "code" and q["scope"] == "openid email profile"
        assert q["code_challenge_method"] == "S256" and len(q["code_challenge"]) == 43
        assert len(q["state"]) >= 40 and len(q["nonce"]) >= 40 and q["state"] != q["nonce"]
        assert "shh-secret" not in r.headers["location"]
        cookie = r.headers["set-cookie"]
        assert f"{google.COOKIE}={q['state']}" in cookie and "HttpOnly" in cookie and "Path=/auth/google" in cookie
        # only a hash of the state is stored
        rows = c.app.state.store.db.execute("SELECT state_hash FROM oauth_states").fetchall()
        assert [r[0] for r in rows] == [google.state_hash(q["state"])]


def test_first_google_user_becomes_admin_and_lands_where_they_wanted():
    with make() as c:
        _, q = start(c, "/auth/google?next=/app/audit")
        r = finish(c, q)
        assert r.status_code == 303 and r.headers["location"] == "/app/audit"
        sent = c.fake.sent[0]
        assert sent["code"] == "4/one-time-code" and sent["client_secret"] == "shh-secret"
        assert google.challenge(sent["code_verifier"]) == q["code_challenge"]       # PKCE matches
        assert sent["redirect_uri"] == "https://ops.test/auth/google/callback"
        page = c.get("/app/account").text
        assert "Mehak Tewari" in page and "mehak@acme.com" in page and "none, you sign in with Google" in page
        u = c.app.state.store.user_by_google("1001")
        assert u["username"] == "mehak" and u["role"] == "admin" and not u["has_password"]


def test_same_google_account_signs_into_the_same_user():
    with make() as c:
        assert google_sign_in(c).status_code == 303
        c.cookies.clear()
        assert google_sign_in(c).status_code == 303
        assert len(c.app.state.store.users()) == 1


def test_later_google_users_are_viewers_with_free_usernames():
    with make() as c:
        make_user(c, "mehak", "admin")
        google_sign_in(c, sub="2002", email="Mehak.T+ops@acme.com", name="Another Mehak")
        u = c.app.state.store.user_by_google("2002")
        assert u["role"] == "viewer" and u["username"] == "mehak.t"
        c.cookies.clear()
        google_sign_in(c, sub="3003", email="admin@acme.com", name="Admin Person")
        assert c.app.state.store.user_by_google("3003")["username"] == "admin-2"     # "admin" is reserved


def test_admin_emails_become_admin():
    with make(admin_emails=("boss@acme.com",)) as c:
        make_user(c, "first", "admin")
        google_sign_in(c, sub="9", email="Boss@acme.com")
        assert c.app.state.store.user_by_google("9")["role"] == "admin"


def test_google_only_account_has_no_password_that_works():
    with make() as c:
        google_sign_in(c)
        assert c.app.state.store.password_hash("mehak")[1] == "!"
        assert not auth.check_login("!", "!") and not auth.check_login("", "!")


# ---------- what must be refused ----------
@pytest.mark.parametrize("change, message", [
    ({"iss": "https://evil.example"}, "did not come from Google"),
    ({"aud": "someone-else.apps.googleusercontent.com"}, "meant for another app"),
    ({"aud": [CID, "other"], "azp": "other"}, "meant for another app"),
    ({"exp": time.time() - 3600}, "too old"),
    ({"nonce": "not-the-one"}, "does not belong to this attempt"),
    ({"email_verified": False}, "not verified"),
    ({"sub": None}, "which account"),
])
def test_bad_tokens_are_refused(change, message):
    with make() as c:
        c.fake.override = change
        _, q = start(c)
        r = finish(c, q)
        assert r.status_code == 400 and message in r.text
        assert c.app.state.store.users() == [] and auth.COOKIE not in r.cookies


def test_answer_must_come_back_to_the_browser_that_started():
    with make() as c:
        _, q = start(c)
        c.cookies.clear()                                   # another browser, or a link sent to a victim
        r = finish(c, q)
        assert r.status_code == 400 and "another browser" in r.text and not c.fake.sent


def test_state_works_once_and_expires():
    with make() as c:
        _, q = start(c)
        assert finish(c, q).status_code == 303
        c.cookies.clear()
        c.cookies.set(google.COOKIE, q["state"], domain="ops.test", path="/auth/google")
        assert "already used" in finish(c, q).text          # replay
        c.cookies.clear()
        _, q = start(c)
        store = c.app.state.store
        with store.db:
            store.db.execute("UPDATE oauth_states SET expires_at = ?", (time.time() - 1,))
        assert "expired" in finish(c, q).text


def test_cancel_on_googles_page():
    with make() as c:
        _, q = start(c)
        r = c.get(google.CALLBACK, params={"state": q["state"], "error": "access_denied"}, follow_redirects=False)
        assert r.status_code == 400 and "cancelled" in r.text and not c.fake.sent


def test_company_domain_only():
    with make(allowed_domains=("acme.com",)) as c:
        r, q = start(c)
        assert q["hd"] == "acme.com"
        r = google_sign_in(c, sub="5", email="someone@gmail.com")
        assert r.status_code == 400 and "Only @acme.com" in r.text


def test_closed_signups_block_strangers_but_not_the_company_or_admins():
    with make(registration="closed") as c:
        make_user(c, "first", "admin")
        r = google_sign_in(c, sub="5", email="stranger@gmail.com")
        assert r.status_code == 403 and "sign-ups" in r.text
    with make(registration="closed", allowed_domains=("acme.com",)) as c:
        make_user(c, "first", "admin")
        assert google_sign_in(c, sub="6", email="dev@acme.com").status_code == 303
    with make(registration="closed", admin_emails=("boss@gmail.com",)) as c:
        make_user(c, "first", "admin")
        assert google_sign_in(c, sub="7", email="boss@gmail.com").status_code == 303


def test_google_being_unreachable_is_a_clear_message(monkeypatch):
    with make() as c:
        _, q = start(c)

        def down(*a, **k):
            raise google.GoogleError("Could not reach Google. Check the internet connection and try again.")
        monkeypatch.setattr(google, "exchange", down)
        r = finish(c, q)
        assert r.status_code == 400 and "Could not reach Google" in r.text


def test_real_token_call_reports_refusals(monkeypatch):
    import urllib.error
    import urllib.request

    def refuse(req, timeout):
        raise urllib.error.HTTPError(req.full_url, 400, "bad", {}, __import__("io").BytesIO(b'{"error":"invalid_grant"}'))
    monkeypatch.setattr(urllib.request, "urlopen", refuse)
    with pytest.raises(google.GoogleError, match="invalid_grant"):
        google.exchange(settings(), "code", "verifier")


# ---------- connecting Google to an existing account ----------
def test_connect_and_disconnect_google_on_the_account_page():
    with make() as c:
        sign_in(c, "mehak", "approver")
        _, q = start(c, "/app/account/google/link")
        c.fake.person.update(sub="77", email="mehak@acme.com")
        r = finish(c, q)
        assert r.status_code == 303 and r.headers["location"] == "/app/account"
        u = c.app.state.store.user_by_google("77")
        assert u["username"] == "mehak" and u["has_password"]
        before = len(c.app.state.store.users())
        c.cookies.clear()                                   # now Google signs in to the same account
        assert google_sign_in(c).status_code == 303
        assert len(c.app.state.store.users()) == before
        assert "mehak@acme.com" in c.get("/app/account").text
        c.cookies.clear()
        sign_in(c, "mehak", "approver")
        c.post("/app/account/google/unlink", data={"csrf": c.headers["X-CSRF-Token"]})
        assert c.app.state.store.user_by_google("77") is None


def test_cannot_connect_a_google_account_someone_else_uses():
    with make() as c:
        google_sign_in(c, sub="88", email="riya@acme.com")
        c.cookies.clear()
        sign_in(c, "mehak", "approver")
        _, q = start(c, "/app/account/google/link")
        c.fake.person.update(sub="88")
        r = finish(c, q)
        assert r.status_code == 409 and "already connected" in r.text
        assert c.app.state.store.user_by_google("88")["username"] != "mehak"


def test_link_needs_csrf_and_the_same_signed_in_person():
    with make() as c:
        sign_in(c, "mehak", "approver")
        assert c.post("/app/account/google/link", data={"csrf": "wrong"}).status_code == 403
        _, q = start(c, "/app/account/google/link")
        sign_in(c, "riya", "approver")                       # someone else signed in meanwhile
        c.cookies.set(google.COOKIE, q["state"], domain="ops.test", path="/auth/google")
        r = finish(c, q)
        assert "Sign in again" in r.text and c.app.state.store.user_by_google("1001") is None


def test_google_only_accounts_cannot_disconnect_google():
    with make() as c:
        google_sign_in(c)
        csrf = re.search(r'name="csrf" value="([^"]+)"', c.get("/app/account").text).group(1)
        r = c.post("/app/account/google/unlink", data={"csrf": csrf})
        assert r.status_code == 409 and "only way in" in r.text
        assert c.app.state.store.user_by_google("1001")


# ---------- pages and settings ----------
def test_sign_in_pages_show_the_google_button_only_when_set_up():
    with make() as c:
        assert "Continue with Google" in c.get("/login").text and "Continue with Google" in c.get("/register").text
    app = create_app(Store(":memory:"), seed=False, llm_config=None, api_token=None, slack_settings=None,
                     google_settings=None)
    with TestClient(app) as c:
        assert "Continue with Google" not in c.get("/login").text
        assert c.get("/auth/google", follow_redirects=False).status_code == 404
        assert c.get(google.CALLBACK, follow_redirects=False).status_code == 404


def test_users_page_shows_how_people_sign_in():
    with make() as c:
        google_sign_in(c)
        make_user(c, "riya", "viewer")
        page = c.get("/app/users").text
        assert "Google sign-in: <b>on</b>" in page and "mehak@acme.com" in page and "Password" in page


def test_settings_from_env():
    assert google.GoogleSettings.from_env({}) is None
    s = google.GoogleSettings.from_env({"GOOGLE_CLIENT_ID": CID, "GOOGLE_CLIENT_SECRET": "x",
                                        "OPSPILOT_URL": "https://ops.acme.com/", "GOOGLE_ALLOWED_DOMAINS": "Acme.com, acme.in",
                                        "OPSPILOT_ADMIN_EMAILS": "Boss@Acme.com"})
    assert s.redirect_uri == "https://ops.acme.com/auth/google/callback"
    assert s.allowed_domains == ("acme.com", "acme.in") and s.admin_emails == ("boss@acme.com",)
    for env in ({"GOOGLE_CLIENT_ID": CID}, {"GOOGLE_CLIENT_ID": "abc", "GOOGLE_CLIENT_SECRET": "x"},
                {"GOOGLE_CLIENT_ID": CID, "GOOGLE_CLIENT_SECRET": "x", "GOOGLE_ALLOWED_DOMAINS": "not a domain"},
                {"GOOGLE_CLIENT_ID": CID, "GOOGLE_CLIENT_SECRET": "x", "OPSPILOT_URL": "https://a.com|x"}):
        with pytest.raises(google.GoogleConfigError):
            google.GoogleSettings.from_env(env)


def test_bad_google_settings_keep_the_app_running(monkeypatch):
    monkeypatch.setenv("GOOGLE_CLIENT_ID", "only-the-id")
    monkeypatch.delenv("GOOGLE_CLIENT_SECRET", raising=False)
    app = create_app(Store(":memory:"), seed=False, llm_config=None, api_token=None, slack_settings=None)
    assert app.state.google_status.startswith("off (set both")


def test_usernames_from_emails():
    taken = {"mehak"}.__contains__
    assert google.username_from("Mehak@x.com", taken, auth.RESERVED) == "mehak-2"
    assert google.username_from("ab@x.com", lambda n: False, auth.RESERVED) == "ab-user"
    assert google.username_from("__@x.com", lambda n: False, auth.RESERVED) == "user"
    assert google.username_from("root@x.com", lambda n: False, auth.RESERVED) == "root-2"
    for e in ("a.very.long.name.that.goes.on.and.on@x.com", "x@y.z"):
        assert auth.USERNAME.match(google.username_from(e, lambda n: False, auth.RESERVED))


# ---------- the admin command ----------
def test_create_admin_command(tmp_path, capsys):
    db = str(tmp_path / "d.db")
    answers = iter(["Boss", "The Boss"])
    secrets_ = iter([PASSWORD, PASSWORD])
    assert create_admin.main(["--db", db], ask=lambda _: next(answers), ask_secret=lambda _: next(secrets_)) == 0
    store = Store(db)
    uid, h = store.password_hash("boss")
    assert store.user(uid)["role"] == "admin" and auth.verify_password(PASSWORD, h)
    out = capsys.readouterr().out
    assert PASSWORD not in out and "boss" in out

    store.create_user("riya", "Riya", auth.hash_password(PASSWORD))
    assert create_admin.main(["--db", db, "--promote", "riya"]) == 0
    assert store.user(store.password_hash("riya")[0])["role"] == "admin"
    assert create_admin.main(["--db", db, "--promote", "nobody"]) == 1

    answers = iter(["x", "X"])
    secrets_ = iter(["short", "short"])
    assert create_admin.main(["--db", db], ask=lambda _: next(answers), ask_secret=lambda _: next(secrets_)) == 1
    assert re.search(r"Username|Password", capsys.readouterr().err)

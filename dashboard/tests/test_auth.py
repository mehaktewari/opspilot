"""Accounts: landing page, register, sign in, roles, CSRF, throttling, sessions, API tokens."""
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app import auth
from app.executor import Settings
from app.main import create_app
from app.store import Store

from .web import PASSWORD, form_token, make_user, sign_in

ROOT = Path(__file__).resolve().parents[2]
POLICY = ROOT / "policies" / "execute.rego"


def app(**kw):
    return create_app(Store(":memory:"), ROOT / "agent" / "scenarios", seed=False,
                      settings=Settings(None, False, POLICY), llm_config=None, **kw)


@pytest.fixture
def c():
    with TestClient(app(api_token="tok-123")) as c:
        yield c


def register(c, username, name="Somebody", password=PASSWORD, confirm=None):
    return c.post("/register", data={"username": username, "display_name": name, "password": password,
                                     "confirm": password if confirm is None else confirm,
                                     "form": form_token(c, "/register")}, follow_redirects=False)


# ---------- public pages ----------
def test_landing_page_is_public_and_links_to_accounts(c):
    page = c.get("/").text
    assert "OpsPilot finds the commit" in page
    assert 'href="/login"' in page and 'href="/register"' in page


def test_public_pages_share_the_site_header_and_footer(c):
    page = c.get("/").text
    for section in ('id="product"', 'id="how"', 'id="slack"', 'id="security"', 'id="plans"'):
        assert section in page
    for path in ("/", "/login", "/register", "/no-such-page"):
        html = c.get(path).text
        assert 'class="site-header"' in html and 'class="site-footer"' in html and 'id="main"' in html, path
    img = c.get("/static/img/product-incident.png")
    assert img.status_code == 200 and img.headers["content-type"] == "image/png"


def test_app_needs_sign_in(c):
    for path in ("/app", "/app/incidents/1", "/app/audit", "/app/users"):
        r = c.get(path, follow_redirects=False)
        assert r.status_code == 303 and r.headers["location"] == f"/login?next={path}"


def test_security_headers(c):
    h = c.get("/").headers
    assert "default-src 'self'" in h["content-security-policy"] and "frame-ancestors 'none'" in h["content-security-policy"]
    assert h["x-content-type-options"] == "nosniff" and h["x-frame-options"] == "DENY"
    assert c.get("/login").headers["cache-control"] == "no-store"


# ---------- register ----------
def test_first_account_is_admin_then_viewers(c):
    r = register(c, "mehak", "Mehak Tewari")
    assert r.status_code == 303 and r.headers["location"] == "/app"
    assert "Mehak Tewari" in c.get("/app").text
    c.cookies.clear()
    assert register(c, "priya").status_code == 303
    roles = {u["username"]: u["role"] for u in c.app.state.store.users()}
    assert roles == {"mehak": "admin", "priya": "viewer"}
    assert "ask an admin to make you an approver" in c.get("/app").text


def test_first_visit_says_you_will_be_admin(c):
    assert "becomes the <b>admin</b>" in c.get("/register").text


@pytest.mark.parametrize("username,password,confirm,error", [
    ("ab", PASSWORD, None, "Username: 3 to 32"),
    ("Has Space", PASSWORD, None, "Username: 3 to 32"),
    ("opspilot-agent", PASSWORD, None, "reserved"),
    ("api", PASSWORD, None, "reserved"),
    ("mehak", "short", None, "at least 12"),
    ("mehak", PASSWORD, "something else", "do not match"),
    ("mehak", "1234567890", None, "too easy"),
    ("mehak", "alllowercase1", None, "mix at least 3"),
    ("mehak", "Password123!", None, "very common"),
    ("mehak", "Mehak-Is-Here-9", None, "username or name"),
    ("mehak", "Xqwerty!uiop9", None, "keyboard run"),
])
def test_bad_registrations(c, username, password, confirm, error):
    r = register(c, username, password=password, confirm=confirm)
    assert r.status_code == 400 and error in r.text
    assert c.app.state.store.user_count() == 0


def test_username_taken(c):
    register(c, "mehak")
    c.cookies.clear()
    r = register(c, "mehak")
    assert r.status_code == 400 and "taken" in r.text


def test_registration_can_be_closed():
    with TestClient(app(registration="closed")) as c:
        assert register(c, "first").status_code == 303          # the first account is always possible
        c.cookies.clear()
        page = c.get("/register")
        assert "New accounts are closed" in page.text and 'name="password"' not in page.text
        tok = c.cookies["opspilot_form"]                          # even a hand-made POST is refused
        r = c.post("/register", data={"username": "second", "display_name": "S", "password": PASSWORD,
                                      "confirm": PASSWORD, "form": tok})
        assert r.status_code == 403 and "closed" in r.text and c.app.state.store.user_count() == 1


def test_form_without_its_cookie_is_refused(c):
    tok = form_token(c, "/register")
    c.cookies.clear()                                            # e.g. a forged cross-site post
    r = c.post("/register", data={"username": "x-user", "display_name": "x", "password": PASSWORD,
                                  "confirm": PASSWORD, "form": tok}, follow_redirects=False)
    assert r.status_code == 400 and "expired" in r.text


# ---------- sign in ----------
def test_sign_in_and_out(c):
    csrf = sign_in(c, "mehak", "admin")
    assert c.get("/app").status_code == 200
    r = c.post("/logout", data={"csrf": csrf}, follow_redirects=False)
    assert r.status_code == 303
    assert c.get("/app", follow_redirects=False).status_code == 303
    assert c.app.state.store.db.execute("SELECT COUNT(*) FROM sessions").fetchone()[0] == 0


def test_wrong_password_and_unknown_user_look_the_same(c):
    make_user(c, "mehak", "admin")
    a = c.post("/login", data={"username": "mehak", "password": "wrong password!", "form": form_token(c)})
    b = c.post("/login", data={"username": "nobody", "password": "wrong password!", "form": form_token(c)})
    assert a.status_code == b.status_code == 400
    assert "Wrong username or password." in a.text and "Wrong username or password." in b.text


def test_too_many_failures_are_throttled(c):
    make_user(c, "mehak", "admin")
    for _ in range(5):
        c.post("/login", data={"username": "mehak", "password": "nope nope nope", "form": form_token(c)})
    r = c.post("/login", data={"username": "mehak", "password": PASSWORD, "form": form_token(c)})
    assert r.status_code == 429 and "Too many failed sign-ins" in r.text


def test_next_only_goes_inside_the_app(c):
    make_user(c, "mehak", "admin")
    for nxt, where in (("/app/audit", "/app/audit"), ("https://evil.example", "/app"), ("//evil.example", "/app"),
                       ("/app//evil.example", "/app")):
        c.cookies.clear()
        r = c.post("/login", data={"username": "mehak", "password": PASSWORD, "form": form_token(c), "next": nxt},
                   follow_redirects=False)
        assert r.headers["location"] == where


def test_session_cookie_flags(c):
    make_user(c, "mehak", "admin")
    r = c.post("/login", data={"username": "mehak", "password": PASSWORD, "form": form_token(c)}, follow_redirects=False)
    cookie = r.headers["set-cookie"].lower()
    assert "httponly" in cookie and "samesite=lax" in cookie


def test_expired_session_signs_you_out(c):
    sign_in(c, "mehak", "admin")
    c.app.state.store.db.execute("UPDATE sessions SET expires_at = 0")
    assert c.get("/app", follow_redirects=False).status_code == 303


def test_password_hashes():
    h = auth.hash_password("a long enough password")
    assert h.startswith("scrypt$") and "a long enough password" not in h
    assert auth.verify_password("a long enough password", h)
    assert not auth.verify_password("a long enough passworD", h)
    assert not auth.verify_password("x", "garbage") and auth.hash_password("x") != auth.hash_password("x")


# ---------- roles ----------
def test_viewer_can_look_but_not_act(c):
    sign_in(c, "admin1", "admin")
    iid = c.post("/api/incidents", json={"scenario": "bad-deploy"}).json()["id"]
    csrf = sign_in(c, "viewer1", "viewer")
    page = c.get(f"/app/incidents/{iid}").text
    assert "An approver decides this one." in page and 'formaction="/app/incidents' not in page
    r = c.post(f"/app/incidents/{iid}/approve", data={"csrf": csrf})
    assert r.status_code == 403 and "needs approver" in r.text
    assert c.post(f"/api/incidents/{iid}/decision", json={"approve": True}).status_code == 403
    assert c.get("/app/users").status_code == 403


def test_forms_need_the_csrf_token(c):
    sign_in(c, "mehak", "approver")
    iid = c.post("/api/incidents", json={"scenario": "bad-deploy"}).json()["id"]
    r = c.post(f"/app/incidents/{iid}/approve", data={"csrf": "wrong"})
    assert r.status_code == 403 and "expired" in r.text
    c.headers.pop("X-CSRF-Token")
    assert c.post(f"/api/incidents/{iid}/decision", json={"approve": True}).status_code == 403
    assert c.app.state.store.get(iid)["status"] == "open"


def test_admin_manages_roles_but_never_removes_the_last_admin(c):
    csrf = sign_in(c, "mehak", "admin")
    other = make_user(c, "priya", "viewer")
    page = c.get("/app/users").text
    assert "priya" in page and "(you)" in page
    assert c.post(f"/app/users/{other['id']}/role", data={"role": "approver", "csrf": csrf},
                  follow_redirects=False).status_code == 303
    assert c.app.state.store.user(other["id"])["role"] == "approver"
    me = c.app.state.store.password_hash("mehak")[0]
    r = c.post(f"/app/users/{me}/role", data={"role": "viewer", "csrf": csrf})
    assert r.status_code == 409 and "at least one admin" in r.text
    assert c.post(f"/app/users/{other['id']}/role", data={"role": "god", "csrf": csrf}).status_code == 409


# ---------- API ----------
def test_api_needs_sign_in_or_token(c):
    assert c.get("/api/incidents").status_code == 401
    bad = {"Authorization": "Bearer nope"}
    assert c.get("/api/incidents", headers=bad).status_code == 401
    tok = {"Authorization": "Bearer tok-123"}
    assert c.get("/api/me", headers=tok).json()["username"] == "api-token"
    r = c.post("/api/incidents", json={"scenario": "bad-deploy"}, headers=tok)
    assert r.status_code == 201
    iid = r.json()["id"]
    r = c.post(f"/api/incidents/{iid}/decision", json={"approve": True}, headers=tok)
    assert r.status_code == 403 and "people approve" in r.text       # scripts cannot approve


def test_no_token_configured_means_no_token_access():
    with TestClient(app(api_token=None)) as c:
        assert c.get("/api/incidents", headers={"Authorization": "Bearer "}).status_code == 401


def test_webhook_and_health_stay_open(c):
    assert c.get("/healthz").status_code == 200
    r = c.post("/api/alertmanager", json={"alerts": []})
    assert r.status_code == 200


@pytest.mark.parametrize("password, ok", [
    ("correct horse battery staple", True),     # a sentence: long beats complicated
    ("Tr0ub4dour&3x", True),                    # 13 characters, 4 kinds
    ("Blue-Kettle-42", True),
    ("bluekettle42!", True),                    # 3 kinds
    ("bluekettlefortytwo", False),              # 18 letters only
    ("aaaaaaaaaaaaaaaaaaaaaa", False),           # one character
    ("Welcome1!!!!", False),                    # common word plus filler
    ("Opspilot2026!", False),                   # the product name plus a year
    ("x" * 257, False),
])
def test_password_strength(password, ok):
    assert (auth.password_problems(password, "riya", "Riya Sharma") == []) is ok

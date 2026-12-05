"""Sign people in for tests, through the real /login form."""
from __future__ import annotations

import re

from app import auth

PASSWORD = "correct horse battery staple"


def make_user(c, username: str, role: str) -> dict:
    """Create `username` with `role`. The very first account is always admin, so make one first."""
    store = c.app.state.store
    if store.user_count() == 0 and role != "admin":
        store.create_user("boss", "The Admin", auth.hash_password(PASSWORD))
    found = store.password_hash(username)
    u = store.user(found[0]) if found else store.create_user(username, username.title(), auth.hash_password(PASSWORD))
    if u["role"] != role:
        u = store.set_role(u["id"], role)
    return u


def form_token(c, path: str = "/login") -> str:
    page = c.get(path).text
    return re.search(r'name="form" value="([^"]+)"', page).group(1)


def sign_in(c, username: str = "mehak", role: str = "approver") -> str:
    """Sign in as a user with this role; returns the CSRF token (also set as the X-CSRF-Token header)."""
    make_user(c, username, role)
    c.cookies.clear()
    c.headers.pop("X-CSRF-Token", None)
    r = c.post("/login", data={"username": username, "password": PASSWORD, "form": form_token(c), "next": "/app"},
               follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/app", r.text[:300]
    csrf = c.app.state.store.session(auth.token_hash(c.cookies[auth.COOKIE]))["csrf"]
    c.headers["X-CSRF-Token"] = csrf
    return csrf

"""Account storage and the auth helpers, without the web layer."""
import pytest

from app import auth
from app.store import Store


def test_first_user_is_admin_and_names_are_unique():
    s = Store()
    a = s.create_user("mehak", "Mehak", auth.hash_password("pw-long-enough"))
    b = s.create_user("priya", "Priya", auth.hash_password("pw-long-enough"))
    assert (a["role"], b["role"]) == ("admin", "viewer")
    with pytest.raises(ValueError):
        s.create_user("mehak", "Other", "x")
    assert "password_hash" not in s.user(a["id"])            # never handed out with the user


def test_last_admin_cannot_be_demoted():
    s = Store()
    a = s.create_user("mehak", "Mehak", "h")
    with pytest.raises(ValueError):
        s.set_role(a["id"], "viewer")
    b = s.create_user("priya", "Priya", "h")
    s.set_role(b["id"], "admin")
    assert s.set_role(a["id"], "viewer")["role"] == "viewer"
    with pytest.raises(ValueError):
        s.set_role(b["id"], "owner")
    with pytest.raises(LookupError):
        s.set_role(99, "viewer")


def test_sessions_expire_and_only_the_hash_is_stored():
    s = Store()
    u = s.create_user("mehak", "Mehak", "h")
    token = auth.new_token()
    s.create_session(u["id"], auth.token_hash(token), "csrf-1", ttl=60)
    assert s.session(auth.token_hash(token))["username"] == "mehak"
    assert token not in str(list(s.db.execute("SELECT * FROM sessions")))
    s.db.execute("UPDATE sessions SET expires_at = 0")
    assert s.session(auth.token_hash(token)) is None
    assert s.db.execute("SELECT COUNT(*) FROM sessions").fetchone()[0] == 0


def test_throttle_counts_per_key_and_forgets():
    now = [0.0]
    t = auth.LoginThrottle(limit=3, window=60, clock=lambda: now[0])
    for _ in range(3):
        t.failed("user:a", "ip:1")
    assert t.blocked("user:a") > 0 and t.blocked("user:b", "ip:2") == 0
    now[0] = 61
    assert t.blocked("user:a", "ip:1") == 0
    t.failed("user:a"); t.succeeded("user:a")
    assert t.blocked("user:a") == 0


def test_new_account_rules():
    ok = auth.validate_new_account("mehak.t", "Mehak", "a long enough password", "a long enough password")
    assert ok == []
    assert auth.validate_new_account("mehak", "Mehak", "mehakmehak1", "x")      # mismatch
    assert auth.validate_new_account("alertmanager", "A", "a long enough password", "a long enough password")


def test_same_is_constant_time_and_strict():
    assert auth.same("abc", "abc") and not auth.same("abc", "abd")
    assert not auth.same("", "") and not auth.same(None, "x")

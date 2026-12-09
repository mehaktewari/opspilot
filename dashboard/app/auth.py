"""Accounts for the dashboard: password hashing, sessions, CSRF and login throttling.

- Passwords: scrypt (memory-hard, standard library), random salt per user, constant-time compare.
- Sessions: a random token in an HttpOnly, SameSite=Lax cookie; only its SHA-256 is stored.
- CSRF: every form carries the session's CSRF token; JSON calls with a cookie send X-CSRF-Token.
- Roles: viewer (read), approver (approve, reject, run fixes, ask the AI), admin (+ manage users).
  The first account becomes admin; later sign-ups are viewers until an admin promotes them.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import re
import secrets
import time
from collections import defaultdict, deque

ROLES = ("viewer", "approver", "admin")
COOKIE = "opspilot_session"
SESSION_SECONDS = 12 * 3600
PASSWORD_MIN = 12
PASSPHRASE_MIN = 20          # this long, any characters will do (a sentence is strong and easy to remember)
_COMMON = {
    "password", "passw0rd", "password1", "password123", "p@ssw0rd", "p@ssword", "welcome", "welcome1",
    "qwerty", "qwerty123", "qwertyuiop", "letmein", "iloveyou", "admin", "admin123", "administrator",
    "changeme", "secret", "monkey", "dragon", "sunshine", "princess", "football", "baseball", "master",
    "trustno1", "superman", "starwars", "whatever", "opspilot", "opspilot123", "devops", "kubernetes",
    "india123", "india@123", "abc123", "abcd1234", "test1234", "default", "root", "toor", "login",
}
_SEQUENCES = ("abcdefghijklmnopqrstuvwxyz", "qwertyuiopasdfghjklzxcvbnm", "01234567890")
USERNAME = re.compile(r"^[a-z0-9][a-z0-9._-]{2,31}$")
# Names the system itself uses in the audit log; people cannot register them.
RESERVED = re.compile(r"^(opspilot.*|api|alertmanager|admin|root|system)$")
_N, _R, _P = 2 ** 14, 8, 1


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    dk = hashlib.scrypt(password.encode(), salt=salt, n=_N, r=_R, p=_P, dklen=32)
    return "scrypt${}${}${}${}${}".format(_N, _R, _P, base64.b64encode(salt).decode(), base64.b64encode(dk).decode())


def verify_password(password: str, stored: str) -> bool:
    try:
        algo, n, r, p, salt, dk = stored.split("$")
        if algo != "scrypt":
            return False
        got = hashlib.scrypt(password.encode(), salt=base64.b64decode(salt), n=int(n), r=int(r), p=int(p),
                             dklen=len(base64.b64decode(dk)))
        return hmac.compare_digest(got, base64.b64decode(dk))
    except (ValueError, TypeError):
        return False


# A real hash to compare against when the user does not exist, so timing does not reveal it.
_DUMMY = hash_password(secrets.token_urlsafe(16))


def check_login(password: str, stored: str | None) -> bool:
    return verify_password(password, stored or _DUMMY) and stored is not None


def new_token() -> str:
    return secrets.token_urlsafe(32)


def token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def same(a: str | None, b: str | None) -> bool:
    return bool(a) and bool(b) and hmac.compare_digest(a.encode(), b.encode())


def validate_new_account(username: str, display_name: str, password: str, confirm: str) -> list[str]:
    errors = []
    if not USERNAME.match(username):
        errors.append("Username: 3 to 32 characters, lowercase letters, digits, dot, dash or underscore.")
    elif RESERVED.match(username):
        errors.append("That username is reserved. Pick another one.")
    if not 1 <= len(display_name.strip()) <= 64:
        errors.append("Name: between 1 and 64 characters.")
    errors += password_problems(password, username, display_name)
    if password != confirm:
        errors.append("The two passwords do not match.")
    return errors


def password_kinds(password: str) -> int:
    """How many of: lowercase, uppercase, digits, symbols (a space counts as a symbol)."""
    return sum(bool(re.search(p, password)) for p in (r"[a-z]", r"[A-Z]", r"[0-9]", r"[^A-Za-z0-9]"))


def password_problems(password: str, username: str = "", name: str = "") -> list[str]:
    """Why a new password is too weak, in plain words. Empty list means it is strong enough.

    Rules: at least 12 characters; under 20 characters it must mix 3 of lowercase, uppercase,
    digits and symbols (20+ characters, such as a short sentence, can be anything); and it must not be
    a common password, contain your username or name, be mostly one character, or a keyboard run."""
    if len(password) > 256:
        return ["Password: at most 256 characters."]
    problems = []
    if len(password) < PASSWORD_MIN:
        problems.append(f"Password: at least {PASSWORD_MIN} characters.")
    elif len(password) < PASSPHRASE_MIN and password_kinds(password) < 3:
        problems.append(f"Password: mix at least 3 of lowercase, UPPERCASE, digits and symbols, "
                        f"or use {PASSPHRASE_MIN}+ characters (a short sentence works).")
    low = password.lower()
    core = re.sub(r"[^a-z]", "", low)
    if low in _COMMON or core in _COMMON or re.sub(r"[\d\W_]+$", "", low) in _COMMON:
        problems.append("Password: too easy to guess (it is a very common password).")
    elif len(set(password)) < 5 or any(seq[i:i + 6] in low or seq[::-1][i:i + 6] in low
                                       for seq in _SEQUENCES for i in range(len(seq) - 5)):
        problems.append("Password: too easy to guess (repeated characters or a keyboard run like 123456 or qwerty).")
    parts = {username.lower()} | {w.lower() for w in re.split(r"\W+", name or "") if len(w) >= 4}
    if any(len(p) >= 3 and p in low for p in parts):
        problems.append("Password: must not contain your username or name.")
    return problems


class LoginThrottle:
    """At most `limit` failed logins per username and per client address in `window` seconds."""

    def __init__(self, limit: int = 5, window: float = 300, clock=time.monotonic):
        self.limit, self.window, self.clock = limit, window, clock
        self.fails: dict[str, deque] = defaultdict(deque)

    def _trim(self, key: str) -> deque:
        q, now = self.fails[key], self.clock()
        while q and now - q[0] > self.window:
            q.popleft()
        return q

    def blocked(self, *keys: str) -> float:
        """Seconds to wait, 0 if allowed."""
        wait = 0.0
        for k in keys:
            q = self._trim(k)
            if len(q) >= self.limit:
                wait = max(wait, self.window - (self.clock() - q[0]))
        return wait

    def failed(self, *keys: str) -> None:
        for k in keys:
            self._trim(k).append(self.clock())

    def succeeded(self, *keys: str) -> None:
        for k in keys:
            self.fails.pop(k, None)

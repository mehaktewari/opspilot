"""SQLite storage for incidents, diagnoses and the audit log. Standard library only."""
from __future__ import annotations

import json
import sqlite3
import threading
import time
from dataclasses import asdict

from opspilot_agent.models import Diagnosis, Incident

SCHEMA = """
CREATE TABLE IF NOT EXISTS incidents (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at  REAL    NOT NULL,
    alert_name  TEXT    NOT NULL,
    service     TEXT    NOT NULL,
    source      TEXT    NOT NULL,          -- e.g. "scenario:bad-deploy" or "live"
    status      TEXT    NOT NULL,          -- open | approved | rejected | closed | fixed
    diagnosis   TEXT    NOT NULL           -- JSON of the agent's Diagnosis
);
CREATE TABLE IF NOT EXISTS audit (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    incident_id INTEGER NOT NULL REFERENCES incidents(id),
    at          REAL    NOT NULL,
    actor       TEXT    NOT NULL,
    action      TEXT    NOT NULL,          -- created | approved | rejected | blocked | failed | executed | resolved | explained | explanation_refused
    note        TEXT    NOT NULL DEFAULT ''
);
"""


class Store:
    def __init__(self, path: str = ":memory:"):
        self.path = path
        self._lock = threading.Lock()
        self.db = sqlite3.connect(path, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.db.executescript(SCHEMA)
        # Added in Step 14: the Alertmanager alert an incident came from (NULL for others).
        cols = {r["name"] for r in self.db.execute("PRAGMA table_info(incidents)")}
        if "alert_key" not in cols:
            self.db.execute("ALTER TABLE incidents ADD COLUMN alert_key TEXT")
        self.db.execute("CREATE UNIQUE INDEX IF NOT EXISTS incidents_alert_key ON incidents(alert_key)")
        # Added in Step 15: AI-written explanations (only shown when they passed the checks).
        self.db.execute("""CREATE TABLE IF NOT EXISTS explanations (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            incident_id INTEGER NOT NULL REFERENCES incidents(id),
            at REAL NOT NULL, provider TEXT NOT NULL, ok INTEGER NOT NULL,
            text TEXT NOT NULL, issues TEXT NOT NULL)""")
        # Added in Step 17: accounts and sessions (auth.py).
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS users (
                id INTEGER PRIMARY KEY AUTOINCREMENT, username TEXT NOT NULL UNIQUE,
                display_name TEXT NOT NULL, password_hash TEXT NOT NULL,
                role TEXT NOT NULL CHECK (role IN ('viewer', 'approver', 'admin')),
                created_at REAL NOT NULL, last_login_at REAL);
            CREATE TABLE IF NOT EXISTS sessions (
                token_hash TEXT PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id),
                csrf TEXT NOT NULL, created_at REAL NOT NULL, expires_at REAL NOT NULL);
        """)
        # Added in Step 16: the runbook sections the AI was given.
        if "sources" not in {r["name"] for r in self.db.execute("PRAGMA table_info(explanations)")}:
            self.db.execute("ALTER TABLE explanations ADD COLUMN sources TEXT NOT NULL DEFAULT '[]'")
        # Added in Step 18: Slack. Which Slack account ("<team>:<user>") belongs to which person,
        # single-use link codes (stored hashed), and where each incident's Slack message is.
        if "slack_id" not in {r["name"] for r in self.db.execute("PRAGMA table_info(users)")}:
            self.db.execute("ALTER TABLE users ADD COLUMN slack_id TEXT")
        # Added in Step 20: Google sign-in. A Google-only account has password_hash "!" (no password works).
        cols = {r["name"] for r in self.db.execute("PRAGMA table_info(users)")}
        if "email" not in cols:
            self.db.execute("ALTER TABLE users ADD COLUMN email TEXT")
        if "google_sub" not in cols:
            self.db.execute("ALTER TABLE users ADD COLUMN google_sub TEXT")
        # Added in Step 21: the GitHub connection (token stored encrypted) and the chosen repositories.
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS github_connection (
                id INTEGER PRIMARY KEY CHECK (id = 1), login TEXT NOT NULL, token_sealed TEXT NOT NULL,
                scopes TEXT NOT NULL, connected_by TEXT NOT NULL, connected_at REAL NOT NULL);
            CREATE TABLE IF NOT EXISTS github_repos (
                full_name TEXT PRIMARY KEY, default_branch TEXT NOT NULL, private INTEGER NOT NULL,
                fix_mode TEXT NOT NULL CHECK (fix_mode IN ('pr', 'push')), services TEXT NOT NULL DEFAULT '[]',
                added_by TEXT NOT NULL, added_at REAL NOT NULL, synced_at REAL, sync_error TEXT);
        """)
        self.db.executescript("""
            CREATE UNIQUE INDEX IF NOT EXISTS users_google_sub ON users(google_sub);
            CREATE TABLE IF NOT EXISTS oauth_states (
                state_hash TEXT PRIMARY KEY, nonce TEXT NOT NULL, verifier TEXT NOT NULL, next_path TEXT NOT NULL,
                link_user_id INTEGER, expires_at REAL NOT NULL);
        """)
        self.db.executescript("""
            CREATE UNIQUE INDEX IF NOT EXISTS users_slack_id ON users(slack_id);
            CREATE TABLE IF NOT EXISTS slack_codes (
                code_hash TEXT PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id), expires_at REAL NOT NULL);
            CREATE TABLE IF NOT EXISTS slack_messages (
                incident_id INTEGER PRIMARY KEY REFERENCES incidents(id), channel TEXT NOT NULL, ts TEXT NOT NULL);
        """)

    def add_incident(self, incident: Incident, diagnosis: Diagnosis, source: str,
                     alert_key: str | None = None) -> int:
        # Nothing to approve for a false alarm: it is closed straight away.
        status = "closed" if diagnosis.action.kind == "none" else "open"
        with self._lock, self.db:
            cur = self.db.execute(
                "INSERT INTO incidents (created_at, alert_name, service, source, status, diagnosis, alert_key) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (time.time(), incident.alert.name, incident.alert.service, source, status,
                 json.dumps(asdict(diagnosis)), alert_key))
            iid = cur.lastrowid
            self.db.execute("INSERT INTO audit (incident_id, at, actor, action, note) VALUES (?, ?, ?, ?, ?)",
                            (iid, time.time(), "opspilot-agent", "created",
                             f"verdict {diagnosis.verdict}, confidence {diagnosis.confidence:.0%}"))
        return iid

    def _row(self, r: sqlite3.Row) -> dict:
        d = dict(r)
        d["diagnosis"] = json.loads(d["diagnosis"])
        return d

    def list(self) -> list[dict]:
        rows = self.db.execute("SELECT * FROM incidents ORDER BY id DESC").fetchall()
        return [self._row(r) for r in rows]

    def get(self, iid: int) -> dict | None:
        r = self.db.execute("SELECT * FROM incidents WHERE id = ?", (iid,)).fetchone()
        return self._row(r) if r else None

    def audit(self, iid: int) -> list[dict]:
        rows = self.db.execute("SELECT * FROM audit WHERE incident_id = ? ORDER BY id", (iid,)).fetchall()
        return [dict(r) for r in rows]

    def decide(self, iid: int, actor: str, approve: bool, note: str = "") -> dict:
        """Record a human decision. Only open incidents can be decided, and only once."""
        new = "approved" if approve else "rejected"
        with self._lock, self.db:
            cur = self.db.execute("UPDATE incidents SET status = ? WHERE id = ? AND status = 'open'", (new, iid))
            if cur.rowcount != 1:
                raise ValueError("incident is not open")
            self.db.execute("INSERT INTO audit (incident_id, at, actor, action, note) VALUES (?, ?, ?, ?, ?)",
                            (iid, time.time(), actor, new, note))
        return self.get(iid)

    def approver(self, iid: int) -> str | None:
        """The person who approved this incident, from the audit log."""
        r = self.db.execute("SELECT actor FROM audit WHERE incident_id = ? AND action = 'approved' "
                            "ORDER BY id DESC LIMIT 1", (iid,)).fetchone()
        return r["actor"] if r else None

    def record(self, iid: int, actor: str, action: str, note: str = "") -> None:
        with self._lock, self.db:
            self.db.execute("INSERT INTO audit (incident_id, at, actor, action, note) VALUES (?, ?, ?, ?, ?)",
                            (iid, time.time(), actor, action, note))

    def mark_fixed(self, iid: int, actor: str, note: str) -> dict:
        """approved -> fixed, once. The audit entry is written in the same transaction."""
        with self._lock, self.db:
            cur = self.db.execute("UPDATE incidents SET status = 'fixed' WHERE id = ? AND status = 'approved'", (iid,))
            if cur.rowcount != 1:
                raise ValueError("incident is not approved")
            self.db.execute("INSERT INTO audit (incident_id, at, actor, action, note) VALUES (?, ?, ?, ?, ?)",
                            (iid, time.time(), actor, "executed", note))
        return self.get(iid)

    def by_alert_key(self, alert_key: str) -> dict | None:
        r = self.db.execute("SELECT * FROM incidents WHERE alert_key = ?", (alert_key,)).fetchone()
        return self._row(r) if r else None

    def add_explanation(self, iid: int, provider: str, ok: bool, text: str, issues: list[str],
                        sources: list[str] | None = None) -> None:
        with self._lock, self.db:
            self.db.execute("INSERT INTO explanations (incident_id, at, provider, ok, text, issues, sources) "
                            "VALUES (?, ?, ?, ?, ?, ?, ?)",
                            (iid, time.time(), provider, int(ok), text, json.dumps(issues), json.dumps(sources or [])))
            self.db.execute("INSERT INTO audit (incident_id, at, actor, action, note) VALUES (?, ?, ?, ?, ?)",
                            (iid, time.time(), "opspilot-llm", "explained" if ok else "explanation_refused",
                             provider + ("" if ok else ": " + "; ".join(issues))[:400]))

    def explanation(self, iid: int) -> dict | None:
        """The latest attempt for this incident."""
        r = self.db.execute("SELECT * FROM explanations WHERE incident_id = ? ORDER BY id DESC LIMIT 1", (iid,)).fetchone()
        if not r:
            return None
        d = dict(r)
        d["ok"], d["issues"], d["sources"] = bool(d["ok"]), json.loads(d["issues"]), json.loads(d["sources"])
        return d

    # ---------- accounts ----------
    def user_count(self) -> int:
        return self.db.execute("SELECT COUNT(*) FROM users").fetchone()[0]

    def create_user(self, username: str, display_name: str, password_hash: str, role: str | None = None,
                    email: str | None = None, google_sub: str | None = None) -> dict:
        """The first account is admin, everyone after starts as viewer unless `role` says otherwise.
        Raises ValueError if the username (or Google account) is taken."""
        if role not in (None, "viewer", "approver", "admin"):
            raise ValueError("bad role")
        with self._lock, self.db:
            role = "admin" if self.user_count() == 0 else (role or "viewer")
            try:
                cur = self.db.execute(
                    "INSERT INTO users (username, display_name, password_hash, role, created_at, email, google_sub) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (username, display_name.strip(), password_hash, role, time.time(), email, google_sub))
            except sqlite3.IntegrityError:
                raise ValueError("username taken") from None
        return self.user(cur.lastrowid)

    # ---------- GitHub (Step 21) ----------
    def github(self) -> dict | None:
        r = self.db.execute("SELECT * FROM github_connection WHERE id = 1").fetchone()
        return dict(r) if r else None

    def set_github(self, login: str, token_sealed: str, scopes: list[str], by: str) -> None:
        with self._lock, self.db:
            self.db.execute("INSERT OR REPLACE INTO github_connection VALUES (1, ?, ?, ?, ?, ?)",
                            (login, token_sealed, ",".join(scopes), by, time.time()))

    def clear_github(self) -> None:
        with self._lock, self.db:
            self.db.execute("DELETE FROM github_connection")

    def repos(self) -> list[dict]:
        rows = self.db.execute("SELECT * FROM github_repos ORDER BY full_name").fetchall()
        return [{**dict(r), "services": json.loads(r["services"]), "private": bool(r["private"])} for r in rows]

    def repo(self, full_name: str) -> dict | None:
        return next((r for r in self.repos() if r["full_name"] == full_name), None)

    def add_repo(self, full_name: str, default_branch: str, private: bool, by: str) -> None:
        with self._lock, self.db:
            self.db.execute("INSERT OR IGNORE INTO github_repos (full_name, default_branch, private, fix_mode, "
                            "added_by, added_at) VALUES (?, ?, ?, 'pr', ?, ?)",
                            (full_name, default_branch, int(private), by, time.time()))

    def update_repo(self, full_name: str, fix_mode: str, services: list[str]) -> None:
        """ValueError if a service already belongs to another repository (one service, one repo)."""
        with self._lock, self.db:
            for r in self.db.execute("SELECT full_name, services FROM github_repos WHERE full_name != ?", (full_name,)):
                clash = set(services) & set(json.loads(r["services"]))
                if clash:
                    raise ValueError(f"{', '.join(sorted(clash))} already belongs to {r['full_name']}")
            self.db.execute("UPDATE github_repos SET fix_mode = ?, services = ? WHERE full_name = ?",
                            (fix_mode, json.dumps(services), full_name))

    def repo_synced(self, full_name: str, error: str | None) -> None:
        with self._lock, self.db:
            self.db.execute("UPDATE github_repos SET synced_at = ?, sync_error = ? WHERE full_name = ?",
                            (time.time() if error is None else None, error, full_name))

    def remove_repo(self, full_name: str) -> None:
        with self._lock, self.db:
            self.db.execute("DELETE FROM github_repos WHERE full_name = ?", (full_name,))

    # ---------- Google sign-in (Step 20) ----------
    def user_by_google(self, sub: str) -> dict | None:
        r = self.db.execute("SELECT id FROM users WHERE google_sub = ?", (sub,)).fetchone()
        return self.user(r["id"]) if r else None

    def username_taken(self, username: str) -> bool:
        return self.db.execute("SELECT 1 FROM users WHERE username = ?", (username,)).fetchone() is not None

    def link_google(self, uid: int, sub: str, email: str) -> dict:
        with self._lock, self.db:
            if self.db.execute("SELECT 1 FROM users WHERE google_sub = ? AND id != ?", (sub, uid)).fetchone():
                raise ValueError("this Google account is linked to another user")
            self.db.execute("UPDATE users SET google_sub = ?, email = ? WHERE id = ?", (sub, email, uid))
        return self.user(uid)

    def unlink_google(self, uid: int) -> None:
        """Only for accounts that also have a password, so nobody locks themselves out."""
        with self._lock, self.db:
            r = self.db.execute("SELECT password_hash FROM users WHERE id = ?", (uid,)).fetchone()
            if not r or r["password_hash"] == "!":
                raise ValueError("set a password first")
            self.db.execute("UPDATE users SET google_sub = NULL WHERE id = ?", (uid,))

    def save_oauth_state(self, state_hash: str, nonce: str, verifier: str, next_path: str,
                         link_user_id: int | None, ttl: float) -> None:
        now = time.time()
        with self._lock, self.db:
            self.db.execute("DELETE FROM oauth_states WHERE expires_at < ?", (now,))
            self.db.execute("INSERT INTO oauth_states VALUES (?, ?, ?, ?, ?, ?)",
                            (state_hash, nonce, verifier, next_path, link_user_id, now + ttl))

    def take_oauth_state(self, state_hash: str) -> dict | None:
        """The saved attempt, once: it is deleted on first use, and ignored when expired."""
        with self._lock, self.db:
            r = self.db.execute("SELECT * FROM oauth_states WHERE state_hash = ?", (state_hash,)).fetchone()
            if not r:
                return None
            self.db.execute("DELETE FROM oauth_states WHERE state_hash = ?", (state_hash,))
        return dict(r) if r["expires_at"] >= time.time() else None

    def user(self, uid: int) -> dict | None:
        r = self.db.execute("SELECT id, username, display_name, role, created_at, last_login_at, slack_id, email, google_sub, password_hash != '!' AS has_password FROM users WHERE id = ?",
                            (uid,)).fetchone()
        return dict(r) if r else None

    def password_hash(self, username: str) -> tuple[int, str] | None:
        r = self.db.execute("SELECT id, password_hash FROM users WHERE username = ?", (username,)).fetchone()
        return (r["id"], r["password_hash"]) if r else None

    def users(self) -> list[dict]:
        return [dict(r) for r in self.db.execute(
            "SELECT id, username, display_name, role, created_at, last_login_at, slack_id, email, google_sub, password_hash != '!' AS has_password FROM users ORDER BY id")]

    def set_role(self, uid: int, role: str) -> dict:
        """Change a role. Refuses to remove the last admin."""
        if role not in ("viewer", "approver", "admin"):
            raise ValueError("unknown role")
        with self._lock, self.db:
            u = self.user(uid)
            if not u:
                raise LookupError("no such user")
            admins = self.db.execute("SELECT COUNT(*) FROM users WHERE role = 'admin'").fetchone()[0]
            if u["role"] == "admin" and role != "admin" and admins <= 1:
                raise ValueError("there must always be at least one admin")
            self.db.execute("UPDATE users SET role = ? WHERE id = ?", (role, uid))
        return self.user(uid)

    def create_session(self, uid: int, token_hash: str, csrf: str, ttl: float) -> None:
        now = time.time()
        with self._lock, self.db:
            self.db.execute("DELETE FROM sessions WHERE expires_at < ?", (now,))
            self.db.execute("INSERT INTO sessions VALUES (?, ?, ?, ?, ?)", (token_hash, uid, csrf, now, now + ttl))
            self.db.execute("UPDATE users SET last_login_at = ? WHERE id = ?", (now, uid))

    def session(self, token_hash: str) -> dict | None:
        """The signed-in user (with the session's csrf token), or None if missing or expired."""
        r = self.db.execute(
            "SELECT u.id, u.username, u.display_name, u.role, s.csrf, s.expires_at FROM sessions s "
            "JOIN users u ON u.id = s.user_id WHERE s.token_hash = ?", (token_hash,)).fetchone()
        if not r:
            return None
        if r["expires_at"] < time.time():
            self.delete_session(token_hash)
            return None
        return dict(r)

    def delete_session(self, token_hash: str) -> None:
        with self._lock, self.db:
            self.db.execute("DELETE FROM sessions WHERE token_hash = ?", (token_hash,))

    def delete_user_sessions(self, uid: int) -> None:
        with self._lock, self.db:
            self.db.execute("DELETE FROM sessions WHERE user_id = ?", (uid,))

    # ---------- Slack (Step 18) ----------
    def user_by_name(self, username: str) -> dict | None:
        r = self.db.execute("SELECT id FROM users WHERE username = ?", (username,)).fetchone()
        return self.user(r["id"]) if r else None

    def user_by_slack(self, key: str) -> dict | None:
        r = self.db.execute("SELECT id FROM users WHERE slack_id = ?", (key,)).fetchone()
        return self.user(r["id"]) if r else None

    def new_slack_code(self, uid: int, code_hash: str, ttl: float) -> None:
        """One code per person at a time: a new one replaces the old."""
        now = time.time()
        with self._lock, self.db:
            self.db.execute("DELETE FROM slack_codes WHERE user_id = ? OR expires_at < ?", (uid, now))
            self.db.execute("INSERT INTO slack_codes VALUES (?, ?, ?)", (code_hash, uid, now + ttl))

    def use_slack_code(self, code_hash: str) -> int | None:
        """The user the code belongs to, or None. A code works once, and only until it expires."""
        with self._lock, self.db:
            r = self.db.execute("SELECT user_id, expires_at FROM slack_codes WHERE code_hash = ?", (code_hash,)).fetchone()
            if not r:
                return None
            self.db.execute("DELETE FROM slack_codes WHERE code_hash = ?", (code_hash,))
        return r["user_id"] if r["expires_at"] >= time.time() else None

    def link_slack(self, uid: int, key: str) -> dict:
        """Tie a Slack account to this person. ValueError if that Slack account belongs to someone else."""
        with self._lock, self.db:
            other = self.db.execute("SELECT id FROM users WHERE slack_id = ? AND id != ?", (key, uid)).fetchone()
            if other:
                raise ValueError("this Slack account is linked to another user")
            self.db.execute("UPDATE users SET slack_id = ? WHERE id = ?", (key, uid))
        return self.user(uid)

    def unlink_slack(self, uid: int) -> None:
        with self._lock, self.db:
            self.db.execute("UPDATE users SET slack_id = NULL WHERE id = ?", (uid,))
            self.db.execute("DELETE FROM slack_codes WHERE user_id = ?", (uid,))

    def slack_message(self, iid: int) -> dict | None:
        r = self.db.execute("SELECT channel, ts FROM slack_messages WHERE incident_id = ?", (iid,)).fetchone()
        return dict(r) if r else None

    def set_slack_message(self, iid: int, channel: str, ts: str) -> None:
        with self._lock, self.db:
            self.db.execute("INSERT OR REPLACE INTO slack_messages VALUES (?, ?, ?)", (iid, channel, ts))

    def recent_audit(self, limit: int = 10) -> list[dict]:
        return [dict(r) for r in self.db.execute(
            "SELECT a.*, i.alert_name, i.service FROM audit a JOIN incidents i ON i.id = a.incident_id "
            "ORDER BY a.id DESC LIMIT ?", (limit,))]

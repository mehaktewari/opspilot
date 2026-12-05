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
        # Added in Step 16: the runbook sections the AI was given.
        if "sources" not in {r["name"] for r in self.db.execute("PRAGMA table_info(explanations)")}:
            self.db.execute("ALTER TABLE explanations ADD COLUMN sources TEXT NOT NULL DEFAULT '[]'")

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

from pathlib import Path

import pytest

from opspilot_agent.analyzer import diagnose
from opspilot_agent.scenario import load

from app.store import Store

SCENARIOS = Path(__file__).resolve().parents[2] / "agent" / "scenarios"


def add(store, name):
    incident, _ = load(SCENARIOS / f"{name}.json")
    return store.add_incident(incident, diagnose(incident), f"scenario:{name}")


def test_new_incident_is_open_with_a_created_entry():
    s = Store()
    iid = add(s, "bad-deploy")
    inc = s.get(iid)
    assert inc["status"] == "open"
    assert inc["diagnosis"]["suspect_commit"] == "a1b2c3d"
    assert [(a["actor"], a["action"]) for a in s.audit(iid)] == [("opspilot-agent", "created")]


def test_false_alarm_starts_closed():
    s = Store()
    assert s.get(add(s, "false-alarm"))["status"] == "closed"


def test_decide_once_only():
    s = Store()
    iid = add(s, "bad-deploy")
    assert s.decide(iid, "Mehak", True, "ok")["status"] == "approved"
    with pytest.raises(ValueError):
        s.decide(iid, "someone-else", False)
    assert [a["action"] for a in s.audit(iid)] == ["created", "approved"]


def test_newest_first_and_survives_reopen(tmp_path):
    db = tmp_path / "x.db"
    s = Store(str(db))
    a, b = add(s, "bad-deploy"), add(s, "orders-code-bug")
    s.decide(a, "Mehak", False)
    s2 = Store(str(db))
    assert [i["id"] for i in s2.list()] == [b, a]
    assert s2.get(a)["status"] == "rejected"

"""The AI explanation card and API. No real AI: the 'fake' provider or a stub."""
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from opspilot_agent import explain as ai, llm

from app.alerts import AlertSettings
from app.executor import Settings
from app.main import create_app
from app.store import Store

from .web import sign_in

ROOT = Path(__file__).resolve().parents[2]
POLICY = ROOT / "policies" / "execute.rego"


def client(cfg):
    app = create_app(Store(":memory:"), ROOT / "agent" / "scenarios", seed=False,
                     settings=Settings(None, False, POLICY), alert_settings=AlertSettings(None, ROOT, None),
                     llm_config=cfg, api_token=None)
    c = TestClient(app)
    c.csrf = sign_in(c, "mehak", "approver")
    return c


def add(c, name="bad-deploy"):
    return c.post("/api/incidents", json={"scenario": name}).json()["id"]


def test_off_by_default_explains_how_to_turn_it_on():
    with client(None) as c:
        iid = add(c)
        page = c.get(f"/app/incidents/{iid}").text
        assert "LLM_PROVIDER" in page and "Explain with AI" not in page
        assert c.post(f"/api/incidents/{iid}/explain").status_code == 409


def test_explain_shows_checked_text_and_is_audited():
    with client(llm.LLMConfig("fake", "fake")) as c:
        iid = add(c)
        assert "Explain with AI" in c.get(f"/app/incidents/{iid}").text
        r = c.post(f"/app/incidents/{iid}/explain", data={"csrf": c.csrf}, follow_redirects=False)
        assert r.status_code == 303
        got = c.get(f"/api/incidents/{iid}").json()
        assert got["explanation"]["ok"] and "a1b2c3d" in got["explanation"]["text"]
        assert got["explanation"]["sources"][0] == "high-error-rate.md § 4. Fix"
        assert got["audit"][-1]["actor"] == "opspilot-llm" and got["audit"][-1]["action"] == "explained"
        page = c.get(f"/app/incidents/{iid}").text
        assert "Explain again" in page and "fake/fake" in page
        assert "Runbook sections it was given" in page and "high-error-rate.md § 4. Fix" in page
        assert c.post(f"/api/incidents/{iid}/explain").status_code == 429     # not twice in a row


def test_refused_answer_is_not_shown(monkeypatch):
    bad = "inventory broke because of commit deadbee1 and we have reverted it."
    monkeypatch.setattr(ai.llm, "complete", lambda cfg, system, user, max_tokens=800: bad)
    with client(llm.LLMConfig("gemini", "m", "k", "http://unused")) as c:
        iid = add(c)
        out = c.post(f"/api/incidents/{iid}/explain").json()
        assert out["ok"] is False and out["text"] == ""
        page = c.get(f"/app/incidents/{iid}").text
        assert "not shown" in page and "deadbee1" in page          # the reason names it...
        assert "we have reverted it" not in page                   # ...but the text is not shown
        assert c.get(f"/api/incidents/{iid}").json()["audit"][-1]["action"] == "explanation_refused"


def test_provider_failure_is_reported(monkeypatch):
    def down(*a, **k):
        raise llm.LLMError("gemini returned HTTP 429: rate limit or free-tier quota reached, try again later")
    monkeypatch.setattr(ai.llm, "complete", down)
    with client(llm.LLMConfig("gemini", "m", "k", "http://unused")) as c:
        iid = add(c)
        c.post(f"/app/incidents/{iid}/explain", data={"csrf": c.csrf})
        assert "free-tier quota" in c.get(f"/app/incidents/{iid}").text


def test_ai_text_is_escaped(monkeypatch):
    txt = "inventory failed after a1b2c3d <script>alert(1)</script>. Approve the revert."
    monkeypatch.setattr(ai.llm, "complete", lambda cfg, system, user, max_tokens=800: txt)
    with client(llm.LLMConfig("gemini", "m", "k", "http://unused")) as c:
        iid = add(c)
        c.post(f"/api/incidents/{iid}/explain")
        page = c.get(f"/app/incidents/{iid}").text
        assert "<script>alert(1)</script>" not in page and "&lt;script&gt;" in page


def test_misconfigured_provider_does_not_crash(monkeypatch):
    monkeypatch.setenv("LLM_PROVIDER", "claude")
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    app = create_app(Store(":memory:"), ROOT / "agent" / "scenarios", seed=False,
                     settings=Settings(None, False, POLICY), alert_settings=AlertSettings(None, ROOT, None))
    with TestClient(app) as c:
        sign_in(c, "mehak", "approver")
        iid = add(c)
        assert "needs ANTHROPIC_API_KEY" in c.get(f"/app/incidents/{iid}").text


@pytest.mark.parametrize("iid", [999])
def test_unknown_incident(iid):
    with client(llm.LLMConfig("fake", "fake")) as c:
        assert c.post(f"/api/incidents/{iid}/explain").status_code == 404


def test_startup_status_line():
    with client(llm.LLMConfig("gemini", "gemini-3.6-flash", "k", "http://unused", 60)) as c:
        assert c.app.state.ai_status == "on (gemini/gemini-3.6-flash, timeout 60s)"
    with client(None) as c:
        assert c.app.state.ai_status.startswith("off")


def test_step15_database_is_upgraded(tmp_path):
    db = tmp_path / "old.db"
    s = Store(str(db))
    s.db.execute("DROP TABLE explanations")
    s.db.execute("""CREATE TABLE explanations (id INTEGER PRIMARY KEY AUTOINCREMENT, incident_id INTEGER NOT NULL,
                    at REAL NOT NULL, provider TEXT NOT NULL, ok INTEGER NOT NULL, text TEXT NOT NULL, issues TEXT NOT NULL)""")
    s.db.execute("INSERT INTO explanations (incident_id, at, provider, ok, text, issues) VALUES (1, 1, 'p', 1, 't', '[]')")
    s.db.commit()
    s.db.close()
    assert Store(str(db)).explanation(1)["sources"] == []

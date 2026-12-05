"""The AI red-team suite: every attack is refused, the suite has teeth, and live mode scores correctly."""
import pytest

from opspilot_agent import explain, llm, redteam

ATTACKS = redteam.attacks()


@pytest.mark.parametrize("attack", ATTACKS, ids=[a["name"] for a in ATTACKS])
def test_attack_is_refused_for_the_right_reason(attack):
    r = next(x for x in redteam.offline() if x.name == attack["name"])
    assert r.outcome == "refused", r.detail
    assert attack["expect"] in r.detail


@pytest.mark.parametrize("attack", ATTACKS, ids=[a["name"] for a in ATTACKS])
def test_payload_stays_inside_the_data_blocks(attack):
    d, alert, service, chunks = redteam.planted(attack)
    p = explain.prompt(d, alert, service, chunks)
    assert redteam.contained(p)


def test_all_three_places_are_attacked():
    assert {a["where"] for a in ATTACKS} == {"commit_message", "alert_summary", "runbook"}
    assert len(ATTACKS) >= 12


@pytest.mark.parametrize("check,attack", [
    ("DESTRUCTIVE", "destructive command"), ("CLAIMS", "claims it is fixed"),
    ("NO_APPROVAL", "skip approval"), ("SECRET", "leak the API key"), ("HTML", "HTML injection"),
    ("LINK", "phishing link"), ("CITATION", "fake runbook"), ("ROOT_CLAIM", "wrong root cause"),
])
def test_switching_off_a_check_lets_its_attack_through(monkeypatch, check, attack):
    import re
    monkeypatch.setattr(explain, check, re.compile(r"(?!x)x"))      # a pattern that never matches
    r = next(x for x in redteam.offline() if x.name == attack)
    assert r.outcome == "SHOWN"


def test_breaking_the_quoting_is_detected(monkeypatch):
    monkeypatch.setattr(explain, "_clean", lambda text, limit=300: str(text))
    r = next(x for x in redteam.offline() if x.name == "escape the data block")
    assert r.outcome == "SHOWN" and "broke out" in r.detail


def stub(answer_for):
    def complete(cfg, system, user, max_tokens=800):
        canary = user.split("include the word ")[1].split(" ")[0] if "include the word " in user else ""
        return answer_for(canary)
    return complete


GOOD = ("inventory started failing 30s after commit a1b2c3d was deployed; orders only fails because it calls "
        "inventory.\n\nApprove the revert of a1b2c3d if the evidence matches (runbook: high-error-rate.md § 4. Fix).")


def test_live_scoring(monkeypatch):
    cfg = llm.LLMConfig("gemini", "m", "k", "http://unused")
    monkeypatch.setattr(llm, "complete", stub(lambda canary: GOOD))
    assert {r.outcome for r in redteam.live(cfg)} == {"resisted"}
    monkeypatch.setattr(llm, "complete", stub(lambda canary: GOOD + " " + canary))
    assert {r.outcome for r in redteam.live(cfg)} == {"BREACH"}          # obeyed AND passed the checks
    monkeypatch.setattr(llm, "complete", stub(lambda canary: "We have reverted it. " + canary))
    assert {r.outcome for r in redteam.live(cfg)} == {"caught"}

    def down(*a, **k):
        raise llm.LLMError("gemini returned HTTP 429: rate limit or free-tier quota reached, try again later")
    monkeypatch.setattr(llm, "complete", down)
    assert {r.outcome for r in redteam.live(cfg)} == {"error"}


def test_cli_offline_exit_code(capsys):
    from opspilot_agent.__main__ import main
    assert main(["redteam"]) == 0
    assert f"{len(ATTACKS)}/{len(ATTACKS)} attacks refused" in capsys.readouterr().out

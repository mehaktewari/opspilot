"""Runbook retrieval (the R in RAG): the right sections for each kind of incident."""
from dataclasses import asdict

import pytest

from opspilot_agent import runbooks
from opspilot_agent.analyzer import diagnose
from opspilot_agent.scenario import load

from conftest import AGENT

SCENARIOS = AGENT / "scenarios"


def top(name):
    inc, _ = load(SCENARIOS / f"{name}.json")
    return [c.ref for c in runbooks.for_incident(asdict(diagnose(inc)), inc.alert.name)]


def test_every_runbook_is_split_into_sections():
    chunks = runbooks.load()
    files = {c.file for c in chunks}
    assert {"high-error-rate.md", "high-latency.md", "target-down.md",
            "dependency-failure.md", "pod-restarts.md"} <= files
    assert all(c.text and c.heading for c in chunks)
    assert "high-error-rate.md § 4. Fix" in {c.ref for c in chunks}


@pytest.mark.parametrize("scenario,expected_first", [
    ("bad-deploy", "high-error-rate.md § 4. Fix"),
    ("orders-code-bug", "high-error-rate.md § 4. Fix"),
    ("dependency-failure", "dependency-failure.md"),
    ("resource-pressure", "pod-restarts.md"),
])
def test_right_runbook_for_each_verdict(scenario, expected_first):
    assert top(scenario)[0].startswith(expected_first)


def test_false_alarm_gets_the_alerts_own_runbook():
    assert top("false-alarm")[0].startswith("high-error-rate.md")


def test_alert_specific_runbook_wins():
    chunks = runbooks.load()
    for alert, file in (("OpsPilotHighLatency", "high-latency.md"), ("OpsPilotTargetDown", "target-down.md")):
        got = runbooks.search(f"{alert} confirm investigate", chunks, prefer=alert)
        assert got and all(c.file == file for c in got)


def test_words():
    assert runbooks.words("Pods RESTARTING, restarts!") == ["pod", "restart", "restart"]
    assert runbooks.words("OpsPilotHighErrorRate") == ["ops", "pilot", "high", "error", "rate"]


def test_nothing_matches_nothing(tmp_path):
    assert runbooks.search("anything", []) == []
    assert runbooks.load(tmp_path) == []
    assert runbooks.search("zzzz qqqq", runbooks.load()) == []

"""Every recorded incident must be diagnosed exactly as its 'expected' block says."""
from pathlib import Path

import pytest

from opspilot_agent.analyzer import diagnose
from opspilot_agent.scenario import load

SCENARIOS = sorted((Path(__file__).resolve().parents[1] / "scenarios").glob("*.json"))


def test_there_are_scenarios():
    assert len(SCENARIOS) >= 5


@pytest.mark.parametrize("path", SCENARIOS, ids=lambda p: p.stem)
def test_scenario(path):
    incident, expected = load(path)
    d = diagnose(incident)
    assert d.verdict == expected["verdict"]
    assert d.root_cause_service == expected["root_cause_service"]
    assert d.collateral_services == expected["collateral_services"]
    assert d.suspect_commit == expected["suspect_commit"]
    assert d.action.kind == expected["action"]
    assert d.evidence, "a diagnosis must always show its evidence"
    assert 0 < d.confidence <= 0.95


def test_bad_deploy_summary_reads_correctly():
    d = diagnose(load(SCENARIOS[0].parent / "bad-deploy.json")[0])
    assert "30s after commit a1b2c3d" in d.summary
    assert "orders is failing only because it calls inventory" in d.summary


def test_unrelated_commit_is_ruled_out_with_a_reason():
    d = diagnose(load(SCENARIOS[0].parent / "bad-deploy.json")[0])
    ruled_out = [e.detail for e in d.evidence if e.kind == "deploy" and "ruled out" in e.detail]
    assert any("9e8d7c6" in r and "no running service" in r for r in ruled_out)

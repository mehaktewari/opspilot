import json
from pathlib import Path

import pytest

from app.policy import evaluate, raw

ROOT = Path(__file__).resolve().parents[2]
POLICY = ROOT / "policies" / "execute.rego"
CASES = json.loads((ROOT / "policies" / "testdata" / "cases.json").read_text(encoding="utf-8"))["cases"]


@pytest.mark.parametrize("case", CASES, ids=[c["name"] for c in CASES])
def test_policy_itself_gives_the_expected_answer(case):
    out = raw(POLICY, case["input"])
    assert out["allow"] is case["allow"]
    assert sorted(out["deny"]) == case["deny"]


@pytest.mark.parametrize("case", CASES, ids=[c["name"] for c in CASES])
def test_dashboard_decision_matches(case):
    d = evaluate(POLICY, case["input"])
    assert d.allow is case["allow"]
    assert sorted(d.reasons) == case["deny"]


def test_cases_cover_both_answers():
    assert {c["allow"] for c in CASES} == {True, False}


def test_missing_policy_file_is_a_no(tmp_path):
    d = evaluate(tmp_path / "nope.rego", CASES[0]["input"])
    assert not d.allow and "did not run" in d.reasons[0]


def test_broken_policy_is_a_no(tmp_path):
    p = tmp_path / "broken.rego"
    p.write_text("package opspilot.execute\nallow := true\ndeny contains x if {{{\n")
    d = evaluate(p, CASES[0]["input"])
    assert not d.allow and "failed" in d.reasons[0]


def test_only_a_real_true_counts_as_yes(tmp_path):
    p = tmp_path / "sneaky.rego"
    p.write_text('package opspilot.execute\nallow := "yes"\ndeny := set()\n')
    assert not evaluate(p, CASES[0]["input"]).allow


def test_allow_with_reasons_is_a_no(tmp_path):
    p = tmp_path / "mixed.rego"
    p.write_text('package opspilot.execute\nallow := true\ndeny := {"something is wrong"}\n')
    d = evaluate(p, CASES[0]["input"])
    assert not d.allow and d.reasons == ["something is wrong"]


def test_engine_timeout_is_a_no():
    d = evaluate(POLICY, CASES[0]["input"], timeout=0.001)
    assert not d.allow and "TimeoutExpired" in d.reasons[0]

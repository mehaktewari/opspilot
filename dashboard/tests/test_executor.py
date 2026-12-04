from pathlib import Path

import pytest

from app import executor
from app.executor import Settings

from .gitrepo import VALUES, commit, git, incident, make_repo

POLICY = Path(__file__).resolve().parents[2] / "policies" / "execute.rego"


@pytest.fixture
def repo(tmp_path):
    shas = make_repo(tmp_path / "repo")
    return tmp_path / "repo", shas


def settings(path, push=False):
    return Settings(path, push, POLICY)


def test_facts_come_from_git(repo):
    path, shas = repo
    f = executor.commit_facts(path, shas["bad"])
    assert f["exists"] and f["in_history"] and f["parents"] == 1
    assert f["files"] == [VALUES] and f["already_reverted"] is False
    assert f["subject"] == "feat: bad release" and f["age_hours"] < 1
    assert executor.repo_facts(path) == {"configured": True, "clean": True, "branch": "main"}


@pytest.mark.parametrize("target", ["--help", "HEAD", "abc", "deadbeef; rm -rf /", "", "0" * 41])
def test_odd_targets_never_reach_git(repo, target):
    path, _ = repo
    assert executor.commit_facts(path, target) == {"exists": False, "files": []}


def test_revert_runs_and_fixes_the_file(repo):
    path, shas = repo
    out = executor.run(incident(shas["bad"]), "Mehak", "Mehak", settings(path))
    assert out.ran, out.decision.reasons
    assert 'BUGGY: "false"' in (path / VALUES).read_text()
    msg = git(path, "log", "-1", "--format=%B")
    assert f"This reverts commit {executor.commit_facts(path, shas['bad'])['sha']}" in msg
    assert "approved by Mehak" in msg
    assert git(path, "status", "--porcelain") == ""
    assert not out.pushed


def test_second_run_is_blocked(repo):
    path, shas = repo
    assert executor.run(incident(shas["bad"]), "Mehak", "Mehak", settings(path)).ran
    again = executor.run(incident(shas["bad"]), "Mehak", "Mehak", settings(path))
    assert not again.ran and "the commit has already been reverted" in again.decision.reasons


def test_needs_a_human_approval(repo):
    path, shas = repo
    for approver in (None, "opspilot-agent"):
        out = executor.run(incident(shas["bad"]), approver, "Mehak", settings(path))
        assert not out.ran and "a person must approve, not a machine" in out.decision.reasons
    out = executor.run(incident(shas["bad"], status="open"), "Mehak", "Mehak", settings(path))
    assert not out.ran
    assert git(path, "log", "-1", "--format=%s") == "feat: bad release"


def test_dirty_repo_is_blocked_and_left_alone(repo):
    path, shas = repo
    (path / "notes.txt").write_text("work in progress")
    out = executor.run(incident(shas["bad"]), "Mehak", "Mehak", settings(path))
    assert not out.ran and "the repository has uncommitted changes" in out.decision.reasons
    assert (path / "notes.txt").read_text() == "work in progress"


def test_other_branch_is_blocked(repo):
    path, shas = repo
    git(path, "checkout", "-q", "-b", "feature")
    out = executor.run(incident(shas["bad"]), "Mehak", "Mehak", settings(path))
    assert "the repository must be on main (it is on feature)" in out.decision.reasons


def test_commit_outside_allowed_paths_is_blocked(repo):
    path, shas = repo
    out = executor.run(incident(shas["docs"]), "Mehak", "Mehak", settings(path))
    assert not out.ran
    assert "touches a file outside services/ and deploy/helm/: README.md" in out.decision.reasons


def test_protected_file_is_blocked(repo):
    path, _ = repo
    sha = commit(path, {".github/workflows/ci.yml": "name: CI\n"}, "ci: change")
    out = executor.run(incident(sha), "Mehak", "Mehak", settings(path))
    assert "touches a protected file: .github/workflows/ci.yml" in out.decision.reasons


def test_merge_commit_is_blocked(repo):
    path, _ = repo
    git(path, "checkout", "-q", "-b", "side")
    commit(path, {"services/orders/x.py": "x = 1\n"}, "side change")
    git(path, "checkout", "-q", "main")
    git(path, "merge", "-q", "--no-ff", "-m", "merge side", "side")
    merge = git(path, "rev-parse", "--short", "HEAD")
    out = executor.run(incident(merge), "Mehak", "Mehak", settings(path))
    assert "merge commits are not reverted automatically" in out.decision.reasons


def test_commit_not_on_main_is_blocked(repo):
    path, _ = repo
    git(path, "checkout", "-q", "-b", "side")
    sha = commit(path, {"services/orders/x.py": "x = 1\n"}, "side change")
    git(path, "checkout", "-q", "main")
    out = executor.run(incident(sha), "Mehak", "Mehak", settings(path))
    assert "the commit is not part of main's history" in out.decision.reasons


def test_no_repo_configured_is_blocked():
    out = executor.run(incident("abc1234"), "Mehak", "Mehak", Settings(None, False, POLICY))
    assert out.decision.reasons == ["no repository is configured for OpsPilot to change"]


def test_conflicting_revert_fails_cleanly(repo):
    path, shas = repo
    commit(path, {VALUES: 'services:\n  inventory:\n    env:\n      BUGGY: "maybe"\n'}, "feat: later change")
    out = executor.run(incident(shas["bad"]), "Mehak", "Mehak", settings(path))
    assert not out.ran and out.decision.allow and "git revert failed" in out.notes[0]
    assert git(path, "status", "--porcelain") == ""
    assert git(path, "log", "-1", "--format=%s") == "feat: later change"


def test_push_goes_to_the_remote(tmp_path, repo):
    path, shas = repo
    remote = tmp_path / "remote.git"
    git(tmp_path, "init", "-q", "--bare", str(remote))
    git(path, "remote", "add", "origin", str(remote))
    git(path, "push", "-q", "-u", "origin", "main")
    out = executor.run(incident(shas["bad"]), "Mehak", "Mehak", settings(path, push=True))
    assert out.ran and out.pushed
    assert git(remote, "log", "-1", "--format=%s", "main").startswith('Revert "feat: bad release"')

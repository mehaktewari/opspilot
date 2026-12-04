package opspilot.execute_test

import data.opspilot.execute

good := {
	"action": {"kind": "git_revert", "target": "abc1234"},
	"incident": {"status": "approved", "verdict": "bad_deploy", "confidence": 0.9, "suspect_commit": "abc1234"},
	"approval": {"actor": "Mehak Tewari"},
	"repo": {"configured": true, "clean": true, "branch": "main"},
	"commit": {
		"exists": true, "in_history": true, "parents": 1,
		"files": ["deploy/helm/opspilot-app/values.yaml"],
		"already_reverted": false, "age_hours": 0.5,
	},
}

test_good_revert_is_allowed if {
	execute.allow with input as good
	count(execute.deny) == 0 with input as good
}

test_open_incident_is_blocked if {
	not execute.allow with input as object.union(good, {"incident": object.union(good.incident, {"status": "open"})})
}

test_machine_approver_is_blocked if {
	inp := object.union(good, {"approval": {"actor": "opspilot-agent"}})
	"a person must approve, not a machine" in execute.deny with input as inp
}

test_low_confidence_is_blocked if {
	inp := object.union(good, {"incident": object.union(good.incident, {"confidence": 0.5})})
	not execute.allow with input as inp
}

test_wrong_commit_is_blocked if {
	inp := object.union(good, {"action": {"kind": "git_revert", "target": "def5678"}})
	"the commit to revert is not the one the agent blamed" in execute.deny with input as inp
}

test_other_action_kinds_are_blocked if {
	inp := object.union(good, {"action": {"kind": "scale", "target": "abc1234"}})
	"only a git revert can run automatically" in execute.deny with input as inp
}

test_protected_and_outside_files_are_blocked if {
	inp := object.union(good, {"commit": object.union(good.commit, {"files": [".github/workflows/ci.yml", "README.md"]})})
	d := execute.deny with input as inp
	"touches a protected file: .github/workflows/ci.yml" in d
	"touches a file outside services/ and deploy/helm/: README.md" in d
}

test_secret_looking_file_is_blocked if {
	inp := object.union(good, {"commit": object.union(good.commit, {"files": ["services/orders/secrets.yaml"]})})
	not execute.allow with input as inp
}

test_merge_and_reverted_commits_are_blocked if {
	inp := object.union(good, {"commit": object.union(good.commit, {"parents": 2, "already_reverted": true})})
	d := execute.deny with input as inp
	"merge commits are not reverted automatically" in d
	"the commit has already been reverted" in d
}

test_dirty_repo_or_other_branch_is_blocked if {
	inp := object.union(good, {"repo": {"configured": true, "clean": false, "branch": "feature"}})
	d := execute.deny with input as inp
	"the repository has uncommitted changes" in d
	"the repository must be on main (it is on feature)" in d
}

test_missing_repo_is_blocked if {
	inp := object.union(good, {"repo": {"configured": false}, "commit": {}})
	execute.deny == {"no repository is configured for OpsPilot to change"} with input as inp
}

test_unknown_commit_is_blocked if {
	inp := object.union(good, {"commit": {"exists": false, "files": []}})
	execute.deny == {"the commit does not exist in the repository"} with input as inp
}

test_empty_input_is_blocked if {
	not execute.allow with input as {}
}

test_missing_numbers_are_reported if {
	inp := json.remove(good, ["incident/confidence", "commit/age_hours"])
	d := execute.deny with input as inp
	"confidence missing is below 0.7" in d
	"the commit is too old to revert automatically (missing hours, limit 72)" in d
	not execute.allow with input as inp
}

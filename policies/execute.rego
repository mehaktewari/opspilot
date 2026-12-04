# Guardrails for OpsPilot's write actions.
#
# The dashboard asks this policy before it changes anything. `allow` is true only when every
# required fact is positively present AND there is no deny reason. A missing field counts as
# a NO (fail closed), and so does any error while evaluating the policy.
#
# Input (built by dashboard/app/executor.py from the incident and from git itself):
#   action    {kind, target}
#   incident  {status, verdict, confidence, suspect_commit}
#   approval  {actor}
#   repo      {configured, clean, branch}
#   commit    {exists, in_history, parents, files, already_reverted, age_hours}
package opspilot.execute

# Only these parts of the repo may be changed by an automatic revert.
allowed_prefixes := ["services/", "deploy/helm/"]

# Never touched automatically, even when inside an allowed folder.
protected_prefixes := [".github/", "policies/", "deploy/argocd/", "dashboard/", "agent/"]

protected_words := ["secret", "credential", "password", "token", ".pem", ".key"]

min_confidence := 0.7

max_files := 20

max_age_hours := 72

machine_actors := {"opspilot-agent", "opspilot-executor"}

default allow := false

allow if {
	input.action.kind == "git_revert"
	input.incident.status == "approved"
	input.incident.verdict == "bad_deploy"
	confidence_ok
	input.action.target == input.incident.suspect_commit
	human_approver
	input.repo.configured == true
	input.repo.clean == true
	input.repo.branch == "main"
	input.commit.exists == true
	input.commit.in_history == true
	input.commit.parents == 1
	input.commit.already_reverted == false
	count(input.commit.files) > 0
	count(input.commit.files) <= max_files
	age_ok
	count(deny) == 0
}

# Number checks as named rules, so a MISSING number is simply "not ok" in every Rego engine.
confidence_ok if input.incident.confidence >= min_confidence

age_ok if input.commit.age_hours <= max_age_hours

human_approver if {
	is_string(input.approval.actor)
	trim_space(input.approval.actor) != ""
	not machine_actors[input.approval.actor]
}

# Values as text for the messages below ("missing" when the field is absent).
default status_text := "missing"

status_text := text(input.incident.status)

default confidence_text := "missing"

confidence_text := text(input.incident.confidence)

default branch_text := "missing"

branch_text := text(input.repo.branch)

default age_text := "missing"

age_text := text(input.commit.age_hours)

text(x) := x if is_string(x)

text(x) := sprintf("%v", [x]) if not is_string(x)

# ---------- reasons to say no (shown to the person in the dashboard) ----------

deny contains "only a git revert can run automatically" if not input.action.kind == "git_revert"

deny contains msg if {
	not input.incident.status == "approved"
	msg := sprintf("incident must be approved by a person first (status is %s)", [status_text])
}

deny contains "only a bad deploy is fixed by reverting a commit" if not input.incident.verdict == "bad_deploy"

deny contains msg if {
	not confidence_ok
	msg := sprintf("confidence %s is below %v", [confidence_text, min_confidence])
}

deny contains "the commit to revert is not the one the agent blamed" if {
	not input.action.target == input.incident.suspect_commit
}

deny contains "a person must approve, not a machine" if not human_approver

deny contains "no repository is configured for OpsPilot to change" if not input.repo.configured == true

deny contains "the repository has uncommitted changes" if {
	input.repo.configured == true
	not input.repo.clean == true
}

deny contains msg if {
	input.repo.configured == true
	not input.repo.branch == "main"
	msg := sprintf("the repository must be on main (it is on %s)", [branch_text])
}

deny contains "the commit does not exist in the repository" if {
	input.repo.configured == true
	not input.commit.exists == true
}

deny contains "the commit is not part of main's history" if {
	input.commit.exists == true
	not input.commit.in_history == true
}

deny contains "merge commits are not reverted automatically" if {
	input.commit.exists == true
	not input.commit.parents == 1
}

deny contains "the commit has already been reverted" if {
	input.commit.exists == true
	not input.commit.already_reverted == false
}

deny contains "the commit changes no files" if {
	input.commit.exists == true
	not count(input.commit.files) > 0
}

deny contains msg if {
	count(input.commit.files) > max_files
	msg := sprintf("the commit changes %d files (limit %d)", [count(input.commit.files), max_files])
}

deny contains msg if {
	input.commit.exists == true
	not age_ok
	msg := sprintf("the commit is too old to revert automatically (%s hours, limit %v)", [age_text, max_age_hours])
}

deny contains msg if {
	some f in input.commit.files
	protected(f)
	msg := sprintf("touches a protected file: %s", [f])
}

deny contains msg if {
	some f in input.commit.files
	not protected(f)
	not allowed(f)
	msg := sprintf("touches a file outside services/ and deploy/helm/: %s", [f])
}

protected(f) if {
	some p in protected_prefixes
	startswith(f, p)
}

protected(f) if {
	some w in protected_words
	contains(lower(f), w)
}

allowed(f) if {
	some p in allowed_prefixes
	startswith(f, p)
}

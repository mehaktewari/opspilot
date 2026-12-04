# Policies

`execute.rego` decides whether OpsPilot may run a fix by itself. The dashboard asks it right
before acting, with facts read from git (not from the incident). It says **yes** only when every
check passes; anything missing, unclear or broken counts as **no**.

| Check | Why |
|---|---|
| The action is a `git revert` | the only write action OpsPilot has |
| The incident is approved by a person, not `opspilot-agent` | a human stays in charge |
| Verdict is `bad_deploy`, confidence at least 70% | do not revert on a guess |
| The commit is the one the agent blamed | no swapping the target after approval |
| The repo is on `main` and has no uncommitted changes | never mix with someone's work |
| The commit exists, is in `main`'s history, is not a merge, is not already reverted | a clean, single revert |
| At most 20 files, at most 72 hours old | small and recent changes only |
| Only `services/` and `deploy/helm/`; never `.github/`, `policies/`, `deploy/argocd/`, `agent/`, `dashboard/` or anything that looks like a secret | OpsPilot cannot change CI, its own rules or credentials |

Testing:

```bash
opa test -v policies/                          # unit tests (official OPA)
python policies/check_cases.py opa             # testdata/cases.json with OPA
python policies/check_cases.py regopy          # the same cases with the dashboard's engine
```

The dashboard evaluates the policy with [regopy](https://microsoft.github.io/rego-cpp/)
(Microsoft's Rego engine) in a child process, so a crash or timeout is just another **no**.
CI runs the same cases through the official `opa` binary to prove both engines agree.

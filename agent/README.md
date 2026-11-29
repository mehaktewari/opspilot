# OpsPilot agent

Diagnoses an incident the way an on-call engineer would, and proposes the smallest safe fix.

1. **Which services are failing, and since when?** Error rate above 5% for 2+ samples, with real traffic.
2. **Which one is the root cause?** The dependency map (read from `deploy/helm/opspilot-app/values.yaml`:
   orders has `INVENTORY_URL`, so orders → inventory) separates the cause from services that only fail
   because they call it. Topology decides, not timing: scrape delays can make a downstream service
   look like it failed first.
3. **Did a deploy cause it?** Commits from up to 15 minutes before onset are checked against what they
   actually changed. A `values.yaml` diff is attributed to the service block it sits in, so a change to
   inventory's settings never gets blamed on orders, and a README commit is ruled out with a reason.
4. **What to do:** `git revert <commit>` for a bad deploy (Argo CD then rolls back), or a pointer to
   the right service for restarts, upstream failures and unknowns. A false alarm gets "no action".

Every diagnosis shows its **evidence** and a **confidence**. Nothing is executed: the action is a
proposal for a human to approve.

## Run it

```bash
cd agent
pip install -r requirements.txt -r requirements-dev.txt
python -m opspilot_agent scenario scenarios/bad-deploy.json     # recorded incident -> markdown report
python -m opspilot_agent --json scenario scenarios/false-alarm.json
pytest -q                                                        # 24 tests
```

Against a running cluster (Prometheus port-forwarded to 9090):

```bash
python -m opspilot_agent live --alert-service orders --prometheus http://localhost:9090 --repo ..
```

## Recorded incidents (`scenarios/`)

| Scenario | What happened | Expected diagnosis |
|---|---|---|
| `bad-deploy` | BUGGY=true for inventory; orders fails too; an unrelated README commit earlier | bad deploy, inventory, revert the BUGGY commit |
| `dependency-failure` | inventory breaks with no deploy; alert is on orders | upstream failure in inventory |
| `resource-pressure` | inventory pods restart under memory pressure | restarts, investigate inventory |
| `false-alarm` | 2 failed requests at one request per minute | no action |
| `orders-code-bug` | a code change breaks orders; inventory healthy | bad deploy, orders, revert |

## Layout

| File | Role |
|---|---|
| `opspilot_agent/analyzer.py` | the diagnosis rules |
| `opspilot_agent/changes.py` | which services a commit could affect |
| `opspilot_agent/topology.py` | dependency map from Helm values |
| `opspilot_agent/sources.py` | real data: git history, Prometheus `query_range` |
| `opspilot_agent/report.py` | markdown incident report |
| `tests/` | scenario tests, edge cases, and an end-to-end test with a temp git repo + fake Prometheus |

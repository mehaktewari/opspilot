# Runbook: OpsPilotHighLatency

**Alert:** a service's 95th percentile response time is above 500ms for 2 minutes.
**Severity:** warning (it does not page; it often comes before an error-rate alert)

## 1. Confirm
- Grafana → *OpsPilot: service health* → "p95 latency by service". One service or all of them?
- Slow on every endpoint, or one? The "Requests per second" panel shows whether traffic jumped too.

## 2. Slow because of a deploy
- A slow release looks like a latency step right after an Argo CD sync of `opspilot-dev`.
- `git log --oneline -5 -- deploy/helm services` shows what changed. `BUGGY: "true"` also adds delay.
- If a commit is to blame, handle it like a bad deploy: see high-error-rate.md § 4. Fix.

## 3. Slow because of a dependency
- orders waits for inventory: when inventory is slow, orders is slow too. Look at inventory first.

## 4. Slow because of resources
- CPU throttling or memory pressure: `kubectl -n opspilot top pods` and `kubectl -n opspilot get pods`.
- On a laptop, check free memory with `scripts/preflight.sh` before blaming the code.

## 5. After
- If latency recovered on its own, note the time window; repeated warnings deserve a ticket.

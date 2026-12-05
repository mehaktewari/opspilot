# Runbook: OpsPilotTargetDown

**Alert:** Prometheus could not scrape a pod's `/metrics` for 1 minute.
**Severity:** critical (error-rate and latency alerts for the same service are muted meanwhile)

## 1. Confirm
- `kubectl -n opspilot get pods`: is the pod Running and Ready? Look at RESTARTS and AGE.
- `kubectl -n opspilot describe pod <pod>`: the Events at the bottom say why it is not ready.

## 2. Pod crashing or restarting
- CrashLoopBackOff after a deploy usually means the new version fails at startup.
  Read the last logs: `kubectl -n opspilot logs <pod> --previous`.
- If a commit is to blame, roll it back through Git: see high-error-rate.md § 4. Fix.

## 3. Pod not scheduled
- Pending pods: the node is out of memory or CPU. `kubectl describe pod <pod>` shows "Insufficient memory".
- On a laptop, free memory first (`scripts/preflight.sh`), then let the scheduler retry.

## 4. Pod fine, scrape failing
- The pod is Ready but `/metrics` does not answer: check the port and the
  `prometheus.io/scrape` annotation in the Helm chart, and the NetworkPolicy.

## 5. After
- Once the pod answers again, the alert resolves within about a minute.

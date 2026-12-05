# Runbook: upstream dependency failure

**When:** a service fails only because a service it calls is failing (for example orders → inventory).
OpsPilot reports this as "Upstream failure" and names the upstream service as the root cause.

## 1. Confirm the chain
- Which service fails first? The root cause starts failing before the services that call it.
- The call graph comes from the `*_URL` settings in `deploy/helm/opspilot-app/values.yaml`.

## 2. Fix the upstream service, not the caller
- Work on the root-cause service. Restarting or rolling back the caller does not help.
- Then follow the runbook for the upstream's own alert (high-error-rate.md or target-down.md).

## 3. Callers recover by themselves
- Once the upstream is healthy, callers' error rates drop without any change to them.
- If a caller keeps failing after the upstream recovered, treat it as its own incident.

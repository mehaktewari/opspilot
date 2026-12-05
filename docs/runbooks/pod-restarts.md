# Runbook: pods restarting (resource pressure)

**When:** a service fails and its pods keep restarting, with no recent deploy to blame.
OpsPilot reports this as "Restarts".

## 1. Confirm
- `kubectl -n opspilot get pods`: RESTARTS going up? `describe pod` shows the last state.
- "OOMKilled" means the container hit its memory limit.

## 2. Memory limit too low
- Compare usage with the limit: `kubectl -n opspilot top pods`.
- Raise `resources.limits.memory` for that service in `deploy/helm/opspilot-app/values.yaml`,
  commit and push. Argo CD rolls it out. Do not edit the Deployment by hand.

## 3. The machine is full
- On a laptop the whole cluster shares 8 GB: run `scripts/preflight.sh` and close heavy apps.
- Do not add replicas while memory is short: they make it worse.

## 4. Probes too strict
- Liveness probe failures under CPU pressure restart healthy pods. The chart has a startupProbe;
  check the probe timings before changing code.

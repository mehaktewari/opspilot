#!/usr/bin/env bash
# Add Loki + Alloy (logs) to the local cluster through Argo CD. Optional: needs ~300 MB more.
#   bash scripts/logging-up.sh      (after monitoring-up.sh)
set -euo pipefail
cd "$(dirname "$0")/.."

CTX=kind-opspilot
K="kubectl --context $CTX"

$K -n argocd get application grafana >/dev/null 2>&1 \
  || { echo "Monitoring isn't set up. Run: bash scripts/monitoring-up.sh"; exit 1; }

MIN_FREE_MB="${MIN_FREE_MB:-700}" WARN_FREE_MB="${WARN_FREE_MB:-1200}" bash scripts/preflight.sh

echo "==> Registering Loki and Alloy with Argo CD"
$K apply -f deploy/argocd/logging.yaml

echo "==> Waiting for both to sync (first time pulls images: 2-5 minutes)"
for app in loki alloy; do
  s=""
  for i in $(seq 1 72); do
    s=$($K -n argocd get application "$app" -o jsonpath='{.status.sync.status}/{.status.health.status}' 2>/dev/null || true)
    [ "$s" = "Synced/Healthy" ] && break
    sleep 5
  done
  echo "  $app: ${s:-unknown}"
  [ "$s" = "Synced/Healthy" ] || { echo "  $app did not become healthy:"; $K -n monitoring get pods; exit 1; }
done

cat <<MSG

Logs are being collected.
  kubectl --context $CTX -n monitoring port-forward svc/grafana 3000:80
  Grafana -> Explore -> data source "Loki" -> {namespace="opspilot"}
  or the "Error logs" panel at the bottom of the OpsPilot dashboard.
To remove: kubectl --context $CTX delete -f deploy/argocd/logging.yaml
MSG

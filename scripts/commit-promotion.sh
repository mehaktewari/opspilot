#!/usr/bin/env bash
# Commit a promotion made by scripts/promote.py and push it to main (used by promote.yml).
#   commit-promotion.sh <env> <tag> <detail line> <gates line>
set -euo pipefail
env="$1" tag="$2" detail="$3" gates="$4"
file="deploy/helm/opspilot-app/values-$env.yaml"
git config user.name "github-actions[bot]"
git config user.email "41898282+github-actions[bot]@users.noreply.github.com"
git add "$file"
git commit -q -m "deploy($env): opspilot $tag" -m "$detail" -m "$gates"
for i in 1 2 3; do              # someone may have pushed meanwhile: rebase on top and retry
  git push -q origin HEAD:main && { git log --oneline -1; exit 0; }
  git pull -q --rebase origin main
done
echo "::error::could not push the promotion"; exit 1

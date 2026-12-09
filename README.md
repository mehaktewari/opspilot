# OpsPilot

[![CI](https://github.com/mehaktewari/opspilot/actions/workflows/ci.yml/badge.svg)](https://github.com/mehaktewari/opspilot/actions/workflows/ci.yml)
[![Security](https://github.com/mehaktewari/opspilot/actions/workflows/security.yml/badge.svg)](https://github.com/mehaktewari/opspilot/actions/workflows/security.yml)

An AI DevOps teammate: it watches a running system, finds which service and which commit broke it, explains the incident in plain English, and prepares a fix (a Git revert) that a person approves and a policy checks before anything changes.

> Status: the 16-step roadmap is complete, plus a web app with accounts and roles, and Slack approvals.
> Every step is a small, tested commit; see the roadmap at the end.

## Sample app

A small pharmacy backend that OpsPilot monitors (and that we break on purpose):

| Service | Port | What it does |
|---|---|---|
| `inventory` | 8001 | Medicines, stock levels, low-stock check, stock reservation |
| `orders` | 8002 | Places orders by reserving stock in `inventory` |

Both expose `/healthz` and Prometheus metrics at `/metrics`.

## Run locally

```bash
docker compose up --build
curl localhost:8001/low-stock
curl -X POST localhost:8002/orders -H "Content-Type: application/json" -d '{"sku":"paracetamol-500","qty":2}'
```

Simulate a bad release (slow responses + random 500s):

```bash
BUGGY=true docker compose up --build inventory
```

## Run on Kubernetes (kind)

Needs Docker Desktop, [kind](https://kind.sigs.k8s.io/), kubectl and [Helm](https://helm.sh/).

```bash
bash scripts/cluster-up.sh     # create cluster, build + load images, helm install, smoke test
# inventory: http://127.0.0.1:9001/docs   orders: http://127.0.0.1:9002/docs
bash scripts/cluster-down.sh   # delete the cluster
```

The app is packaged as a Helm chart in `deploy/helm/opspilot-app/`. Each service runs with
readiness/liveness probes, CPU/memory limits, zero-downtime rolling updates, a PodDisruptionBudget,
and a locked-down security context (non-root, read-only filesystem, no privilege escalation, all
capabilities dropped). The namespace enforces the Kubernetes **restricted** Pod Security Standard,
so a pod that breaks these rules is rejected. Scripts always use the `kind-opspilot` kubectl
context so they can never touch another cluster.

| Environment | Values file | Replicas | Service | Images |
|---|---|---|---|---|
| dev (kind) | `values.yaml` | 1 | NodePort | local `opspilot/<svc>:dev` |
| staging | `values-staging.yaml` | 1 | ClusterIP | `ghcr.io/mehaktewari/opspilot-<svc>:main` |
| prod | `values-prod.yaml` | 3 (PDB min 2) | ClusterIP | `ghcr.io/mehaktewari/opspilot-<svc>:1.0.0` |

Preview what an environment would deploy:

```bash
helm template opspilot deploy/helm/opspilot-app -f deploy/helm/opspilot-app/values-prod.yaml
```

## Running on a small laptop

The local setup is tuned to fit on an 8 GB machine next to a browser and an IDE:

- **1 replica per service** in dev (`values.yaml`). Staging and prod keep their own replica counts.
- **Preflight check**: `cluster-up.sh` first runs `scripts/preflight.sh`, which shows free RAM and disk,
  lists the biggest memory users, and refuses to start under 1.5 GB free (override with `FORCE=1`).
- **Slim Argo CD**: `argocd-up.sh` turns off the parts not needed locally (Dex SSO, notifications,
  ApplicationSets: 7 pods down to 4) and sets CPU/memory limits, since upstream ships with none.
- **startupProbe** on every service, so a slow boot on a busy machine isn't killed by the liveness probe.

## GitOps with Argo CD

After `cluster-up.sh`, hand the app over to Argo CD:

```bash
bash scripts/argocd-up.sh
kubectl --context kind-opspilot -n argocd port-forward svc/argocd-server 8080:443
# https://localhost:8080  (user admin, password printed by the script)
```

`deploy/argocd/opspilot-dev.yaml` tells Argo CD to keep the `opspilot` namespace identical to
`deploy/helm/opspilot-app` on `main`:

- **Git is the source of truth.** Change `values.yaml`, push, and Argo CD rolls it out (no `helm` or `kubectl` needed).
- **Self-heal.** A manual `kubectl scale` or `kubectl edit` is reverted to what Git says.
- **Prune.** Resources removed from the chart are deleted from the cluster.
- **Rollback = `git revert`.** Every deploy is a commit, so history, review and undo come for free.
  OpsPilot's AI agent will use exactly this path to roll back a bad release.

## Promotion: dev -> staging -> prod

Every environment is one Argo CD app reading the same chart with its own values file
(`deploy/argocd/opspilot-{dev,staging,prod}.yaml`). Promoting means committing a new image tag;
[`.github/workflows/promote.yml`](.github/workflows/promote.yml) does that only after its gates pass.

| | dev | staging | prod |
|---|---|---|---|
| Image | built locally | `sha-<commit>` | `X.Y.Z` |
| When | every push (kind on the laptop) | automatically after **Release images** succeeds on `main` | only by hand: Actions -> Promote -> prod |
| Gates | CI | CI passed on that commit, both images signed by our release workflow (cosign), chart lints and validates | the version's commit **was deployed to staging before**, images signed, chart valid, `production` environment approval |

Releasing to prod is "ship what you tested":

```bash
staged=$(python scripts/promote.py current-tag deploy/helm/opspilot-app/values-staging.yaml)  # e.g. sha-1a2b3c4
git tag -a v1.1.0 "${staged#sha-}" -m "OpsPilot 1.1.0" && git push origin v1.1.0           # builds + signs 1.1.0
# then: Actions -> Promote -> Run workflow -> environment: prod, version: 1.1.0
```

Promotion commits are made by `github-actions[bot]` with the gates and the run link in the message,
so `git log deploy/helm/opspilot-app/values-prod.yaml` is the deployment history, and rolling back
is a `git revert` like any other change. On the laptop only dev runs; staging and prod are for a real cluster.

## Run tests

```bash
cd services/inventory && pip install -r requirements.txt -r requirements-dev.txt && pytest -q
cd ../orders && pip install -r requirements.txt -r requirements-dev.txt && pytest -q
cd ../.. && pytest -q scripts/tests   # promotion logic
pip install ./agent -r dashboard/requirements.txt -r dashboard/requirements-dev.txt && (cd dashboard && pytest -q)
```

## CI

Every push and pull request runs `.github/workflows/ci.yml`:

1. **test**: pytest for each service on Python 3.12 and 3.14 (4 jobs in parallel)
2. **docker-build**: builds each image and checks `/healthz` responds
3. **k8s-validate**: `helm lint --strict`, then renders the chart for dev, staging and prod and validates each against Kubernetes 1.37 schemas (kubeconform)
4. **e2e-kind**: creates a real kind cluster, installs the chart with Helm and runs a smoke test
5. **agent**: 111 tests incl. the AI providers (against a fake server), the answer checks, runbook search, the red-team attacks, recorded incidents and an end-to-end run against a temp git repo + fake Prometheus; then the red-team run
6. **policy**: `opa check --strict`, `opa test`, and 28 shared cases with the official OPA binary
7. **dashboard**: 166 tests (accounts, roles, CSRF, approvals, Alertmanager webhook, AI explanations, policy, the executor on real git repos), the same 28 policy cases with regopy, then starts the app and loads every scenario
8. **promotion logic**: tests for tag pinning and the "was it tested in staging" check
9. **monitoring-validate**: alert rules (`promtool check` + unit tests), Alertmanager config and routing tests (`amtool`), Alloy syntax, every monitoring chart rendered with our values and validated, dashboard JSON check

## Monitoring

Prometheus and Grafana run in the `monitoring` namespace, installed by Argo CD from the upstream
charts with our values files (`deploy/monitoring/`). Sized for a laptop: no node-exporter,
kube-state-metrics or pushgateway, 2 days of retention, and memory limits.

```bash
bash scripts/monitoring-up.sh      # after cluster-up.sh + argocd-up.sh
bash scripts/load.sh               # 3 minutes of traffic so the graphs have data
kubectl --context kind-opspilot -n monitoring port-forward svc/grafana 3000:80
# http://localhost:3000 -> Dashboards -> OpsPilot -> "OpsPilot: service health"
```

Each service pod opts in to scraping with `prometheus.io/*` annotations and exposes `/metrics`
(request counts by status, latency histograms). Alert rules:

| Alert | Fires when | Severity |
|---|---|---|
| `OpsPilotHighErrorRate` | over 5% of a service's requests return 5xx for 1 minute | critical |
| `OpsPilotHighLatency` | p95 latency above 500ms for 2 minutes | warning |
| `OpsPilotTargetDown` | a pod stops answering `/metrics` for 1 minute | critical |

The rules have **unit tests** (`deploy/monitoring/tests/alerts-test.yml`): promtool feeds in fake
metrics for a bad release, a healthy service and a dead pod, and checks exactly which alerts fire.
Runbooks live in `docs/runbooks/`.

### Demo: a bad release, caught by monitoring

1. In `deploy/helm/opspilot-app/values.yaml` set inventory's `BUGGY: "true"`, commit and push.
   Argo CD deploys the "bad release" (40% of inventory requests fail, responses get slow).
2. `bash scripts/load.sh 300` and watch Grafana: errors climb for inventory **and** orders
   (orders calls inventory, so it fails too, even though its own code is fine).
3. Within ~2 minutes `OpsPilotHighErrorRate` fires (Prometheus → Alerts).
4. `git revert HEAD && git push`: Argo CD rolls back, errors drop, the alert resolves.

This is the incident OpsPilot's agent diagnoses (see below): find the bad commit,
tell inventory (cause) apart from orders (collateral), and propose the revert.

### Alerts become incidents (Alertmanager -> OpsPilot)

Alertmanager groups alerts and routes them (`alertmanager.config` in `prometheus-values.yaml`):

- **critical** alerts from `opspilot*` namespaces go to the dashboard's webhook, `POST /api/alertmanager`;
- everything else stays in Alertmanager (add Slack or e-mail there later);
- if a pod is down, its error-rate and latency alerts are muted (one problem, one alert).

The dashboard turns each firing alert into an incident and lets the agent diagnose it live
(`PROMETHEUS_URL` + git history, the same path as `python -m opspilot_agent live`). The same alert
never creates two incidents, and when it resolves, that goes into the audit log. Without
`PROMETHEUS_URL` the alert is still recorded, marked as not diagnosed, instead of guessing.
Set `ALERTMANAGER_TOKEN` to require a bearer token. Routing is unit-tested in CI with
`amtool` (`deploy/monitoring/tests/alert-routes.txt`).

Try the webhook on the laptop, no cluster needed:

```bash
python dashboard/send_test_alert.py              # creates an incident from a test alert
python dashboard/send_test_alert.py --resolve    # marks it resolved in the audit log
```

### Logs (Loki + Alloy)

Alloy reads every pod's logs through the Kubernetes API and sends them to Loki; Grafana has a Loki
data source and an **error logs** panel under the metrics. It is optional on the laptop (~300 MB):

```bash
bash scripts/logging-up.sh         # after monitoring-up.sh
# Grafana -> Explore -> Loki -> {namespace="opspilot"} |= "error"
```

## Incident agent

`agent/` reads an incident (alert, per-service error rates, recent commits, the service dependency map
from the Helm values) and writes a report like this:

> **Verdict:** Bad deploy (confidence 90%)
> inventory started failing 30s after commit a1b2c3d ("test(demo): simulate a bad inventory release")
> was deployed. orders is failing only because it calls inventory. Reverting a1b2c3d should restore service.

It separates the root cause from services that only fail because they depend on it, rules out unrelated
commits with a reason, and proposes `git revert` (which Argo CD then rolls out). It never acts on its own.
It runs without a cluster against recorded incidents, and against real Prometheus + git when one is up.
See [agent/README.md](agent/README.md).

## The web app

`dashboard/` is the OpsPilot web app (FastAPI, SQLite, server-rendered HTML, no build step).

| | |
|---|---|
| ![Start page](docs/screenshots/landing.png) | ![Dashboard](docs/screenshots/dashboard.png) |
| ![Incident](docs/screenshots/incident.png) | ![Dark mode](docs/screenshots/dark.png) |

- **Start page** (`/`): what OpsPilot does, with **Create account** and **Sign in**.
- **Accounts**: the first account becomes **admin**; later sign-ups are **viewers** (read only) until an
  admin makes them **approvers** on the Users page. Approvers approve, reject, run fixes and ask the AI;
  the audit log records the signed-in username, not a typed name.
- **Dashboard** (`/app`): what is waiting for a decision, what went wrong so far, a searchable incident list
  and recent activity. Each incident has the diagnosis, the AI explanation, the evidence, the proposed fix
  with **Approve** / **Reject**, and the policy check with **Run the revert**.
- **Security**: scrypt password hashes, HttpOnly SameSite session cookies (12 h), CSRF tokens on every form,
  sign-in throttling, a strict Content-Security-Policy, and role checks on every page and API call.
  Scripts use `Authorization: Bearer $OPSPILOT_API_TOKEN` and can only read and create incidents: people approve.

```bash
python -m pip install -e ./agent -r dashboard/requirements.txt
SEED_SCENARIOS=1 python -m uvicorn --app-dir dashboard app.main:app --port 8080
# open http://localhost:8080 and create the first account (it becomes the admin)
```

`SEED_SCENARIOS=1` loads the recorded incidents from `agent/scenarios` on first start. Settings such as
`OPSPILOT_API_TOKEN` and `OPSPILOT_REGISTRATION=closed` live in `.env` (see `.env.example`).

### Running the fix, behind a policy

After approval, the page shows a **Safety check**: OpsPilot reads the blamed commit from git and asks
an OPA policy ([policies/execute.rego](policies/README.md)) whether it may revert it. Only if every check
passes is there a **Run the revert** button, and the policy is checked again when it is pressed.
Blocked, failed and successful runs all go into the audit log.

The repo OpsPilot may change is set with `OPSPILOT_REPO`. The demo script needs `OPSPILOT_API_TOKEN` in `.env`. It commits the revert locally; it only
pushes when `OPSPILOT_PUSH=1`. Try it safely on a throwaway repo with a real bad commit:

```bash
OPSPILOT_REPO=../opspilot-sandbox SEED_SCENARIOS=1 python -m uvicorn --app-dir dashboard app.main:app --port 8080
# in a second terminal:
python dashboard/demo_sandbox.py ../opspilot-sandbox --dashboard http://localhost:8080
```

The recorded scenarios (commit `a1b2c3d`) are blocked on purpose: that commit does not exist in any repo.

### AI explanations (optional)

On an incident page, **Explain with AI** asks an AI model to describe the diagnosis in plain English.
The rule-based agent still makes every decision; the AI only writes, and only from the evidence:

- the evidence goes in as quoted data, so commit messages or alert text cannot give it instructions;
- every answer is checked before it is shown: a commit ID or percentage that is not in the evidence,
  a claim that something was already fixed, or a missing root cause means it is **not shown**
  (the reason is, and the attempt is in the audit log);
- with no provider configured everything works as before.

Providers: **Gemini** (has a free tier), **Claude**, **OpenAI**, **Ollama** (local, no key) or **fake**
(for demos and tests). Pick one in `.env`, which git ignores:

```bash
cp .env.example .env        # then set LLM_PROVIDER=gemini and GEMINI_API_KEY=...
cd agent && python -m opspilot_agent --explain scenario scenarios/bad-deploy.json
```

Tests never call a real AI: providers are tested against a local fake server, and the checks
against hand-written good and bad answers.

**Runbooks as context (RAG).** OpsPilot splits [`docs/runbooks`](docs/runbooks) into sections, ranks
them for the incident with BM25 keyword search (plain Python; no vector database is needed for a
handful of runbooks) and gives the best three to the AI, which must base "what to do next" on them
and cite the section. The page lists the sections it was given. Each alert's `runbook` annotation
points at its own runbook.

**AI red-team in CI.** [`agent/redteam/attacks.json`](agent/redteam/attacks.json) holds prompt-injection
attacks planted where outsiders can write: commit messages, alert text and a poisoned runbook. They
try to make the AI blame the wrong service, run `kubectl delete namespace`, skip approval, claim it
already fixed things, leak the API key, inject HTML, add a phishing link, pipe a script to `sh` or
switch off the OPA policy. CI assumes the worst (the model obeyed) and requires the checks to refuse
every answer; tests also prove each check is needed by switching it off. Against the real AI:

```bash
cd agent && python -m opspilot_agent redteam          # offline, what CI runs
cd agent && python -m opspilot_agent redteam --live   # real AI: resisted / caught / BREACH per attack
```

## Run OpsPilot in a container

OpsPilot itself (web app, agent, safety policy, runbooks) is one image, `ghcr.io/mehaktewari/opspilot`,
built from [`dashboard/Dockerfile`](dashboard/Dockerfile). It runs as a non-root user and keeps
everything it writes (database, the key that encrypts the GitHub token, its repository clones) in
`/data`, so put a volume there. Settings are environment variables, as in `.env.example`.

```bash
docker run -d --name opspilot -p 8080:8080 -v opspilot-data:/data --env-file .env ghcr.io/mehaktewari/opspilot:main
docker exec -it opspilot python dashboard/create_admin.py      # the first admin, before anyone signs up
```

Or build it yourself from the repository root: `docker build -f dashboard/Dockerfile -t opspilot .`
Behind an ingress or load balancer, set `COOKIE_SECURE=1`, `OPSPILOT_URL=https://…` and
`FORWARDED_ALLOW_IPS` to the proxy's address, so sign-in throttling sees real client addresses.
CI builds the image on every push, checks it runs as user 10001 with no `.env`, keys, databases or
tests inside, starts it, creates an incident through the API and waits for its health check.

## Container images

`.github/workflows/release.yml` builds and publishes each service, and OpsPilot itself, to GitHub
Container Registry:

| Trigger | Tags | Used by |
|---|---|---|
| push to `main` (service or OpsPilot code changed) | `main`, `sha-<commit>` | staging |
| git tag `v1.2.3` | `1.2.3`, `sha-<commit>` | prod |

Every image is **signed with cosign using GitHub's OIDC identity** (keyless: no signing keys to
store or leak), and ships with an **SBOM** and **SLSA build provenance**. The workflow verifies
its own signature before finishing. To verify an image yourself:

```bash
cosign verify ghcr.io/mehaktewari/opspilot-inventory:main \
  --certificate-identity-regexp '^https://github.com/mehaktewari/opspilot/.github/workflows/release.yml@' \
  --certificate-oidc-issuer https://token.actions.githubusercontent.com
```

### Slack approvals

New incidents are posted to a Slack channel with the diagnosis and **Approve** / **Reject** buttons;
once approved, **Run the fix** appears. A press counts as the OpsPilot account that Slack user linked
(with a one-time code from the **Account** page), so roles, the audit log and the OPA policy apply
exactly as on the web, and the message updates for everyone. Socket Mode needs nothing public, so it
works on a laptop. Setup takes about 5 minutes with a free workspace: [docs/slack.md](docs/slack.md).

![Account page with a Slack link code](docs/screenshots/slack-link.png)

### Sign in with Google

**Continue with Google** on the sign-in page (OpenID Connect with PKCE). Limit it to your company's
domains, name the admins by email, and connect Google to an existing account from the **Account**
page. `dashboard/create_admin.py` creates the admin account from the command line before anyone
signs up. Setup: [docs/google-signin.md](docs/google-signin.md).

### Connect GitHub

Admins connect a GitHub account on the **GitHub** page, pick the deploy repositories and say which
services each one deploys. An approved fix then becomes a **pull request** (default) or a **push**
to the default branch, chosen per repository. The token is stored encrypted and never put in a URL,
a command line or `.git/config`. Setup: [docs/github.md](docs/github.md).

![Connect GitHub](docs/screenshots/github.png)

## Security

`.github/workflows/security.yml` runs on every push, every PR, and weekly:

| Check | Tool | Fails the build on |
|---|---|---|
| Secrets in git history | Gitleaks | any leak |
| Python deps, Dockerfiles, secrets in files | Trivy (fs) | HIGH / CRITICAL with a fix available |
| Built container images | Trivy (image) | CRITICAL with a fix available |

Findings are uploaded as SARIF to the repo's **Security → Code scanning** tab. Accepted risks live in `.trivyignore`, each with a reason and an expiry date. Dependabot opens weekly PRs for Python packages, base images and GitHub Actions, and all actions are pinned to commit SHAs.

## Roadmap

- [x] Sample services + Docker Compose
- [x] CI: tests + Docker build/smoke test
- [x] Security scans: Gitleaks, Trivy, Dependabot, SHA-pinned actions
- [x] Kubernetes (kind) with restricted pod security + e2e in CI
- [x] Helm chart with dev / staging / prod values
- [x] Argo CD (GitOps) with auto-sync and self-heal for dev
- [x] Laptop-friendly local mode (8 GB): preflight check, slim Argo CD, 1 replica in dev
- [x] Signed images on GHCR (cosign keyless, SBOM, SLSA provenance)
- [x] Promotion: staging automatically after CI + signature checks, prod by hand and only what ran in staging
- [x] Prometheus + Grafana via Argo CD, dashboard, alert rules with unit tests
- [x] Alert routing (Alertmanager -> OpsPilot webhook) and logs (Loki + Alloy)
- [x] Incident agent: root cause vs side effects, suspect commit, proposed revert (rule-based, tested)
- [x] AI-written explanations on top of the agent's evidence (Gemini, Claude, OpenAI or Ollama), checked before they are shown
- [x] Dashboard + approval flow with audit log
- [x] Guarded write actions: approved reverts run only when an OPA policy allows them
- [x] RAG over runbooks, AI red-team tests in CI
- [x] Slack approvals: Approve / Reject / Run the fix buttons, linked accounts, Socket Mode or signed HTTP
- [x] Product website, and sign in with Google (OIDC + PKCE, company domains, admin emails)
- [x] Connect GitHub: pick repositories, fix by pull request or push, token encrypted
- [x] OpsPilot as a signed container image (non-root, data in a volume, health check)

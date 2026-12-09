"""OpsPilot web app.

Public:   /                      what OpsPilot is, with Sign in / Create account
          /login, /register      accounts (auth.py); POST /logout
Signed in: /app                  dashboard: summary, incidents (search and filters), recent activity
          /app/incidents/{id}    diagnosis, AI explanation, approve / reject, safety check, run the fix
          /app/audit             everything everyone did
          /app/users             admins: who can approve
          /app/account           your account; link Slack with a one-time code
API:      GET  /api/me, /api/incidents, /api/incidents/{id}
          POST /api/incidents                 {"scenario": "bad-deploy"} or a full incident JSON
          POST /api/incidents/{id}/decision   {"approve": true, "note": ""}
          POST /api/incidents/{id}/execute    run the approved fix (policy-checked)
          POST /api/incidents/{id}/explain    ask the configured AI
          POST /api/alertmanager              Alertmanager webhook (ALERTMANAGER_TOKEN)
          POST /api/slack/actions             Slack buttons, HTTP mode (signed with SLACK_SIGNING_SECRET)
  API calls use the signed-in session (with an X-CSRF-Token header for POSTs), or
  "Authorization: Bearer <OPSPILOT_API_TOKEN>" for scripts, which may only read and create incidents.

Roles: viewer reads; approver approves, rejects, runs fixes and asks the AI; admin also manages users.
Every action is recorded in the audit log under the signed-in username.
Slack (slack.py): new incidents are posted with Approve / Reject buttons; a press counts as the
OpsPilot user that Slack account is linked to, with that user's role.
"""
from __future__ import annotations

import dataclasses
import hmac
import json
import logging
import os
import re
import secrets
import sqlite3
import time
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import parse_qs
from urllib.parse import quote

from fastapi import FastAPI, Form, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.exceptions import HTTPException as StarletteHTTPException

from opspilot_agent import envfile, explain as ai, llm, runbooks
from opspilot_agent.analyzer import diagnose
from opspilot_agent.scenario import load as load_scenario, parse as parse_scenario

from . import alerts, auth, executor, github, google, secretbox, slack
from .alerts import AlertSettings
from .executor import Settings
from .store import Store

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[1]
SCENARIO_NAME = re.compile(r"^[a-z0-9][a-z0-9-]{0,63}$")
FORM_COOKIE = "opspilot_form"
RANK = {"viewer": 0, "approver": 1, "admin": 2}
SERVICE_USER = {"id": 0, "username": "api-token", "display_name": "API token", "role": "service", "csrf": ""}

VERDICT_LABEL = {
    "bad_deploy": "Bad deploy",
    "dependency_failure": "Upstream failure",
    "resource_pressure": "Restarts",
    "false_alarm": "False alarm",
    "unknown": "Unknown",
}
STATUSES = ("open", "approved", "fixed", "rejected", "closed")


class NeedLogin(Exception):
    def __init__(self, next_path: str):
        self.next_path = next_path


def create_app(store: Store | None = None, scenarios_dir: Path | None = None, seed: bool | None = None,
               settings: Settings | None = None, alert_settings: AlertSettings | None = None,
               llm_config: "llm.LLMConfig | None | str" = "env", api_token: str | None = "env",
               registration: str | None = None, slack_settings: "slack.SlackSettings | None | str" = "env",
               slack_transport=None, slack_sync: bool = False, slack_socket: bool = True,
               google_settings: "google.GoogleSettings | None | str" = "env", google_transport=None,
               github_settings: "github.GitHubSettings | None | str" = "env", github_transport=None) -> FastAPI:
    store = store or Store(os.environ.get("DASHBOARD_DB", "opspilot-dashboard.db"))
    settings = settings or Settings.from_env()
    alert_settings = alert_settings or AlertSettings.from_env()
    llm_error = None
    if llm_config == "env":
        try:
            llm_config = llm.from_env()
        except llm.LLMError as e:      # misconfigured: keep running, show why on the page
            llm_config, llm_error = None, str(e)
    if api_token == "env":
        api_token = os.environ.get("OPSPILOT_API_TOKEN") or None
    registration = (registration or os.environ.get("OPSPILOT_REGISTRATION") or "open").lower()
    throttle = auth.LoginThrottle()
    scenarios_dir = scenarios_dir or Path(os.environ.get("SCENARIOS_DIR", REPO / "agent" / "scenarios"))
    google_error = None
    if google_settings == "env":
        try:
            google_settings = google.GoogleSettings.from_env()
        except google.GoogleConfigError as e:     # misconfigured: password sign-in still works, say why
            google_settings, google_error = None, str(e)
    google_status = ("on" + (f" (only {', '.join(google_settings.allowed_domains)})" if google_settings.allowed_domains else "")
                     if google_settings else f"off ({google_error})" if google_error
                     else "off (set GOOGLE_CLIENT_ID and GOOGLE_CLIENT_SECRET)")
    github_error = None
    if github_settings == "env":
        try:
            github_settings = github.GitHubSettings.from_env()
        except github.GitHubConfigError as e:
            github_settings, github_error = None, str(e)
    github_status = ("on" if github_settings else f"off ({github_error})" if github_error
                     else "off (set GITHUB_CLIENT_ID and GITHUB_CLIENT_SECRET)")
    box = secretbox.SecretBox.for_store(store.path) if github_settings else None
    slack_error = None
    if slack_settings == "env":
        try:
            slack_settings = slack.SlackSettings.from_env()
        except slack.SlackConfigError as e:      # misconfigured: keep running without Slack, say why
            slack_settings, slack_error = None, str(e)
    slack_settings = slack_settings if slack_settings and slack_settings.enabled else None
    notifier = bridge = None
    if slack_settings:
        notifier = slack.Notifier(slack_settings, store, slack.SlackClient(slack_settings, slack_transport),
                                  sync=slack_sync)
    slack_status = (f"on (channel {slack_settings.channel}; buttons: {slack_settings.mode})" if slack_settings
                    else f"off ({slack_error})" if slack_error else "off (set SLACK_BOT_TOKEN and SLACK_CHANNEL)")

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        socket = None
        if bridge and slack_settings.app_token and slack_socket:
            try:
                socket = await run_in_threadpool(slack.start_socket_mode, slack_settings, bridge)
            except Exception as e:  # noqa: BLE001 (a bad token must not stop the web app)
                logging.getLogger("uvicorn.error").error("Slack Socket Mode did not connect: %s", e)
        yield
        if socket:
            socket.close()

    app = FastAPI(title="OpsPilot", docs_url="/api/docs", redoc_url=None, lifespan=lifespan)
    app.state.slack_status = slack_status
    app.state.google_status = google_status
    app.state.github_status = github_status
    app.state.store = store
    app.state.settings = settings
    app.mount("/static", StaticFiles(directory=HERE / "static"), name="static")
    templates = Jinja2Templates(directory=HERE / "templates")
    templates.env.globals["verdict_label"] = VERDICT_LABEL
    templates.env.globals["ai"] = {"label": llm_config.label if llm_config else None, "error": llm_error}
    app.state.ai_status = (f"on ({llm_config.label}, timeout {llm_config.timeout:g}s)" if llm_config
                           else f"off ({llm_error})" if llm_error else "off (set LLM_PROVIDER in .env)")
    templates.env.filters["ago"] = _ago
    templates.env.filters["when"] = lambda t: time.strftime("%d %b %H:%M:%S", time.localtime(t))
    templates.env.globals["statuses"] = STATUSES
    templates.env.globals["can"] = lambda user, role: bool(user) and RANK.get(user["role"], -1) >= RANK[role]

    # ---------- who is asking ----------
    def session_user(request: Request) -> dict | None:
        token = request.cookies.get(auth.COOKIE)
        return store.session(auth.token_hash(token)) if token else None

    def page_user(request: Request, role: str = "viewer") -> dict:
        u = session_user(request)
        if not u:
            raise NeedLogin(request.url.path)
        if RANK[u["role"]] < RANK[role]:
            raise HTTPException(403, f"Your role is {u['role']}. This needs {role}: ask an admin on the Users page.")
        return u

    def form_user(request: Request, csrf: str, role: str) -> dict:
        u = page_user(request, role)
        if not auth.same(u["csrf"], csrf):
            raise HTTPException(403, "This form has expired. Reload the page and try again.")
        return u

    def api_user(request: Request, role: str = "viewer", write: bool = False, service_ok: bool = False) -> dict:
        sent = request.headers.get("authorization", "")
        if api_token and sent.startswith("Bearer ") and hmac.compare_digest(sent[7:].encode(), api_token.encode()):
            if service_ok:
                return SERVICE_USER
            raise HTTPException(403, "the API token can only read and create incidents; people approve")
        u = session_user(request)
        if not u:
            raise HTTPException(401, "sign in, or send Authorization: Bearer <OPSPILOT_API_TOKEN>")
        if write and not auth.same(u["csrf"], request.headers.get("x-csrf-token")):
            raise HTTPException(403, "missing or wrong X-CSRF-Token header")
        if RANK[u["role"]] < RANK[role]:
            raise HTTPException(403, f"needs the {role} role")
        return u

    def render(request: Request, name: str, ctx: dict, status: int = 200, user: dict | None = None):
        return templates.TemplateResponse(request, name, {"user": user, "google_on": bool(google_settings), **ctx},
                                          status_code=status)

    def form_token(request: Request) -> str:
        return request.cookies.get(FORM_COOKIE) or secrets.token_urlsafe(24)

    def with_form_cookie(resp, token: str, request: Request):
        resp.set_cookie(FORM_COOKIE, token, httponly=True, samesite="lax", secure=secure(request), max_age=3600)
        return resp

    def secure(request: Request) -> bool:
        return request.url.scheme == "https" or os.environ.get("COOKIE_SECURE") == "1"

    def safe_next(path: str | None) -> str:
        return path if path and path.startswith("/app") and "//" not in path and "\\" not in path else "/app"

    @app.exception_handler(NeedLogin)
    async def need_login(request: Request, exc: NeedLogin):
        return RedirectResponse(f"/login?next={quote(exc.next_path)}", status_code=303)

    @app.exception_handler(StarletteHTTPException)
    async def http_error(request: Request, exc: StarletteHTTPException):
        if request.url.path.startswith(("/api", "/healthz", "/static")):
            return JSONResponse({"detail": exc.detail}, status_code=exc.status_code, headers=exc.headers)
        return render(request, "error.html", {"code": exc.status_code, "message": exc.detail},
                      exc.status_code, session_user(request))

    @app.middleware("http")
    async def security_headers(request: Request, call_next):
        resp = await call_next(request)
        resp.headers.setdefault("Content-Security-Policy",
                                "default-src 'self'; img-src 'self' data:; style-src 'self' 'unsafe-inline'; "
                                "script-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'")
        resp.headers.setdefault("X-Content-Type-Options", "nosniff")
        resp.headers.setdefault("Referrer-Policy", "same-origin")
        resp.headers.setdefault("X-Frame-Options", "DENY")
        if request.url.path.startswith(("/app", "/login", "/register", "/api")):
            resp.headers.setdefault("Cache-Control", "no-store")
        return resp

    def add_from_scenario(name: str) -> int:
        if not SCENARIO_NAME.match(name):
            raise HTTPException(400, "scenario must be a plain name like 'bad-deploy'")
        path = scenarios_dir / f"{name}.json"
        if not path.is_file():
            raise HTTPException(404, f"no scenario named {name}")
        incident, _ = load_scenario(path)
        return store.add_incident(incident, diagnose(incident), f"scenario:{name}")

    if seed if seed is not None else os.environ.get("SEED_SCENARIOS") == "1":
        if not store.list():
            for p in sorted(scenarios_dir.glob("*.json")):
                add_from_scenario(p.stem)

    def get_or_404(iid: int) -> dict:
        inc = store.get(iid)
        if not inc:
            raise HTTPException(404, "incident not found")
        return inc

    def decide(iid: int, user: dict, note: str, approve: bool) -> dict:
        get_or_404(iid)
        note = note.strip()
        if len(note) > 500:
            raise HTTPException(400, "Note: at most 500 characters.")
        try:
            out = store.decide(iid, user["username"], approve, note)
        except ValueError:
            raise HTTPException(409, "this incident is not open (already decided, or nothing to approve)")
        changed(iid)
        return out

    def changed(iid: int) -> None:
        if notifier:
            notifier.changed(iid)

    def created(iid: int) -> None:
        if notifier:
            notifier.new(iid)

    def execute(iid: int, user: dict) -> tuple[int, dict]:
        try:
            return run_fix(iid, user)
        finally:
            changed(iid)

    def run_fix(iid: int, user: dict) -> tuple[int, dict]:
        inc = get_or_404(iid)
        requested_by = user["username"]
        target = fix_settings(inc, live=True)
        out = executor.run(inc, store.approver(iid), requested_by, target)
        who = f"requested by {requested_by}"
        if out.ran:
            note = f"{who}: reverted {inc['diagnosis']['action']['target']} as {out.revert_commit}"
            if out.pr_url:
                note += f" on branch {out.branch} and opened a pull request: {out.pr_url}"
            elif out.pushed:
                note += f" and pushed to {target.label}" if target.label else " and pushed"
            note = "; ".join([note, *out.notes])
            try:
                store.mark_fixed(iid, "opspilot-executor", note)
            except ValueError:
                store.record(iid, "opspilot-executor", "failed", f"{note}; but the incident was no longer approved")
                return 409, _result(out, store.get(iid))
            return 200, _result(out, store.get(iid))
        if not out.decision.allow:
            store.record(iid, "opspilot-executor", "blocked", f"{who}: " + "; ".join(out.decision.reasons))
            return 403, _result(out, store.get(iid))
        store.record(iid, "opspilot-executor", "failed", f"{who}: " + "; ".join(out.notes))
        return 500, _result(out, store.get(iid))

    # ---------- GitHub repositories (github.py) ----------
    def gh_token() -> str | None:
        conn = store.github()
        return box.open(conn["token_sealed"]) if (conn and box) else None

    def gh_api(token: str | None = None) -> github.GitHubAPI:
        token = token or gh_token()
        if not (github_settings and token):
            raise github.GitHubError("GitHub is not connected. An admin can connect it on the GitHub page.")
        return github.GitHubAPI(github_settings, token, github_transport)

    def repo_for(service: str | None) -> dict | None:
        """The connected repository that deploys this service (or the only one, if it lists none)."""
        repos = store.repos()
        hit = next((r for r in repos if service and service in r["services"]), None)
        if not hit and len(repos) == 1 and not repos[0]["services"]:
            hit = repos[0]
        return hit

    def sync_repo(r: dict, token: str) -> None:
        try:
            github.sync(github_settings, r["full_name"], r["default_branch"], token)
        except github.GitHubError as e:
            store.repo_synced(r["full_name"], str(e))
            raise
        store.repo_synced(r["full_name"], None)

    def fix_settings(inc: dict, live: bool) -> executor.Settings:
        """Where this incident's fix goes: a connected GitHub repository, or OPSPILOT_REPO."""
        d = inc["diagnosis"]
        r = repo_for(d.get("root_cause_service") or inc.get("service")) if github_settings else None
        if not r:
            return settings
        token = gh_token()
        full = r["full_name"]
        return executor.Settings(
            repo=github.clone_dir(github_settings, full) if token else None, push=False,
            policy_file=settings.policy_file, mode=r["fix_mode"], env=github.git_env(token) if token else None,
            branch=r["default_branch"], label=full,
            prepare=(lambda: sync_repo(r, token)) if (live and token) else None,
            open_pr=(lambda head, base, title, body: gh_api(token).open_pr(full, head, base, title, body))
            if token else None)

    def github_page(request: Request, user: dict, errors: list | None = None, q: str = "", status: int = 200):
        conn, available, problem = store.github(), [], None
        if conn and github_settings:
            try:
                have = {r["full_name"] for r in store.repos()}
                available = [r for r in gh_api().repos() if r["full_name"] not in have
                             and q.lower() in r["full_name"].lower()][:50]
            except github.GitHubError as e:
                problem = str(e)
        return render(request, "app_github.html", {
            "page": "github", "conn": conn, "repos": store.repos(), "available": available, "q": q,
            "problem": problem, "errors": errors, "github_on": bool(github_settings), "github_status": github_status,
            "callback": github_settings.redirect_uri if github_settings else None}, status, user=user)

    @app.get("/app/github", response_class=HTMLResponse)
    def github_home(request: Request, q: str = ""):
        return github_page(request, page_user(request, "admin"), q=q[:100])

    @app.post("/app/github/connect")
    def github_connect(request: Request, csrf: str = Form("")):
        user = form_user(request, csrf, "admin")
        if not github_settings:
            raise HTTPException(404, "GitHub is not set up on this OpsPilot (see docs/github.md).")
        flow = google.new_flow()
        store.save_oauth_state(google.state_hash(flow["state"]), "github", flow["verifier"], "/app/github",
                               user["id"], google.STATE_TTL)
        resp = RedirectResponse(github.login_url(github_settings, flow), status_code=303)
        resp.set_cookie(github.COOKIE, flow["state"], httponly=True, samesite="lax", secure=secure(request),
                        max_age=google.STATE_TTL, path="/auth/github")
        return resp

    @app.get(github.CALLBACK)
    def github_callback(request: Request, state: str = "", code: str = "", error: str = ""):
        if not github_settings:
            raise HTTPException(404, "GitHub is not set up on this OpsPilot.")
        user = page_user(request, "admin")

        def fail(msg: str, status: int = 400):
            resp = github_page(request, user, errors=[msg], status=status)
            resp.delete_cookie(github.COOKIE, path="/auth/github")
            return resp
        if not (state and auth.same(request.cookies.get(github.COOKIE), state)):
            return fail("This connection was started in another browser or has expired. Try again.")
        saved = store.take_oauth_state(google.state_hash(state))
        if not saved or saved["nonce"] != "github":
            return fail("This connection has expired or was already used. Try again.")
        if saved["link_user_id"] != user["id"]:
            return fail("This connection was started by someone else. Press Connect GitHub again.")
        if error:
            return fail("GitHub connection was cancelled." if error == "access_denied" else "GitHub said no. Try again.")
        if not code or len(code) > 512:
            return fail("GitHub did not send a code. Try again.")
        try:
            got = github.exchange(github_settings, code, saved["verifier"], github_transport)
            me = gh_api(got["token"]).me()
        except github.GitHubError as e:
            return fail(str(e))
        store.set_github(me["login"], box.seal(got["token"]), got["scopes"], user["username"])
        logging.getLogger("uvicorn.error").info("GitHub connected as %s by %s", me["login"], user["username"])
        resp = RedirectResponse("/app/github", status_code=303)
        resp.delete_cookie(github.COOKIE, path="/auth/github")
        return resp

    @app.post("/app/github/disconnect")
    def github_disconnect(request: Request, csrf: str = Form("")):
        user = form_user(request, csrf, "admin")
        token = gh_token()
        if token and github_settings:
            github.GitHubAPI(github_settings, token, github_transport).revoke()
        store.clear_github()
        logging.getLogger("uvicorn.error").info("GitHub disconnected by %s", user["username"])
        return RedirectResponse("/app/github", status_code=303)

    def repo_form(request: Request, csrf: str, full_name: str) -> tuple[dict, dict]:
        user = form_user(request, csrf, "admin")
        r = store.repo(full_name)
        if not r:
            raise HTTPException(404, "That repository is not connected.")
        return user, r

    @app.post("/app/github/repos/add")
    async def github_add(request: Request, csrf: str = Form(""), full_name: str = Form("")):
        user = form_user(request, csrf, "admin")
        if not github.REPO_NAME.match(full_name):
            return github_page(request, user, errors=["That is not a repository name like owner/name."], status=400)
        token = gh_token()
        try:
            info = await run_in_threadpool(gh_api(token).repo, full_name)
            if not info["can_push"]:
                raise github.GitHubError(f"The connected GitHub account cannot push to {full_name}.")
            store.add_repo(info["full_name"], info["default_branch"], info["private"], user["username"])
            await run_in_threadpool(sync_repo, store.repo(info["full_name"]), token)
        except github.GitHubError as e:
            return github_page(request, user, errors=[str(e)], status=400)
        return RedirectResponse("/app/github", status_code=303)

    @app.post("/app/github/repos/save")
    def github_save(request: Request, csrf: str = Form(""), full_name: str = Form(""),
                    fix_mode: str = Form("pr"), services: str = Form("")):
        user, r = repo_form(request, csrf, full_name)
        try:
            if fix_mode not in github.MODES:
                raise ValueError("pick pull request or push")
            store.update_repo(r["full_name"], fix_mode, github.parse_services(services))
        except ValueError as e:
            return github_page(request, user, errors=[f"{r['full_name']}: {e}."], status=400)
        return RedirectResponse("/app/github", status_code=303)

    @app.post("/app/github/repos/sync")
    async def github_sync(request: Request, csrf: str = Form(""), full_name: str = Form("")):
        user, r = repo_form(request, csrf, full_name)
        try:
            await run_in_threadpool(sync_repo, r, gh_api().token)
        except github.GitHubError as e:
            return github_page(request, user, errors=[f"{r['full_name']}: {e}"], status=400)
        return RedirectResponse("/app/github", status_code=303)

    @app.post("/app/github/repos/remove")
    def github_remove(request: Request, csrf: str = Form(""), full_name: str = Form("")):
        user, r = repo_form(request, csrf, full_name)
        store.remove_repo(r["full_name"])
        if github_settings:
            try:
                github.remove_tree(github.clone_dir(github_settings, r["full_name"]))
            except OSError as e:     # the repository is removed from OpsPilot either way; say what is left
                return github_page(request, user, errors=[f"Removed {r['full_name']}, but could not delete OpsPilot's "
                                                          f"copy of it: {e.strerror or e}. Delete it by hand."], status=500)
        return RedirectResponse("/app/github", status_code=303)

    if notifier:
        bridge = slack.Bridge(slack_settings, store, notifier, decide, execute, auth.LoginThrottle())

    def incident_context(iid: int) -> dict:
        inc = get_or_404(iid)
        safety = None
        if inc["status"] == "approved" and inc["diagnosis"]["action"]["kind"] == "git_revert":
            target = fix_settings(inc, live=False)
            decision, data = executor.check(inc, store.approver(iid), target)
            safety = {"allow": decision.allow, "reasons": decision.reasons, "commit": data["commit"],
                      "repo": target.label or (str(target.repo) if target.repo else None),
                      "push": target.push or target.mode == "push", "mode": target.mode}
        return {"inc": inc, "audit": store.audit(iid), "safety": safety, "explanation": store.explanation(iid)}

    def run_explain(iid: int, user: dict) -> dict:
        inc = get_or_404(iid)
        if llm_config is None:
            raise HTTPException(409, llm_error or "AI explanations are off: set LLM_PROVIDER and its key in .env")
        last = store.explanation(iid)
        if last and time.time() - last["at"] < 20:
            raise HTTPException(429, "Just explained. Wait a few seconds before asking again.")
        chunks = runbooks.for_incident(inc["diagnosis"], inc["alert_name"], REPO / "docs" / "runbooks")
        e = ai.explain(inc["diagnosis"], inc["alert_name"], inc["service"], llm_config, chunks=chunks)
        store.add_explanation(iid, e.provider, e.ok, e.text, e.issues, e.sources)
        return store.explanation(iid)

    # ---------- public pages ----------
    @app.get("/", response_class=HTMLResponse)
    def landing(request: Request):
        return render(request, "landing.html", {"page": "landing"}, user=session_user(request))

    @app.get("/healthz")
    def healthz():
        return {"status": "ok"}

    @app.get("/login", response_class=HTMLResponse)
    def login_page(request: Request, next: str | None = None):
        if session_user(request):
            return RedirectResponse(safe_next(next), status_code=303)
        tok = form_token(request)
        resp = render(request, "auth.html", {"mode": "login", "form": tok, "next": safe_next(next),
                                             "first": store.user_count() == 0})
        return with_form_cookie(resp, tok, request)

    @app.post("/login")
    def login(request: Request, username: str = Form(""), password: str = Form(""),
              form: str = Form(""), next: str = Form("/app")):
        username = username.strip().lower()
        keys = (f"user:{username}", f"ip:{request.client.host if request.client else '?'}")
        ctx = {"mode": "login", "form": form, "next": safe_next(next), "username": username,
               "first": store.user_count() == 0}
        if not auth.same(request.cookies.get(FORM_COOKIE), form):
            return render(request, "auth.html", {**ctx, "errors": ["This form has expired. Try again."],
                                                 "form": form_token(request)}, 400)
        wait = throttle.blocked(*keys)
        if wait:
            return render(request, "auth.html", {**ctx, "errors": [
                f"Too many failed sign-ins. Try again in {int(wait) + 1} seconds."]}, 429)
        found = store.password_hash(username)
        if not auth.check_login(password, found[1] if found else None):
            throttle.failed(*keys)
            return render(request, "auth.html", {**ctx, "errors": ["Wrong username or password."]}, 400)
        throttle.succeeded(*keys)
        return start_session(request, found[0], safe_next(next))

    def start_session(request: Request, uid: int, to: str):
        token, csrf = auth.new_token(), auth.new_token()
        store.create_session(uid, auth.token_hash(token), csrf, auth.SESSION_SECONDS)
        resp = RedirectResponse(to, status_code=303)
        resp.set_cookie(auth.COOKIE, token, httponly=True, samesite="lax", secure=secure(request),
                        max_age=auth.SESSION_SECONDS, path="/")
        resp.delete_cookie(FORM_COOKIE)
        return resp

    def registration_open() -> bool:
        return registration != "closed" or store.user_count() == 0

    # ---------- Sign in with Google (google.py) ----------
    def google_start(request: Request, next_path: str, link_uid: int | None):
        flow = google.new_flow()
        store.save_oauth_state(google.state_hash(flow["state"]), flow["nonce"], flow["verifier"],
                               next_path, link_uid, google.STATE_TTL)
        resp = RedirectResponse(google.login_url(google_settings, flow), status_code=303)
        resp.set_cookie(google.COOKIE, flow["state"], httponly=True, samesite="lax", secure=secure(request),
                        max_age=google.STATE_TTL, path="/auth/google")
        return resp

    def google_failed(request: Request, message: str, status: int = 400):
        user = session_user(request)
        if user:
            resp = account(request, user, errors=[message], status=status)
        else:
            tok = form_token(request)
            resp = with_form_cookie(render(request, "auth.html", {
                "mode": "login", "form": tok, "next": "/app", "first": store.user_count() == 0,
                "errors": [message]}, status), tok, request)
        resp.delete_cookie(google.COOKIE, path="/auth/google")
        return resp

    def may_join(person: dict) -> bool:
        return (registration_open() or person["email"] in google_settings.admin_emails
                or bool(google_settings.allowed_domains and person["domain"] in google_settings.allowed_domains))

    @app.get("/auth/google")
    def google_login(request: Request, next: str | None = None):
        if not google_settings:
            raise HTTPException(404, "Google sign-in is not set up on this OpsPilot.")
        if session_user(request):
            return RedirectResponse(safe_next(next), status_code=303)
        return google_start(request, safe_next(next), None)

    @app.post("/app/account/google/link")
    def google_link(request: Request, csrf: str = Form("")):
        user = form_user(request, csrf, "viewer")
        if not google_settings:
            raise HTTPException(404, "Google sign-in is not set up on this OpsPilot.")
        return google_start(request, "/app/account", user["id"])

    @app.post("/app/account/google/unlink")
    def google_unlink(request: Request, csrf: str = Form("")):
        user = form_user(request, csrf, "viewer")
        try:
            store.unlink_google(user["id"])
        except ValueError:
            return account(request, user, errors=["Your account has no password, so Google is your only way in. "
                                                  "It stays connected."], status=409)
        return RedirectResponse("/app/account", status_code=303)

    @app.get(google.CALLBACK)
    def google_callback(request: Request, state: str = "", code: str = "", error: str = ""):
        if not google_settings:
            raise HTTPException(404, "Google sign-in is not set up on this OpsPilot.")
        cookie = request.cookies.get(google.COOKIE)
        if not (state and auth.same(cookie, state)):
            return google_failed(request, "This sign-in was started in another browser or has expired. Try again.")
        saved = store.take_oauth_state(google.state_hash(state))
        if not saved:
            return google_failed(request, "This sign-in has expired or was already used. Try again.")
        if error:
            return google_failed(request, "Google sign-in was cancelled." if error == "access_denied"
                                 else "Google could not sign you in. Try again.")
        if not code or len(code) > 2048:
            return google_failed(request, "Google did not send a sign-in code. Try again.")
        try:
            claims = google.exchange(google_settings, code, saved["verifier"], google_transport)
            person = google.check(google_settings, claims, saved["nonce"])
        except google.GoogleError as e:
            return google_failed(request, str(e))

        if saved["link_user_id"]:                       # connecting Google to the signed-in account
            me = session_user(request)
            if not me or me["id"] != saved["link_user_id"]:
                return google_failed(request, "Sign in again, then connect Google from your Account page.")
            try:
                store.link_google(me["id"], person["sub"], person["email"])
            except ValueError:
                return google_failed(request, "That Google account is already connected to another OpsPilot account.", 409)
            resp = RedirectResponse("/app/account", status_code=303)
            resp.delete_cookie(google.COOKIE, path="/auth/google")
            return resp

        user = store.user_by_google(person["sub"])
        if not user:
            if not may_join(person):
                return google_failed(request, "There is no OpsPilot account for this Google account, and new sign-ups "
                                              "are closed. Ask an admin to let you in.", 403)
            role = "admin" if person["email"] in google_settings.admin_emails else None
            name = google.username_from(person["email"], store.username_taken, auth.RESERVED)
            try:
                user = store.create_user(name, person["name"], "!", role=role, email=person["email"],
                                         google_sub=person["sub"])
            except ValueError:                            # two first sign-ins at the same moment
                user = store.user_by_google(person["sub"])
                if not user:
                    return google_failed(request, "Could not create your account. Try again.", 409)
        resp = start_session(request, user["id"], saved["next_path"])
        resp.delete_cookie(google.COOKIE, path="/auth/google")
        return resp

    @app.get("/register", response_class=HTMLResponse)
    def register_page(request: Request):
        if session_user(request):
            return RedirectResponse("/app", status_code=303)
        tok = form_token(request)
        resp = render(request, "auth.html", {"mode": "register", "form": tok, "open": registration_open(),
                                             "first": store.user_count() == 0})
        return with_form_cookie(resp, tok, request)

    @app.post("/register")
    def register(request: Request, username: str = Form(""), display_name: str = Form(""),
                 password: str = Form(""), confirm: str = Form(""), form: str = Form("")):
        username = username.strip().lower()
        ctx = {"mode": "register", "form": form, "open": registration_open(), "username": username,
               "display_name": display_name, "first": store.user_count() == 0}
        if not auth.same(request.cookies.get(FORM_COOKIE), form):
            return render(request, "auth.html", {**ctx, "errors": ["This form has expired. Try again."],
                                                 "form": form_token(request)}, 400)
        if not registration_open():
            return render(request, "auth.html", {**ctx, "errors": ["New accounts are closed. Ask an admin."]}, 403)
        errors = auth.validate_new_account(username, display_name, password, confirm)
        if not errors:
            try:
                user = store.create_user(username, display_name, auth.hash_password(password))
            except ValueError:
                errors = ["That username is taken."]
        if errors:
            return render(request, "auth.html", {**ctx, "errors": errors}, 400)
        return start_session(request, user["id"], "/app")

    @app.post("/logout")
    def logout(request: Request, csrf: str = Form("")):
        u = session_user(request)
        if u and auth.same(u["csrf"], csrf):
            store.delete_session(auth.token_hash(request.cookies[auth.COOKIE]))
        resp = RedirectResponse("/", status_code=303)
        resp.delete_cookie(auth.COOKIE, path="/")
        return resp

    # ---------- the app (signed in) ----------
    @app.get("/app", response_class=HTMLResponse)
    def home(request: Request, q: str = "", status: str = "", verdict: str = ""):
        user = page_user(request)
        everything = store.list()
        counts = {s: sum(1 for i in everything if i["status"] == s) for s in STATUSES}
        verdicts = {v: sum(1 for i in everything if i["diagnosis"]["verdict"] == v) for v in VERDICT_LABEL}
        needle = q.strip().lower()
        shown = [i for i in everything
                 if (not status or i["status"] == status)
                 and (not verdict or i["diagnosis"]["verdict"] == verdict)
                 and (not needle or needle in " ".join([str(i["id"]), i["alert_name"], i["service"],
                                                         i["diagnosis"].get("root_cause_service") or "",
                                                         i["diagnosis"].get("suspect_commit") or ""]).lower())]
        waiting = [i for i in everything if i["status"] == "open"][:5]
        return render(request, "app_home.html", {
            "page": "home", "incidents": shown, "total": len(everything), "counts": counts,
            "verdicts": verdicts, "waiting": waiting, "activity": store.recent_audit(8),
            "q": q, "status": status, "verdict": verdict}, user=user)

    @app.get("/app/incidents/{iid}", response_class=HTMLResponse)
    def incident_page(request: Request, iid: int):
        user = page_user(request)
        return render(request, "app_incident.html", {"page": "home", **incident_context(iid)}, user=user)

    @app.get("/incidents/{iid}")
    def old_incident_link(iid: int):
        return RedirectResponse(f"/app/incidents/{iid}", status_code=301)

    @app.post("/app/incidents/{iid}/approve")
    def approve_form(request: Request, iid: int, note: str = Form(""), csrf: str = Form("")):
        decide(iid, form_user(request, csrf, "approver"), note, True)
        return RedirectResponse(f"/app/incidents/{iid}", status_code=303)

    @app.post("/app/incidents/{iid}/reject")
    def reject_form(request: Request, iid: int, note: str = Form(""), csrf: str = Form("")):
        decide(iid, form_user(request, csrf, "approver"), note, False)
        return RedirectResponse(f"/app/incidents/{iid}", status_code=303)

    @app.post("/app/incidents/{iid}/execute")
    def execute_form(request: Request, iid: int, csrf: str = Form("")):
        execute(iid, form_user(request, csrf, "approver"))
        return RedirectResponse(f"/app/incidents/{iid}", status_code=303)

    @app.post("/app/incidents/{iid}/explain")
    def explain_form(request: Request, iid: int, csrf: str = Form("")):
        run_explain(iid, form_user(request, csrf, "approver"))
        return RedirectResponse(f"/app/incidents/{iid}", status_code=303)

    @app.get("/app/audit", response_class=HTMLResponse)
    def audit_page(request: Request):
        user = page_user(request)
        return render(request, "app_audit.html", {"page": "audit", "rows": store.recent_audit(200)}, user=user)

    @app.get("/app/users", response_class=HTMLResponse)
    def users_page(request: Request):
        user = page_user(request, "admin")
        return render(request, "app_users.html", {"page": "users", "people": store.users(),
                                                  "registration": registration, "slack_status": slack_status,
                                                  "google_status": google_status,
                                                  "slack_error": notifier.last_error if notifier else None},
                      user=user)

    @app.post("/app/users/{uid}/slack/unlink")
    def admin_unlink_slack(request: Request, uid: int, csrf: str = Form("")):
        form_user(request, csrf, "admin")
        if not store.user(uid):
            raise HTTPException(404, "No such user.")
        store.unlink_slack(uid)
        return RedirectResponse("/app/users", status_code=303)

    def account(request: Request, user: dict, code: str | None = None, errors: list | None = None, status: int = 200):
        me = store.user(user["id"])
        return render(request, "app_account.html", {"page": "account", "me": me, "code": code, "errors": errors,
                                                    "google_status": google_status,
                                                    "slack_on": bool(slack_settings),
                                                    "slack_status": slack_status,
                                                    "code_minutes": slack.CODE_TTL // 60}, status, user=user)

    @app.get("/app/account", response_class=HTMLResponse)
    def account_page(request: Request):
        return account(request, page_user(request))

    @app.post("/app/account/slack-code", response_class=HTMLResponse)
    def slack_code(request: Request, csrf: str = Form("")):
        user = form_user(request, csrf, "viewer")
        if not slack_settings:
            raise HTTPException(409, "Slack is not set up on this OpsPilot (see docs/slack.md).")
        if store.user(user["id"])["slack_id"]:
            raise HTTPException(409, "Your Slack account is already linked. Unlink it first to link another.")
        code = slack.new_code()
        store.new_slack_code(user["id"], slack.code_hash(code), slack.CODE_TTL)
        return account(request, user, code)   # shown once, never put in a URL

    @app.post("/app/account/slack/unlink")
    def unlink_slack(request: Request, csrf: str = Form("")):
        user = form_user(request, csrf, "viewer")
        store.unlink_slack(user["id"])
        return RedirectResponse("/app/account", status_code=303)

    @app.post("/app/users/{uid}/role")
    def set_role(request: Request, uid: int, role: str = Form(""), csrf: str = Form("")):
        form_user(request, csrf, "admin")
        try:
            store.set_role(uid, role)
        except LookupError:
            raise HTTPException(404, "No such user.")
        except ValueError as e:
            raise HTTPException(409, f"Not changed: {e}.")
        return RedirectResponse("/app/users", status_code=303)

    # ---------- API ----------
    @app.get("/api/me")
    def api_me(request: Request):
        u = api_user(request, service_ok=True)
        return {k: u[k] for k in ("username", "display_name", "role")}

    @app.get("/api/incidents")
    def api_list(request: Request):
        api_user(request, service_ok=True)
        return store.list()

    @app.get("/api/incidents/{iid}")
    def api_get(request: Request, iid: int):
        api_user(request, service_ok=True)
        return {**get_or_404(iid), "audit": store.audit(iid), "explanation": store.explanation(iid)}

    @app.post("/api/incidents", status_code=201)
    async def api_create(request: Request):
        api_user(request, "approver", write=True, service_ok=True)
        body = await request.json()
        if isinstance(body, dict) and set(body) == {"scenario"}:
            iid = add_from_scenario(str(body["scenario"]))
            created(iid)
        else:
            try:
                incident, _ = parse_scenario(body)
            except (KeyError, TypeError, ValueError) as e:
                raise HTTPException(400, f"invalid incident: {e}")
            iid = store.add_incident(incident, diagnose(incident), "api")
        created(iid)
        return {"id": iid, **store.get(iid)}

    @app.post("/api/incidents/{iid}/decision")
    async def api_decide(request: Request, iid: int):
        user = api_user(request, "approver", write=True)
        body = await request.json()
        out = decide(iid, user, str(body.get("note", "")), bool(body.get("approve")))
        return {**out, "audit": store.audit(iid)}

    @app.post("/api/incidents/{iid}/explain")
    async def api_explain(request: Request, iid: int):
        user = api_user(request, "approver", write=True)
        return await run_in_threadpool(run_explain, iid, user)

    @app.post("/api/incidents/{iid}/execute")
    async def api_execute(request: Request, iid: int):
        user = api_user(request, "approver", write=True)
        code, result = await run_in_threadpool(execute, iid, user)
        return JSONResponse(result, status_code=code)

    @app.post("/api/alertmanager")
    async def alertmanager(request: Request):
        if alert_settings.token:
            sent = request.headers.get("authorization", "")
            if not hmac.compare_digest(sent.encode(), f"Bearer {alert_settings.token}".encode()):
                raise HTTPException(401, "missing or wrong bearer token")
        try:
            items = alerts.parse(await request.json())
        except (ValueError, alerts.BadPayload) as e:
            raise HTTPException(400, str(e))
        return await run_in_threadpool(handle_alerts, items)

    def handle_alerts(items: list[dict]) -> dict:
        out = {"created": [], "duplicates": 0, "resolved": 0, "ignored": 0}
        for a in items:
            k, service = alerts.key(a), alerts.service_of(a)
            existing = store.by_alert_key(k)
            if a["status"] == "resolved":
                if existing and not any(x["action"] == "resolved" for x in store.audit(existing["id"])):
                    store.record(existing["id"], "alertmanager", "resolved", "the alert stopped firing")
                    changed(existing["id"])
                    out["resolved"] += 1
                continue
            if existing:
                out["duplicates"] += 1
                continue
            if not service:
                out["ignored"] += 1
                continue
            mapped = repo_for(alerts.service_of(a)) if github_settings else None
            clone = github.clone_dir(github_settings, mapped["full_name"]) if mapped else None
            use = dataclasses.replace(alert_settings, repo=clone) if clone and (clone / ".git").is_dir() else alert_settings
            incident, diagnosis = alerts.build(a, use)
            try:
                iid = store.add_incident(incident, diagnosis, "alertmanager", alert_key=k)
            except sqlite3.IntegrityError:   # the same alert arrived twice at the same moment
                out["duplicates"] += 1
                continue
            out["created"].append(iid)
            created(iid)
        return out

    @app.post("/api/slack/actions")
    async def slack_actions(request: Request):
        """Slack's Interactivity Request URL (HTTP mode). Every request must be signed and recent."""
        if not (bridge and slack_settings.signing_secret):
            raise HTTPException(404, "Slack HTTP mode is off (set SLACK_SIGNING_SECRET)")
        body = await request.body()
        if len(body) > slack.MAX_BODY or not slack.verify_signature(
                slack_settings.signing_secret, request.headers.get("x-slack-request-timestamp"),
                request.headers.get("x-slack-signature"), body):
            raise HTTPException(401, "bad or old Slack signature")
        try:
            payload = json.loads(parse_qs(body.decode())["payload"][0])
        except (KeyError, IndexError, ValueError, UnicodeDecodeError):
            raise HTTPException(400, "expected a Slack interaction payload")
        if not isinstance(payload, dict):
            raise HTTPException(400, "expected a Slack interaction payload")
        answer = await run_in_threadpool(bridge.handle, payload)
        return JSONResponse(answer) if answer else Response(status_code=200)

    return app


def _result(out: executor.Outcome, inc: dict) -> dict:
    return {"ran": out.ran, "allow": out.decision.allow, "reasons": out.decision.reasons,
            "revert_commit": out.revert_commit, "pushed": out.pushed, "notes": out.notes,
            "status": inc["status"]}


def _ago(t: float) -> str:
    s = int(time.time() - t)
    for unit, n in (("d", 86400), ("h", 3600), ("m", 60)):
        if s >= n:
            return f"{s // n}{unit} ago"
    return "just now"


# Keys and settings for your machine live in the git-ignored .env file at the repo root.
envfile.load(REPO / ".env")
app = create_app()
logging.getLogger("uvicorn.error").info(
    "OpsPilot dashboard: AI explanations %s; API token %s; Slack %s; Google sign-in %s; GitHub %s",
    app.state.ai_status, "set" if os.environ.get("OPSPILOT_API_TOKEN") else "not set (scripts must sign in)",
    app.state.slack_status, app.state.google_status, app.state.github_status)

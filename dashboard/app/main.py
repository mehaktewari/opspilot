"""OpsPilot dashboard.

Pages:  /                      incidents list
        /incidents/{id}        diagnosis, evidence, proposed action, Approve / Reject, audit log
API:    GET  /api/incidents, GET /api/incidents/{id}
        POST /api/incidents            {"scenario": "bad-deploy"}  or a full incident JSON
        POST /api/incidents/{id}/decision  {"approver": "...", "approve": true, "note": ""}
        POST /api/incidents/{id}/execute   {"requested_by": "..."}
        POST /api/alertmanager             Alertmanager webhook: firing alerts become incidents
        POST /api/incidents/{id}/explain   ask the configured AI to explain the diagnosis

Approving records the decision. Running the fix is a separate, explicit step, and it only
happens when policies/execute.rego allows it (see app/executor.py). Every attempt is audited.
"""
from __future__ import annotations

import hmac
import logging
import os
import sqlite3
import re
import time
from pathlib import Path

from fastapi import FastAPI, Form, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from opspilot_agent import envfile, explain as ai, llm, runbooks
from opspilot_agent.analyzer import diagnose
from opspilot_agent.scenario import load as load_scenario, parse as parse_scenario

from . import alerts, executor
from .alerts import AlertSettings
from .executor import Settings
from .store import Store

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[1]
SCENARIO_NAME = re.compile(r"^[a-z0-9][a-z0-9-]{0,63}$")
APPROVER = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 ._@-]{0,63}$")

VERDICT_LABEL = {
    "bad_deploy": "Bad deploy",
    "dependency_failure": "Upstream failure",
    "resource_pressure": "Restarts",
    "false_alarm": "False alarm",
    "unknown": "Unknown",
}


def create_app(store: Store | None = None, scenarios_dir: Path | None = None, seed: bool | None = None,
               settings: Settings | None = None, alert_settings: AlertSettings | None = None,
               llm_config: "llm.LLMConfig | None | str" = "env") -> FastAPI:
    store = store or Store(os.environ.get("DASHBOARD_DB", "opspilot-dashboard.db"))
    settings = settings or Settings.from_env()
    alert_settings = alert_settings or AlertSettings.from_env()
    llm_error = None
    if llm_config == "env":
        try:
            llm_config = llm.from_env()
        except llm.LLMError as e:      # misconfigured: keep running, show why on the page
            llm_config, llm_error = None, str(e)
    scenarios_dir = scenarios_dir or Path(os.environ.get("SCENARIOS_DIR", REPO / "agent" / "scenarios"))
    app = FastAPI(title="OpsPilot dashboard", docs_url="/api/docs", redoc_url=None)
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

    def validate(approver: str, note: str) -> tuple[str, str]:
        approver, note = approver.strip(), note.strip()
        if not APPROVER.match(approver):
            raise HTTPException(400, "approver: 1-64 letters, digits, spaces, . _ @ -")
        if len(note) > 500:
            raise HTTPException(400, "note: at most 500 characters")
        return approver, note

    def decide(iid: int, approver: str, note: str, approve: bool) -> dict:
        get_or_404(iid)
        approver, note = validate(approver, note)
        try:
            return store.decide(iid, approver, approve, note)
        except ValueError:
            raise HTTPException(409, "this incident is not open (already decided, or nothing to approve)")

    def execute(iid: int, requested_by: str) -> tuple[int, dict]:
        inc = get_or_404(iid)
        requested_by, _ = validate(requested_by, "")
        out = executor.run(inc, store.approver(iid), requested_by, settings)
        who = f"requested by {requested_by}"
        if out.ran:
            note = f"{who}: reverted {inc['diagnosis']['action']['target']} as {out.revert_commit}"
            if out.pushed:
                note += " and pushed"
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

    # ---------- pages ----------
    @app.get("/", response_class=HTMLResponse)
    def index(request: Request):
        incidents = store.list()
        counts = {s: sum(1 for i in incidents if i["status"] == s) for s in ("open", "approved", "fixed", "rejected", "closed")}
        return templates.TemplateResponse(request, "index.html", {"incidents": incidents, "counts": counts})

    @app.get("/incidents/{iid}", response_class=HTMLResponse)
    def incident_page(request: Request, iid: int):
        inc = get_or_404(iid)
        safety = None
        if inc["status"] == "approved" and inc["diagnosis"]["action"]["kind"] == "git_revert":
            decision, data = executor.check(inc, store.approver(iid), settings)
            safety = {"allow": decision.allow, "reasons": decision.reasons, "commit": data["commit"],
                      "repo": str(settings.repo) if settings.repo else None, "push": settings.push}
        return templates.TemplateResponse(request, "incident.html",
                                          {"inc": inc, "audit": store.audit(iid), "safety": safety,
                                           "explanation": store.explanation(iid)})

    @app.post("/incidents/{iid}/approve")
    def approve_form(iid: int, approver: str = Form(...), note: str = Form("")):
        decide(iid, approver, note, True)
        return RedirectResponse(f"/incidents/{iid}", status_code=303)

    @app.post("/incidents/{iid}/reject")
    def reject_form(iid: int, approver: str = Form(...), note: str = Form("")):
        decide(iid, approver, note, False)
        return RedirectResponse(f"/incidents/{iid}", status_code=303)

    @app.post("/incidents/{iid}/execute")
    def execute_form(iid: int, requested_by: str = Form(...)):
        execute(iid, requested_by)
        return RedirectResponse(f"/incidents/{iid}", status_code=303)

    # ---------- API ----------
    @app.get("/healthz")
    def healthz():
        return {"status": "ok"}

    @app.get("/api/incidents")
    def api_list():
        return store.list()

    @app.get("/api/incidents/{iid}")
    def api_get(iid: int):
        return {**get_or_404(iid), "audit": store.audit(iid), "explanation": store.explanation(iid)}

    @app.post("/api/incidents", status_code=201)
    async def api_create(request: Request):
        body = await request.json()
        if isinstance(body, dict) and set(body) == {"scenario"}:
            iid = add_from_scenario(str(body["scenario"]))
        else:
            try:
                incident, _ = parse_scenario(body)
            except (KeyError, TypeError, ValueError) as e:
                raise HTTPException(400, f"invalid incident: {e}")
            iid = store.add_incident(incident, diagnose(incident), "api")
        return {"id": iid, **store.get(iid)}

    @app.post("/api/incidents/{iid}/decision")
    async def api_decide(iid: int, request: Request):
        body = await request.json()
        out = decide(iid, str(body.get("approver", "")), str(body.get("note", "")), bool(body.get("approve")))
        return {**out, "audit": store.audit(iid)}

    def run_explain(iid: int) -> dict:
        inc = get_or_404(iid)
        if llm_config is None:
            raise HTTPException(409, llm_error or "AI explanations are off: set LLM_PROVIDER and its key in .env")
        last = store.explanation(iid)
        if last and time.time() - last["at"] < 20:
            raise HTTPException(429, "just explained; wait a few seconds")
        chunks = runbooks.for_incident(inc["diagnosis"], inc["alert_name"], REPO / "docs" / "runbooks")
        e = ai.explain(inc["diagnosis"], inc["alert_name"], inc["service"], llm_config, chunks=chunks)
        store.add_explanation(iid, e.provider, e.ok, e.text, e.issues, e.sources)
        return store.explanation(iid)

    @app.post("/incidents/{iid}/explain")
    def explain_form(iid: int):
        run_explain(iid)
        return RedirectResponse(f"/incidents/{iid}", status_code=303)

    @app.post("/api/incidents/{iid}/explain")
    async def api_explain(iid: int):
        return await run_in_threadpool(run_explain, iid)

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
                    out["resolved"] += 1
                continue
            if existing:
                out["duplicates"] += 1
                continue
            if not service:
                out["ignored"] += 1
                continue
            incident, diagnosis = alerts.build(a, alert_settings)
            try:
                out["created"].append(store.add_incident(incident, diagnosis, "alertmanager", alert_key=k))
            except sqlite3.IntegrityError:   # the same alert arrived twice at the same moment
                out["duplicates"] += 1
        return out

    @app.post("/api/incidents/{iid}/execute")
    async def api_execute(iid: int, request: Request):
        body = await request.json()
        code, result = await run_in_threadpool(execute, iid, str(body.get("requested_by", "")))
        return JSONResponse(result, status_code=code)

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
    "OpsPilot dashboard: AI explanations %s", app.state.ai_status)

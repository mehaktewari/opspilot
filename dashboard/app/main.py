"""OpsPilot dashboard.

Pages:  /                      incidents list
        /incidents/{id}        diagnosis, evidence, proposed action, Approve / Reject, audit log
API:    GET  /api/incidents, GET /api/incidents/{id}
        POST /api/incidents            {"scenario": "bad-deploy"}  or a full incident JSON
        POST /api/incidents/{id}/decision  {"approver": "...", "approve": true, "note": ""}

Approving only RECORDS the decision (who, when, why). Executing the fix comes in a later step.
"""
from __future__ import annotations

import json
import os
import re
import time
from dataclasses import asdict
from pathlib import Path

from fastapi import FastAPI, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from opspilot_agent.analyzer import diagnose
from opspilot_agent.scenario import load as load_scenario, parse as parse_scenario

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


def create_app(store: Store | None = None, scenarios_dir: Path | None = None, seed: bool | None = None) -> FastAPI:
    store = store or Store(os.environ.get("DASHBOARD_DB", "opspilot-dashboard.db"))
    scenarios_dir = scenarios_dir or Path(os.environ.get("SCENARIOS_DIR", REPO / "agent" / "scenarios"))
    app = FastAPI(title="OpsPilot dashboard", docs_url="/api/docs", redoc_url=None)
    app.state.store = store
    app.mount("/static", StaticFiles(directory=HERE / "static"), name="static")
    templates = Jinja2Templates(directory=HERE / "templates")
    templates.env.globals["verdict_label"] = VERDICT_LABEL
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

    # ---------- pages ----------
    @app.get("/", response_class=HTMLResponse)
    def index(request: Request):
        incidents = store.list()
        counts = {s: sum(1 for i in incidents if i["status"] == s) for s in ("open", "approved", "rejected", "closed")}
        return templates.TemplateResponse(request, "index.html", {"incidents": incidents, "counts": counts})

    @app.get("/incidents/{iid}", response_class=HTMLResponse)
    def incident_page(request: Request, iid: int):
        return templates.TemplateResponse(request, "incident.html",
                                          {"inc": get_or_404(iid), "audit": store.audit(iid)})

    @app.post("/incidents/{iid}/approve")
    def approve_form(iid: int, approver: str = Form(...), note: str = Form("")):
        decide(iid, approver, note, True)
        return RedirectResponse(f"/incidents/{iid}", status_code=303)

    @app.post("/incidents/{iid}/reject")
    def reject_form(iid: int, approver: str = Form(...), note: str = Form("")):
        decide(iid, approver, note, False)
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
        return {**get_or_404(iid), "audit": store.audit(iid)}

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

    return app


def _ago(t: float) -> str:
    s = int(time.time() - t)
    for unit, n in (("d", 86400), ("h", 3600), ("m", 60)):
        if s >= n:
            return f"{s // n}{unit} ago"
    return "just now"


app = create_app()

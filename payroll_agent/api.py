"""HTTP API and web page for the demo.

Serverless hosting runs requests on different instances, so the server keeps no session
state. The browser holds the visitor's own demo state (`ctx`): their decisions, the pay runs
they approved, pending approvals and the recent chat. Every request rebuilds the workspace
from the demo data plus `ctx` (cached per instance). In real use the sheets are the state.

    GET  /                      web page
    GET  /health
    POST /api/state             {ctx}                      -> inbox, verification, draft
    POST /api/decide            {ctx, ids, decision}
    POST /api/prepare           {ctx, employees}           -> approval request (nothing written)
    POST /api/approve           {ctx, approval_id}         <- the human gate; the model has no route here
    POST /api/reject            {ctx, approval_id}
    POST /api/chat              {ctx, message}
    POST /api/file              {ctx, kind, name}          invoice PDF or sent email
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import secrets
import time
from collections import OrderedDict, defaultdict, deque
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, PlainTextResponse
from pydantic import BaseModel, Field

from . import payrun
from .agent import PayrollAgent
from .delivery import OutboxMailer
from .llm import LLMClient, LLMError, providers_from_env
from .reports import FolderInbox
from .service import PayrollService
from .workspace import XlsxWorkspace

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("payroll")

ROOT = Path(__file__).resolve().parent.parent
DEMO = Path(os.getenv("DEMO_DIR", ROOT / "data" / "demo"))
TMP = Path(os.getenv("SESSION_DIR", "/tmp/payroll-sessions"))
STATIC = ROOT / "static"
CACHE = 24
CHAT_PER_MIN = int(os.getenv("CHAT_PER_MIN", "8"))

app = FastAPI(title="Payroll agent", version="1.1.0",
              description="Verifies a remote team's logged hours against a client's approval reports and prepares pay runs for human approval.")
llm = LLMClient(providers_from_env())
_hits: dict[str, deque] = defaultdict(deque)


# ---------------- demo state carried by the browser ----------------
class Ctx(BaseModel):
    accepted: list[str] = Field(default_factory=list, max_length=60)
    capped: list[str] = Field(default_factory=list, max_length=60)
    paid: list[list[str]] = Field(default_factory=list, max_length=10)            # employees of each approved pay run, in order
    pending: dict[str, list[str]] = Field(default_factory=dict, max_length=5)     # approval id -> employees
    history: list[dict] = Field(default_factory=list, max_length=12)


_cache: OrderedDict[str, PayrollService] = OrderedDict()


def build(ctx: Ctx) -> PayrollService:
    """The workspace for this demo state: demo data + replayed approvals + decisions."""
    key = hashlib.sha1(json.dumps([ctx.paid, sorted(ctx.accepted), sorted(ctx.capped)]).encode()).hexdigest()[:16]
    if key in _cache:
        _cache.move_to_end(key)
        svc = _cache[key]
        svc.accepted, svc.capped = set(ctx.accepted), set(ctx.capped)   # undo any in-request changes
        return svc
    folder = payrun.session_copy(DEMO, TMP / key)
    svc = PayrollService(XlsxWorkspace(folder), FolderInbox(DEMO / "inbox"), OutboxMailer(folder / "outbox"), folder / "out")
    svc.replayed = []
    for run in ctx.paid:                      # replay earlier approvals under the decisions in force
        svc.accepted, svc.capped = set(ctx.accepted), set(ctx.capped)
        prep = svc.prepare_payments(run)
        if "approval_id" in prep:
            svc.approve(prep["approval_id"])
            svc.replayed.append(run)              # stale or invalid entries are dropped
    svc.accepted, svc.capped = set(ctx.accepted), set(ctx.capped)
    _cache[key] = svc
    while len(_cache) > CACHE:
        _cache.popitem(last=False)
    return svc


def view(svc: PayrollService, ctx: Ctx) -> dict:
    outbox = svc.workspace.folder / "outbox"
    ctx = ctx.model_copy(update={"paid": svc.replayed})
    return {"ctx": ctx.model_dump(), "team": svc.list_team(), "inbox": svc.check_inbox(), "verify": svc.verify(),
            "draft": svc.draft_pay_run(), "capped": sorted(svc.capped),
            "pending": [{"approval_id": k, "employees": v} for k, v in ctx.pending.items()],
            "sent": sorted(p.name for p in outbox.glob("*.eml")) if outbox.exists() else []}


class Req(BaseModel):
    ctx: Ctx = Field(default_factory=Ctx)


class Decide(Req):
    ids: list[str] = Field(max_length=30)
    decision: str = Field(pattern="^(accept|pay_usual_minutes|undo)$")


class Prepare(Req):
    employees: list[str] = Field(max_length=20)


class ApprovalReq(Req):
    approval_id: str = Field(max_length=40)


class Chat(Req):
    message: str = Field(min_length=2, max_length=600)


class FileReq(Req):
    kind: str = Field(pattern="^(invoice|email)$")
    name: str = Field(max_length=120)


def rate_limit(request: Request) -> None:
    cid = (request.headers.get("x-forwarded-for", "").split(",")[0].strip()) or (request.client.host if request.client else "?")
    now, w = time.time(), _hits[cid]
    while w and now - w[0] > 60:
        w.popleft()
    if len(w) >= CHAT_PER_MIN:
        raise HTTPException(429, "Too many questions in a minute. Wait a moment and ask again.")
    w.append(now)


@app.get("/", include_in_schema=False)
def home():
    return FileResponse(STATIC / "index.html")


@app.get("/health")
def health():
    return {"status": "ok", "providers": [p.name for p in llm.providers], "demo": DEMO.name}


@app.post("/api/state")
def state(req: Req):
    return view(build(req.ctx), req.ctx)


@app.post("/api/decide")
def decide(req: Decide):
    svc = build(req.ctx)
    out = svc.decide(req.ids, req.decision)
    ctx = req.ctx.model_copy(update={"accepted": out["accepted"], "capped": out["paid_at_usual_minutes"]})
    return {"result": out, **view(build(ctx), ctx)}


@app.post("/api/prepare")
def prepare(req: Prepare):
    prep = build(req.ctx).prepare_payments(req.employees)
    ctx = req.ctx
    if "approval_id" in prep:
        aid = secrets.token_urlsafe(8)
        prep["approval_id"] = aid
        ctx = ctx.model_copy(update={"pending": {aid: [p["employee"] for p in prep["payments"]]}})
    return {**prep, "ctx": ctx.model_dump()}


@app.post("/api/approve")
def approve(req: ApprovalReq):
    emps = req.ctx.pending.get(req.approval_id)
    if not emps:
        raise HTTPException(409, "This approval is unknown or was already used.")
    prep = build(req.ctx).prepare_payments(emps)
    if "approval_id" not in prep:
        raise HTTPException(409, prep.get("error", "These payments can't be made any more."))
    ctx = req.ctx.model_copy(update={"paid": req.ctx.paid + [emps], "pending": {}})
    after = build(ctx)                          # replays this approval: sheets updated, emails sent
    committed = [f"{p['employee']}: {p['hours']} h, {p['net_usd']:,.2f} USD = PKR {p['net_pkr']:,}" for p in prep["payments"]]
    return {"result": {"committed": committed, "emails_sent_to": [m["to"] for m in prep["emails"]]}, **view(after, ctx)}


@app.post("/api/reject")
def reject(req: ApprovalReq):
    ctx = req.ctx.model_copy(update={"pending": {k: v for k, v in req.ctx.pending.items() if k != req.approval_id}})
    return view(build(ctx), ctx)


@app.post("/api/chat")
def chat(req: Chat, request: Request):
    rate_limit(request)
    if not llm.providers:
        raise HTTPException(503, "The assistant isn't connected to an AI provider yet. The pay-run panel works without it.")
    svc = build(req.ctx)
    try:
        turn = PayrollAgent(svc, llm).ask(req.message, history=req.ctx.history)
    except LLMError as e:
        log.warning("chat failed: %s", e)
        raise HTTPException(503, "The assistant is unavailable right now (AI provider limit or outage). The pay-run panel still works.")
    ctx = req.ctx
    if turn.approval:
        ctx = ctx.model_copy(update={"pending": {turn.approval["approval_id"]: [p["employee"] for p in turn.approval["payments"]]}})
    hist = (ctx.history + [{"role": "user", "content": req.message}, {"role": "assistant", "content": turn.answer}])[-12:]
    ctx = ctx.model_copy(update={"history": hist, "accepted": sorted(svc.accepted), "capped": sorted(svc.capped)})
    return {"answer": turn.answer, "steps": turn.steps, "approval": turn.approval, "provider": turn.provider, "ctx": ctx.model_dump()}


@app.post("/api/file")
def file(req: FileReq):
    if "/" in req.name or ".." in req.name:
        raise HTTPException(404, "Not found")
    svc = build(req.ctx)
    if req.kind == "invoice" and not (svc.out_dir / "invoices" / req.name).exists():
        for emps in req.ctx.pending.values():       # invoice of a pending approval: regenerate it
            svc.prepare_payments(emps)
    folder = svc.out_dir / "invoices" if req.kind == "invoice" else svc.workspace.folder / "outbox"
    path = folder / req.name
    if not path.is_file():
        raise HTTPException(404, "Not found")
    if req.kind == "email":
        return PlainTextResponse(path.read_text(errors="replace"))
    return FileResponse(path, media_type="application/pdf", filename=req.name)

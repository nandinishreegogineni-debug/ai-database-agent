"""FastAPI server: authenticated, role-based, audited access to the read-only DB tuning agent.

    uvicorn app.server:app --host 0.0.0.0 --port 8000
"""
from __future__ import annotations

import logging
import os
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel, Field

from agent.audit import AuditLog
from agent.auth import ROLE_PERMISSIONS, RateLimiter, TokenSigner, UserStore, can
from agent.config import settings
from agent.core import DBTuningAgent
from agent.db import jsonable

log = logging.getLogger("db-agent")
STATIC = Path(__file__).parent / "static"

state: dict[str, Any] = {"agent": None}
users = UserStore(settings.users_file)
signer = TokenSigner(settings.secret_key, settings.token_ttl_s)
limiter = RateLimiter(settings.rate_limit_per_min)
login_limiter = RateLimiter(10)
audit = AuditLog(settings.audit_db)


def get_agent() -> DBTuningAgent:
    if state["agent"] is None:
        state["agent"] = DBTuningAgent(settings)
    return state["agent"]


@asynccontextmanager
async def lifespan(_app: FastAPI):
    if settings.secret_key == "dev-insecure-change-me":
        log.warning("APP_SECRET_KEY is the insecure default - set it in production")
    boot_user, boot_pw = os.getenv("BOOTSTRAP_ADMIN_USER"), os.getenv("BOOTSTRAP_ADMIN_PASSWORD")
    if not users.list() and boot_user and boot_pw:
        users.upsert(boot_user, boot_pw, "dba")
        log.warning("created bootstrap DBA user %r - change its password / add real users", boot_user)
    if not users.list():
        log.warning("No users configured. Create one:  python cli.py adduser <name> --role dba")
    try:
        get_agent()
    except Exception as e:  # noqa: BLE001 - start anyway; /api/me reports the problem
        log.error("agent failed to start: %s", e)
        state["startup_error"] = str(e)
    yield
    if state["agent"]:
        state["agent"].close()


app = FastAPI(title="AI DB Tuning Agent", version="1.0", lifespan=lifespan)


# ---------------------------------------------------------------- auth deps
def current_user(request: Request) -> dict:
    h = request.headers.get("authorization", "")
    tok = h[7:] if h.lower().startswith("bearer ") else None
    u = signer.verify(tok) if tok else None
    if not u:
        raise HTTPException(401, "not authenticated")
    stored = users.get(u["username"])
    if not stored or not stored.get("active", True):
        raise HTTPException(401, "user disabled")
    return u


def require(permission: str):
    def dep(request: Request, user: dict = Depends(current_user)) -> dict:
        if not can(user, permission):
            raise HTTPException(403, f"your role '{user['role']}' cannot use '{permission}'")
        if not limiter.allow(user["username"]):
            raise HTTPException(429, "rate limit exceeded, slow down")
        user["client"] = request.client.host if request.client else None
        return user
    return dep


def _json(obj: Any) -> JSONResponse:
    return JSONResponse(jsonable(obj))


def _agent_or_503() -> DBTuningAgent:
    try:
        return get_agent()
    except Exception as e:  # noqa: BLE001
        raise HTTPException(503, f"agent unavailable: {e}") from e


# ---------------------------------------------------------------- models
class LoginIn(BaseModel):
    username: str
    password: str


class AskIn(BaseModel):
    question: str = Field(..., min_length=1, max_length=4000)
    history: list[dict] = Field(default_factory=list)
    execute: bool = True
    tune: bool = True
    force: bool = False
    llm: str | None = None          # "auto" | "ollama" | "gemini" | ...


class TuneIn(BaseModel):
    sql: str = Field(..., min_length=1, max_length=20000)
    execute: bool = True
    tune: bool = True               # false = just run + analyse (used by the UI's Run buttons)
    force: bool = False
    llm: str | None = None


class ChatIn(BaseModel):
    messages: list[dict]
    llm: str | None = None


# ---------------------------------------------------------------- routes
@app.post("/api/login")
def login(body: LoginIn, request: Request):
    key = f"{body.username}|{request.client.host if request.client else ''}"
    if not login_limiter.allow(key):
        raise HTTPException(429, "too many login attempts")
    u = users.authenticate(body.username, body.password)
    audit.record(username=body.username, role=(u or {}).get("role", "-"), action="login",
                 status="ok" if u else "denied", client=request.client.host if request.client else None)
    if not u:
        raise HTTPException(401, "invalid username or password")
    return {"token": signer.issue(u), "user": {"username": u["username"], "role": u["role"],
                                               "pii_access": bool(u.get("pii_access"))}}


@app.get("/api/me")
def me(user: dict = Depends(current_user)):
    st: dict[str, Any] = {"user": user, "permissions": sorted(ROLE_PERMISSIONS.get(user["role"], []))}
    try:
        st["agent"] = get_agent().status()
    except Exception as e:  # noqa: BLE001
        st["agent_error"] = state.get("startup_error") or str(e)
    return _json(st)


def _summary(r: dict) -> dict:
    perf = r.get("performance") or {}
    return {"grade": perf.get("grade"), "exec_ms": (perf.get("metrics") or {}).get("execution_ms"),
            "findings": len(perf.get("findings") or []), "recommendations": len(r.get("recommendations") or [])}


@app.post("/api/ask")
def ask(body: AskIn, user: dict = Depends(require("ask"))):
    if body.force and user["role"] != "dba":
        raise HTTPException(403, "only DBAs can bypass the cost firewall")
    t0 = time.perf_counter()
    r = _agent_or_503().ask(body.question, body.history, execute=body.execute, tune=body.tune,
                            pii_access=user["pii_access"], force=body.force, llm_name=body.llm)
    r["audit_id"] = audit.record(
        username=user["username"], role=user["role"], action="ask", input=body.question, sql=r.get("sql"),
        status=r.get("status"), error=r.get("error"), row_count=(r.get("result") or {}).get("row_count"),
        exec_ms=((r.get("performance") or {}).get("metrics") or {}).get("execution_ms"),
        duration_ms=round((time.perf_counter() - t0) * 1000, 1), client=user.get("client"), summary=_summary(r))
    return _json(r)


@app.post("/api/tune")
def tune(body: TuneIn, user: dict = Depends(require("tune"))):
    if body.force and user["role"] != "dba":
        raise HTTPException(403, "only DBAs can bypass the cost firewall")
    t0 = time.perf_counter()
    r = _agent_or_503().analyze_sql(body.sql, execute=body.execute, tune=body.tune, pii_access=user["pii_access"],
                                    force=body.force, llm_name=body.llm)
    r["audit_id"] = audit.record(
        username=user["username"], role=user["role"], action="tune", input=body.sql[:4000], sql=r.get("sql"),
        status=r.get("status"), error=r.get("error"), row_count=(r.get("result") or {}).get("row_count"),
        exec_ms=((r.get("performance") or {}).get("metrics") or {}).get("execution_ms"),
        duration_ms=round((time.perf_counter() - t0) * 1000, 1), client=user.get("client"), summary=_summary(r))
    return _json(r)


@app.post("/api/chat")
def chat(body: ChatIn, user: dict = Depends(require("chat"))):
    t0 = time.perf_counter()
    r = _agent_or_503().chat(body.messages[-20:], dba=can(user, "chat:dba"), pii_access=user["pii_access"],
                             llm_name=body.llm)
    last = next((m.get("content") for m in reversed(body.messages) if m.get("role") == "user"), "")
    audit.record(username=user["username"], role=user["role"], action="chat", input=str(last)[:4000],
                 sql="\n;\n".join(str(t["args"].get("sql")) for t in r.get("trace", []) if t["args"].get("sql")) or None,
                 status=r.get("status"), error=r.get("error"), duration_ms=round((time.perf_counter() - t0) * 1000, 1),
                 client=user.get("client"), summary={"tools": [t["tool"] for t in r.get("trace", [])]})
    return _json(r)


@app.get("/api/workload")
def workload(limit: int = 10, order_by: str = "total", user: dict = Depends(require("workload"))):
    r = _agent_or_503().workload_report(max(1, min(limit, 25)), order_by)
    audit.record(username=user["username"], role=user["role"], action="workload", input=f"{order_by}:{limit}",
                 client=user.get("client"))
    return _json(r)


@app.get("/api/health")
def health(user: dict = Depends(require("health"))):
    r = _agent_or_503().health_report()
    audit.record(username=user["username"], role=user["role"], action="health", client=user.get("client"),
                 summary={"score": r["score"]})
    return _json(r)


@app.get("/api/llm/health")
def llm_health(user: dict = Depends(current_user)):
    return _json(_agent_or_503().llm_health())


@app.get("/api/schema")
def schema(user: dict = Depends(require("schema"))):
    return _json(_agent_or_503().schema_info())


@app.post("/api/schema/refresh")
def schema_refresh(user: dict = Depends(require("workload"))):
    _agent_or_503().refresh_schema()
    return {"ok": True}


@app.get("/api/history")
def history(all: bool = False, limit: int = 100, user: dict = Depends(require("history:own"))):
    who = None if (all and can(user, "history:all")) else user["username"]
    return _json(audit.history(who, max(1, min(limit, 500))))


@app.get("/")
def index():
    return FileResponse(STATIC / "index.html")

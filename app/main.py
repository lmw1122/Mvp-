"""FastAPI 路由（规划第 5 节接口约定）+ 静态页面。

启动：uvicorn app.main:app --port 8000 → http://127.0.0.1:8000
"""
import logging
from contextlib import asynccontextmanager
from typing import Literal

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse
from pydantic import BaseModel

from . import actions, db, intent
from .trace import list_traces

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")

STATIC_DIR = db.ROOT / "static"


@asynccontextmanager
async def lifespan(_: FastAPI):
    db.init_db()
    yield


app = FastAPI(title="记忆小助手 MVP", lifespan=lifespan)


# ---------- 请求体 ----------
class ChatReq(BaseModel):
    session_id: str = "demo"
    account_id: str = "A"
    message: str


class OptionReq(BaseModel):
    contact_id: str
    account_id: str | None = None


class ConfirmReq(BaseModel):
    decision: Literal["confirm", "cancel"]
    simulate_failure: bool = False
    account_id: str | None = None


class RecallReq(BaseModel):
    account_id: str
    query: str
    session_id: str | None = None


class RevokeReq(BaseModel):
    account_id: str
    session_id: str | None = None


class InvalidateReq(BaseModel):
    account_id: str
    source_ref: str
    reason: Literal["source_deleted"] = "source_deleted"
    session_id: str | None = None


# ---------- 辅助 ----------
def require_account(account_id: str) -> None:
    with db.db() as conn:
        found = conn.execute("SELECT 1 FROM accounts WHERE id=?", (account_id,)).fetchone()
    if not found:
        raise HTTPException(status_code=400, detail=f"账号 {account_id} 不存在")


def pending_or_404(pending_id: str, result):
    if result is None:
        raise HTTPException(status_code=404, detail=f"待处理操作 {pending_id} 不存在")
    return result


# ---------- 页面 ----------
@app.get("/", include_in_schema=False)
def index():
    return FileResponse(STATIC_DIR / "index.html")


# ---------- 接口 ----------
@app.get("/api/health")
def health():
    return {"ok": True}


@app.get("/api/llm-status")
def llm_status():
    """LLM 是否已配置（未配置时走规则兜底）。"""
    return {"available": intent.llm_available(), "model": intent.LLM_MODEL or None}


@app.get("/api/state")
def get_state(account_id: str = "A", session_id: str = "demo"):
    require_account(account_id)
    return actions.state(account_id, session_id)


@app.post("/api/chat")
def chat(req: ChatReq):
    require_account(req.account_id)
    message = req.message.strip()
    if not message:
        raise HTTPException(status_code=400, detail="消息不能为空")
    return actions.chat(req.session_id, req.account_id, message)


@app.post("/api/pending/{pending_id}/option")
def choose_option(pending_id: str, req: OptionReq):
    try:
        return pending_or_404(pending_id, actions.choose_option(pending_id, req.contact_id, req.account_id))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.post("/api/pending/{pending_id}/confirm")
def confirm(pending_id: str, req: ConfirmReq):
    try:
        result = actions.confirm(pending_id, req.decision, req.simulate_failure, req.account_id)
        return pending_or_404(pending_id, result)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.post("/api/memories/recall")
def recall(req: RecallReq):
    require_account(req.account_id)
    return actions.recall_memories(req.account_id, req.session_id or "demo", req.query)


@app.post("/api/memories/{memory_id}/revoke")
def revoke(memory_id: str, req: RevokeReq):
    require_account(req.account_id)
    try:
        return actions.revoke_memory(req.account_id, memory_id, req.session_id)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc))


@app.post("/api/sources/invalidate")
def invalidate_source(req: InvalidateReq):
    require_account(req.account_id)
    return {"invalidated": actions.invalidate_source(
        req.account_id, req.source_ref, req.reason, req.session_id)}


@app.post("/api/demo/reset")
def reset_demo():
    db.reset()
    return {"ok": True}


@app.get("/api/traces")
def traces(account_id: str | None = None, limit: int = 50):
    return list_traces(account_id or None, limit=limit)

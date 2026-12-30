"""HTTP API and static page."""
import threading
import time
from collections import defaultdict, deque
from contextlib import asynccontextmanager
from typing import Annotated

from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field

from . import agent, db, executor, kb
from .config import BUSINESS_DATE, DATA_DIR, ROOT


@asynccontextmanager
async def lifespan(_: FastAPI):
    for path in DATA_DIR.glob("*.db"):
        con = db.connect(path.stem)
        executor.recover(con)
        con.close()
    yield


app = FastAPI(title="OpsLedger", lifespan=lifespan)
_hits: dict[str, deque] = defaultdict(deque)
_chat_locks: dict[str, threading.Lock] = defaultdict(threading.Lock)


def limit(bucket: str, most: int, seconds: int) -> None:
    now, hits = time.monotonic(), _hits[bucket]
    while hits and now - hits[0] > seconds:
        hits.popleft()
    if len(hits) >= most:
        raise HTTPException(429, "Too many requests. Please wait a moment.")
    hits.append(now)


def workspace_con(x_workspace: Annotated[str, Header()]):
    try:
        con = db.connect(x_workspace)
    except KeyError as error:
        raise HTTPException(404, "Unknown workspace") from error
    try:
        yield con
    finally:
        con.close()


Con = Annotated[object, Depends(workspace_con)]


class ChatIn(BaseModel):
    message: Annotated[str, Field(min_length=1, max_length=2000)]


class ChaosIn(BaseModel):
    enabled: bool


@app.get("/")
def page():
    return FileResponse(ROOT / "app/static/index.html")


@app.get("/api/health")
def health():
    return {"ok": True}


@app.get("/api/policies")
def policies():
    return {ref: {"heading": s.heading, "effective": s.effective, "text": s.text} for ref, s in kb.SECTIONS.items()}


@app.post("/api/workspaces")
def new_workspace(request: Request):
    limit(f"ws:{request.client.host}", 20, 3600)
    return {"workspace": db.create_workspace()}


@app.get("/api/state")
def state(con: Con):
    def rows(sql):
        return [dict(r) for r in con.execute(sql)]
    history = agent.load_history(con)
    chat = [{"role": m["role"], "text": m.get("typed", m["content"])} for i, m in enumerate(history)
            if "typed" in m or (m["role"] == "assistant" and not m.get("tool_calls")
                                and not _was_rewritten(history, i))]
    return {
        "business_date": BUSINESS_DATE.isoformat(), "chaos": db.get_setting(con, "chaos", False), "chat": chat,
        "orders": rows("SELECT o.id, a.name AS account, a.tier, a.region, o.item, o.amount_paise, o.status, "
                       "o.delivered_on, s.status AS shipment FROM orders o JOIN accounts a ON a.id=o.account_id "
                       "JOIN shipments s ON s.order_id=o.id ORDER BY o.id"),
        "refunds": rows("SELECT id, order_id, amount_paise, status, idempotency_key, created_on FROM refunds ORDER BY id DESC"),
        "escalations": rows("SELECT id, order_id, kind, summary FROM escalations ORDER BY id DESC"),
        "pending": rows("SELECT id, order_id, reason, customer_quote, amount_paise, decision FROM approvals "
                        "WHERE status='pending'"),
    }


def _was_rewritten(history: list[dict], i: int) -> bool:
    """True for a draft that the citation check sent back."""
    following = history[i + 1] if i + 1 < len(history) else None
    return bool(following and following["role"] == "user" and "typed" not in following)


@app.post("/api/chat")
def chat(body: ChatIn, request: Request, con: Con, x_workspace: Annotated[str, Header()]):
    limit(f"chat:{x_workspace}", 15, 60)
    limit(f"chat-ip:{request.client.host}", 200, 3600)
    with _chat_locks[x_workspace]:
        return agent.run_turn(con, body.message)


@app.post("/api/approvals/{approval_id}/{choice}")
def decide(approval_id: str, choice: str, con: Con):
    if choice not in ("approve", "reject"):
        raise HTTPException(404)
    try:
        outcome = (executor.approve if choice == "approve" else executor.reject)(con, approval_id)
    except KeyError as error:
        raise HTTPException(404, "Unknown approval") from error
    if not outcome.get("replayed"):
        agent.save(con, {"role": "assistant", "content": outcome["message"]})
    return outcome


@app.post("/api/chaos")
def chaos(body: ChaosIn, con: Con):
    db.set_setting(con, "chaos", body.enabled)
    return {"chaos": body.enabled}


@app.post("/api/new-chat")
def new_chat(con: Con):
    """Clear the conversation. Orders and refunds stay as they are."""
    con.execute("UPDATE approvals SET status='withdrawn' WHERE status='pending'")
    con.execute("DELETE FROM messages")
    return {"ok": True}

"""Local dashboard for the bank statement analyst."""

import json
import secrets
from pathlib import Path
from threading import Lock

from fastapi import FastAPI, File, HTTPException, Request, Response, UploadFile
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field

from agent import run_agent
from core import parse_csv, parse_pdf, patterns, summary


ROOT = Path(__file__).resolve().parent
CONFIG = json.loads((ROOT / "config.json").read_text(encoding="utf-8"))
app = FastAPI(title="Аналитик банковских выписок")
sessions = {}
session_lock = Lock()
COOKIE = "statement_session"


def demo_state():
    return {"transactions": parse_csv((ROOT / "demo_statement.csv").read_bytes()),
            "source": "Синтетическая выписка"}


def current_session(request: Request, response: Response):
    session_id = request.cookies.get(COOKIE)
    with session_lock:
        if session_id not in sessions:
            session_id = secrets.token_urlsafe(24)
            sessions[session_id] = demo_state()
            response.set_cookie(COOKIE, session_id, httponly=True, samesite="strict")
        return sessions[session_id]


class ChatRequest(BaseModel):
    question: str = Field(min_length=1, max_length=1000)
    demo_timeout: bool = False


@app.get("/")
def index():
    return FileResponse(ROOT / "static" / "index.html")


@app.get("/api/dashboard")
def dashboard(request: Request, response: Response):
    session = current_session(request, response)
    tx = session["transactions"]
    return {"source": session["source"], "provider": CONFIG["provider"], "model": CONFIG["model"],
            "transactions": len(tx), "summary": summary(tx),
            "patterns": patterns(tx), "recent": sorted(tx, key=lambda x: x["date"], reverse=True)[:12]}


@app.post("/api/upload")
async def upload(request: Request, response: Response, file: UploadFile = File(...)):
    name = Path(file.filename or "").name
    suffix = Path(name).suffix.lower()
    if suffix not in (".csv", ".pdf"):
        raise HTTPException(400, "Поддерживаются CSV и текстовый PDF")
    content = await file.read(2_000_001)
    if len(content) > 2_000_000:
        raise HTTPException(400, "Лимит файла: 2 МБ")
    try:
        tx = parse_csv(content) if suffix == ".csv" else parse_pdf(content)
    except (ValueError, UnicodeError) as exc:
        raise HTTPException(400, str(exc)) from exc
    current_session(request, response).update(transactions=tx, source=name)
    return {"loaded": len(tx), "source": name}


@app.post("/api/reset")
def reset(request: Request, response: Response):
    current_session(request, response).update(demo_state())
    return {"ok": True}


@app.post("/api/chat")
def chat(payload: ChatRequest, request: Request, response: Response):
    session = current_session(request, response)
    return run_agent(payload.question, session["transactions"], CONFIG,
                     fault="timeout" if payload.demo_timeout else None)

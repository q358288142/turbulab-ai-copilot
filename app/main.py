"""FastAPI server exposing official WeCom KF callback endpoints and local Admin/Learning UI."""

from __future__ import annotations

from collections import defaultdict, deque
import hashlib
import hmac
import json
import logging
import os
import platform
import re
import subprocess
import time
import uuid
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Literal

from fastapi import BackgroundTasks, FastAPI, File, Form, HTTPException, Query, Request, Response, UploadFile
from fastapi.responses import HTMLResponse, PlainTextResponse, RedirectResponse
from pydantic import BaseModel, Field

from app.aibot import WeComAIBotHandler, WeComAIBotWSClient
from app.config import Settings, settings as default_settings
from app.crypto import WeComCrypto, WeComCryptoError
from app.db import AgentDB
from app.knowledge import KnowledgeBase
from app.llm_agent import LLMAgent
from app.service import WeComKFService
from app.wecom_client import WeComKFClient

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("wecom-kf-agent")

TEMPLATES_DIR = Path(__file__).parent / "templates"


class SimulateRequest(BaseModel):
    message: str = Field(..., min_length=1)
    history: list[dict[str, str]] = Field(default_factory=list)


class RecordActionRequest(BaseModel):
    final_reply: str = Field(..., min_length=1)
    send_to_wecom: bool = True
    save_to_experience: bool = True
    note: str = ""
    tags: list[str] = Field(default_factory=list)
    trigger_handoff: bool = False


class PersonaUpdateRequest(BaseModel):
    content: str


class KnowledgeFileRequest(BaseModel):
    filename: str = Field(..., min_length=1)
    content: str = Field(..., min_length=1)


class ExperienceCreateRequest(BaseModel):
    question: str = Field(..., min_length=1)
    good_reply: str = Field(..., min_length=1)
    bad_reply: str = ""
    tags: list[str] = Field(default_factory=list)
    note: str = ""
    source: str = "manual"


class ChatLogExtractRequest(BaseModel):
    raw_chat_logs: str = Field(..., min_length=10)
    owner_name: str = "我"


class ModeUpdateRequest(BaseModel):
    reply_mode: Literal["draft", "auto"]


class TakeoverRequest(BaseModel):
    active: bool
    reason: str = ""


class HumanReplyRequest(BaseModel):
    content: str = Field(..., min_length=1)
    save_to_experience: bool = False
    question_context: str = ""


class LoginRequest(BaseModel):
    username: str = Field(..., min_length=1)
    password: str = Field(..., min_length=1)


class AutoReplySwitchRequest(BaseModel):
    enabled: bool


class ChannelOpenRequest(BaseModel):
    target: Literal["xhs_shop", "xhs_dm", "wecom_client", "wecom_admin", "all"]


def create_app(custom_settings: Settings | None = None) -> FastAPI:
    cfg = custom_settings or default_settings
    db = AgentDB(cfg.db_path, max_chat_messages=cfg.max_chat_messages)
    kb = KnowledgeBase(cfg.persona_path, cfg.knowledge_dir, cfg.experience_path)
    llm = LLMAgent(
        api_key=cfg.llm_api_key,
        base_url=cfg.llm_base_url,
        model=cfg.llm_model,
        temperature=cfg.llm_temperature,
        kb=kb,
        thinking_level=cfg.llm_thinking_level,
    )
    wecom_client = (
        WeComKFClient(cfg.wecom_corp_id, cfg.wecom_kf_secret)
        if cfg.wecom_corp_id and cfg.wecom_kf_secret
        else None
    )
    crypto = (
        WeComCrypto(cfg.wecom_callback_token, cfg.wecom_encoding_aes_key, cfg.wecom_corp_id)
        if cfg.wecom_callback_token and cfg.wecom_encoding_aes_key and cfg.wecom_corp_id
        else None
    )
    aibot_crypto = (
        WeComCrypto(cfg.wecom_aibot_callback_token, cfg.wecom_aibot_encoding_aes_key, "")
        if cfg.aibot_http_configured
        else None
    )
    service = WeComKFService(
        settings=cfg, db=db, kb=kb, llm=llm, wecom=wecom_client
    )
    aibot_handler = WeComAIBotHandler(settings=cfg, db=db, llm=llm)
    aibot_ws = WeComAIBotWSClient(settings=cfg, handler=aibot_handler)

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        if cfg.aibot_ws_configured:
            aibot_ws.start()
        logger.info(
            "WeCom Agent started | mode=%s | kf=%s | aibot_ws=%s | aibot_http=%s | llm=%s | kb=%d | exp=%d",
            cfg.reply_mode,
            cfg.wecom_configured,
            cfg.aibot_ws_configured,
            cfg.aibot_http_configured,
            llm.configured,
            len(kb.chunks),
            len(kb.experiences),
        )
        yield
        await aibot_ws.stop()
        if wecom_client:
            await wecom_client.close()

    app = FastAPI(title="WeCom AI Agent (智能机器人 + 微信客服)", version="0.2.0", lifespan=lifespan)
    app.state.settings = cfg
    app.state.db = db
    app.state.kb = kb
    app.state.llm = llm
    app.state.wecom = wecom_client
    app.state.crypto = crypto
    app.state.aibot_crypto = aibot_crypto
    app.state.aibot_handler = aibot_handler
    app.state.aibot_ws = aibot_ws
    app.state.service = service
    rate_buckets: dict[str, deque[float]] = defaultdict(deque)
    login_buckets: dict[str, deque[float]] = defaultdict(deque)
    SESSION_COOKIE = "turbulab_admin_session"

    def _is_proxied_public_request(request: Request) -> bool:
        return bool(
            request.headers.get("cf-connecting-ip")
            or request.headers.get("x-forwarded-for")
            or request.headers.get("cf-ray")
        )

    def _make_session_token(username: str) -> str:
        exp = int(time.time()) + 7 * 86400
        payload = f"{username}:{exp}"
        sig = hmac.new(
            cfg.admin_session_secret.encode("utf-8"),
            payload.encode("utf-8"),
            hashlib.sha256,
        ).hexdigest()
        return f"{payload}:{sig}"

    def _verify_session_token(token: str | None) -> bool:
        if not token:
            return False
        parts = token.split(":")
        if len(parts) != 3:
            return False
        user, exp_str, sig = parts
        if user != cfg.admin_username or not exp_str.isdigit():
            return False
        if int(exp_str) < int(time.time()):
            return False
        expected = hmac.new(
            cfg.admin_session_secret.encode("utf-8"),
            f"{user}:{exp_str}".encode("utf-8"),
            hashlib.sha256,
        ).hexdigest()
        return hmac.compare_digest(expected, sig)

    @app.middleware("http")
    async def auth_and_public_guard(request: Request, call_next):
        path = request.url.path
        is_public_proxy = _is_proxied_public_request(request)

        # Public visitors hitting root domain go straight to customer /chat
        if is_public_proxy and path == "/":
            return RedirectResponse(url="/chat", status_code=302)

        # Publicly accessible routes (no admin login needed)
        is_open_route = (
            path in ("/chat", "/login", "/health", "/api/auth/login", "/api/auth/logout")
            or path.startswith("/api/public/")
            or path.startswith("/wecom/")
        )
        if is_open_route:
            return await call_next(request)

        # If ADMIN_PASSWORD is set, enforce signed session cookie on both local & remote /admin and /quick
        if cfg.admin_password:
            cookie_val = request.cookies.get(SESSION_COOKIE)
            if not _verify_session_token(cookie_val):
                if path.startswith("/api/"):
                    return PlainTextResponse("Unauthorized", status_code=401)
                next_q = "?next=/quick" if path == "/quick" else ""
                return RedirectResponse(url=f"/login{next_q}", status_code=302)
        elif is_public_proxy:
            # Fail-closed on public tunnel if no admin password is configured
            return PlainTextResponse("Forbidden", status_code=403)

        return await call_next(request)

    # ==================== Official WeCom KF Callback Endpoints ====================

    @app.get("/wecom/kf/callback", response_class=PlainTextResponse)
    async def verify_wecom_callback(
        msg_signature: str = Query(...),
        timestamp: str = Query(...),
        nonce: str = Query(...),
        echostr: str = Query(...),
    ) -> PlainTextResponse:
        if not app.state.crypto:
            raise HTTPException(status_code=503, detail="WeCom callback credentials not configured")
        try:
            plain = app.state.crypto.verify_url(msg_signature, timestamp, nonce, echostr)
            return PlainTextResponse(content=plain)
        except WeComCryptoError as exc:
            logger.warning("WeCom URL verification failed: %s", exc)
            raise HTTPException(status_code=403, detail=str(exc)) from exc

    @app.post("/wecom/kf/callback", response_class=PlainTextResponse)
    async def receive_wecom_callback(
        request: Request,
        background_tasks: BackgroundTasks,
        msg_signature: str = Query(...),
        timestamp: str = Query(...),
        nonce: str = Query(...),
    ) -> PlainTextResponse:
        if not app.state.crypto:
            raise HTTPException(status_code=503, detail="WeCom callback credentials not configured")
        xml_body = (await request.body()).decode("utf-8", errors="replace")
        try:
            event = app.state.crypto.decrypt_callback_xml(
                msg_signature, timestamp, nonce, xml_body
            )
        except WeComCryptoError as exc:
            logger.warning("WeCom callback decrypt failed: %s", exc)
            raise HTTPException(status_code=403, detail=str(exc)) from exc

        if event.event == "kf_msg_or_event":
            background_tasks.add_task(app.state.service.process_callback_event, event)
        else:
            logger.info("Received non-kf callback event: %s", event.event)

        # WeCom requires returning HTTP 200 within 5 seconds
        return PlainTextResponse(content="success")

    # ==================== WeCom 智能机器人 (AI Bot) HTTP Callback ====================

    @app.get("/wecom/aibot/callback", response_class=PlainTextResponse)
    async def verify_aibot_callback(
        msg_signature: str = Query(...),
        timestamp: str = Query(...),
        nonce: str = Query(...),
        echostr: str = Query(...),
    ) -> PlainTextResponse:
        if not app.state.aibot_crypto:
            raise HTTPException(
                status_code=503,
                detail="WeCom AI Bot HTTP callback token/aes_key not configured",
            )
        try:
            plain = app.state.aibot_crypto.verify_url(msg_signature, timestamp, nonce, echostr)
            return PlainTextResponse(content=plain)
        except WeComCryptoError as exc:
            logger.warning("WeCom AI Bot URL verification failed: %s", exc)
            raise HTTPException(status_code=403, detail=str(exc)) from exc

    @app.post("/wecom/aibot/callback")
    async def receive_aibot_callback(
        request: Request,
        background_tasks: BackgroundTasks,
        msg_signature: str = Query(...),
        timestamp: str = Query(...),
        nonce: str = Query(...),
    ) -> PlainTextResponse:
        if not app.state.aibot_crypto:
            raise HTTPException(
                status_code=503,
                detail="WeCom AI Bot HTTP callback token/aes_key not configured",
            )
        try:
            body_json = await request.json()
            encrypt_text = str(body_json.get("encrypt") or "").strip()
            if not encrypt_text:
                raise WeComCryptoError("Missing encrypt field in JSON body")
            if not app.state.aibot_crypto.verify_signature(
                msg_signature, timestamp, nonce, encrypt_text
            ):
                raise WeComCryptoError("AI Bot signature mismatch")
            plain_str = app.state.aibot_crypto.decrypt(encrypt_text)
            payload = json.loads(plain_str)
        except Exception as exc:
            logger.warning("WeCom AI Bot callback decrypt failed: %s", exc)
            raise HTTPException(status_code=403, detail=str(exc)) from exc

        response_url = str(payload.get("response_url") or "")

        async def _reply_async() -> None:
            reply_text = await app.state.aibot_handler.handle_message_payload(payload)
            if reply_text and response_url:
                await app.state.aibot_handler.reply_via_response_url(response_url, reply_text)

        background_tasks.add_task(_reply_async)
        return PlainTextResponse(content="")

    # ==================== Health & Status ====================

    @app.get("/health")
    async def health() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/api/status")
    async def get_status() -> dict[str, Any]:
        chat_stats = db.get_chat_stats()
        tunnel_url = ""
        tunnel_log = cfg.data_path / "tunnel.log"
        if tunnel_log.exists():
            try:
                raw_log = tunnel_log.read_text(encoding="utf-8", errors="ignore")
                matches = re.findall(r"https://[a-z0-9-]+\.trycloudflare\.com", raw_log)
                if matches:
                    tunnel_url = matches[-1]
            except Exception:
                pass
        return {
            "wecom_configured": cfg.wecom_configured,
            "aibot_ws_configured": cfg.aibot_ws_configured,
            "aibot_ws_connected": aibot_ws.connected,
            "aibot_http_configured": cfg.aibot_http_configured,
            "llm_configured": llm.configured,
            "llm_model": cfg.llm_model,
            "llm_thinking_level": cfg.llm_thinking_level,
            "reply_mode": cfg.reply_mode,
            "knowledge_files": len(kb.list_knowledge_files()),
            "knowledge_chunks": len(kb.chunks),
            "experience_count": len(kb.experiences),
            "pending_drafts": len(db.list_reply_records(status="draft", limit=200)),
            "human_captured": len(db.list_reply_records(status="human_captured", limit=200)),
            "total_sessions": chat_stats["total_sessions"],
            "takeover_sessions": chat_stats["takeover_sessions"],
            "total_messages": chat_stats["total_messages"],
            "storage_db_path": str(cfg.db_path.resolve()),
            "storage_logs_dir": str(db.chat_logs_dir.resolve()),
            "public_chat_url": f"{tunnel_url}/chat" if tunnel_url else "",
            "public_admin_url": f"{tunnel_url}/login" if tunnel_url else "",
            "public_quick_url": f"{tunnel_url}/quick" if tunnel_url else "",
            "auto_reply_enabled": db.is_auto_reply_enabled(),
            "auth_enabled": bool(cfg.admin_password),
        }

    @app.post("/api/auto-reply-switch")
    async def toggle_auto_reply_switch(body: AutoReplySwitchRequest) -> dict[str, bool]:
        enabled = db.set_auto_reply_enabled(body.enabled)
        return {"auto_reply_enabled": enabled}

    # ==================== Admin Authentication ====================

    @app.get("/login", response_class=HTMLResponse)
    async def login_page() -> HTMLResponse:
        html_path = TEMPLATES_DIR / "login.html"
        return HTMLResponse(content=html_path.read_text(encoding="utf-8"))

    @app.post("/api/auth/login")
    async def admin_login(
        request: Request, response: Response, body: LoginRequest
    ) -> dict[str, Any]:
        client_ip = (
            request.headers.get("cf-connecting-ip")
            or (request.headers.get("x-forwarded-for") or "").split(",")[0].strip()
            or (request.client.host if request.client else "unknown")
        )
        now_ts = time.time()
        bucket = login_buckets[client_ip]
        while bucket and now_ts - bucket[0] > 300:
            bucket.popleft()
        if len(bucket) >= 10:
            raise HTTPException(status_code=429, detail="登录尝试过于频繁，请 5 分钟后再试")
        bucket.append(now_ts)

        if not cfg.admin_password:
            return {"ok": True, "auth_enabled": False}

        ok_user = hmac.compare_digest(body.username.strip(), cfg.admin_username)
        ok_pass = hmac.compare_digest(body.password, cfg.admin_password)
        if not (ok_user and ok_pass):
            raise HTTPException(status_code=401, detail="管理员账号或密码不正确")

        token = _make_session_token(cfg.admin_username)
        response.set_cookie(
            key=SESSION_COOKIE,
            value=token,
            max_age=7 * 86400,
            httponly=True,
            samesite="lax",
        )
        return {"ok": True, "username": cfg.admin_username}

    @app.post("/api/auth/logout")
    async def admin_logout(response: Response) -> dict[str, bool]:
        response.delete_cookie(key=SESSION_COOKIE)
        return {"ok": True}

    @app.post("/api/mode")
    async def update_mode(body: ModeUpdateRequest) -> dict[str, str]:
        cfg.reply_mode = body.reply_mode
        return {"reply_mode": cfg.reply_mode}

    # ==================== Simulator ====================

    @app.post("/api/simulate")
    async def simulate_reply(body: SimulateRequest) -> dict[str, Any]:
        result = await llm.generate_reply(body.message, history=body.history)
        return {
            "reply": result.reply,
            "should_handoff": result.should_handoff,
            "handoff_reason": result.handoff_reason,
            "confidence": result.confidence,
            "retrieved_knowledge": result.retrieved_knowledge,
            "retrieved_experience": result.retrieved_experience,
        }

    # ==================== Reply Review & Learning Loop ====================

    @app.get("/api/records")
    async def list_records(
        status: str | None = None, limit: int = 50
    ) -> dict[str, Any]:
        return {"records": db.list_reply_records(status=status, limit=limit)}

    @app.post("/api/records/{record_id}/action")
    async def action_record(
        record_id: int, body: RecordActionRequest
    ) -> dict[str, Any]:
        try:
            return await service.approve_and_send_record(
                record_id=record_id,
                final_reply=body.final_reply,
                send_to_wecom=body.send_to_wecom,
                save_to_experience=body.save_to_experience,
                note=body.note,
                tags=body.tags,
                trigger_handoff=body.trigger_handoff,
            )
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    # ==================== Persona, Knowledge & Experience Management ====================

    @app.get("/api/persona")
    async def get_persona() -> dict[str, str]:
        return {"content": kb.get_persona()}

    @app.put("/api/persona")
    async def update_persona(body: PersonaUpdateRequest) -> dict[str, str]:
        kb.save_persona(body.content)
        return {"status": "saved"}

    @app.get("/api/knowledge")
    async def list_knowledge() -> dict[str, Any]:
        return {
            "files": kb.list_knowledge_files(),
            "chunk_count": len(kb.chunks),
        }

    @app.post("/api/knowledge")
    async def save_knowledge(body: KnowledgeFileRequest) -> dict[str, Any]:
        saved_name = kb.save_knowledge_file(body.filename, body.content)
        return {"filename": saved_name, "chunk_count": len(kb.chunks)}

    @app.delete("/api/knowledge/{filename}")
    async def delete_knowledge(filename: str) -> dict[str, Any]:
        deleted = kb.delete_knowledge_file(filename)
        if not deleted:
            raise HTTPException(status_code=404, detail="文件不存在")
        return {"deleted": True, "chunk_count": len(kb.chunks)}

    @app.get("/api/experiences")
    async def list_experiences() -> dict[str, Any]:
        return {"experiences": kb.list_experiences()}

    @app.post("/api/experiences")
    async def create_experience(body: ExperienceCreateRequest) -> dict[str, Any]:
        item = kb.add_experience(
            question=body.question,
            good_reply=body.good_reply,
            bad_reply=body.bad_reply,
            tags=body.tags,
            note=body.note,
            source=body.source,
        )
        return {"experience": item.to_dict()}

    @app.delete("/api/experiences/{exp_id}")
    async def delete_experience(exp_id: str) -> dict[str, bool]:
        if not kb.delete_experience(exp_id):
            raise HTTPException(status_code=404, detail="经验条目不存在")
        return {"deleted": True}

    @app.post("/api/learn-from-chat")
    async def learn_from_chat(body: ChatLogExtractRequest) -> dict[str, Any]:
        try:
            return await llm.extract_from_chat_logs(
                body.raw_chat_logs, owner_name=body.owner_name
            )
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    # ==================== Public Customer AI Chat Page & API ====================

    @app.get("/chat", response_class=HTMLResponse)
    async def public_chat_page() -> HTMLResponse:
        html_path = TEMPLATES_DIR / "chat.html"
        return HTMLResponse(content=html_path.read_text(encoding="utf-8"))

    @app.get("/api/public/poll")
    async def public_chat_poll(
        session_id: str = Query(..., min_length=1),
        after_id: int = Query(default=0),
    ) -> dict[str, Any]:
        sid = session_id[:48]
        session = db.get_session(sid)
        msgs = db.get_chat_messages(sid, after_id=after_id, limit=100)
        return {
            "human_takeover": bool(session["human_takeover"]) if session else False,
            "takeover_reason": (session["takeover_reason"] if session else ""),
            "messages": msgs,
        }

    @app.post("/api/public/chat")
    async def public_chat_api(
        request: Request,
        session_id: str = Form(default="web-anon"),
        message: str = Form(default=""),
        source: str = Form(default="web"),
        history_json: str = Form(default="[]"),
        image: UploadFile | None = File(default=None),
    ) -> dict[str, Any]:
        # Per-IP sliding window rate limit: 25 requests per 5 minutes
        client_ip = (
            request.headers.get("cf-connecting-ip")
            or (request.headers.get("x-forwarded-for") or "").split(",")[0].strip()
            or (request.client.host if request.client else "unknown")
        )
        now_ts = time.time()
        bucket = rate_buckets[client_ip]
        while bucket and now_ts - bucket[0] > 300:
            bucket.popleft()
        if len(bucket) >= 25:
            raise HTTPException(
                status_code=429,
                detail="提问太频繁了，请稍等几分钟再继续，或直接私信湍流助理本人。",
            )
        bucket.append(now_ts)

        sid = (session_id or "web-anon").strip()[:48]
        text = (message or "").strip()
        images: list[tuple[str, bytes]] = []
        if image is not None:
            raw_bytes = await image.read()
            if len(raw_bytes) > 6 * 1024 * 1024:
                raise HTTPException(status_code=400, detail="图片不能超过 6MB，麻烦压缩后再发。")
            if raw_bytes:
                mime = image.content_type or "image/jpeg"
                if not mime.startswith("image/"):
                    mime = "image/jpeg"
                images.append((mime, raw_bytes))

        if not text and not images:
            raise HTTPException(status_code=400, detail="请输入问题或上传一张截图。")

        display_q = f"[含截图] {text}" if (images and text) else (text or "[客户上传了一张截图]")
        ch = source.strip().lower()
        if ch not in {"web", "wecom", "xhs_dm", "xhs_shop"}:
            ch = "web"
        session = db.ensure_session(sid, channel=ch)
        customer_msg = db.add_chat_message(
            session_id=sid,
            sender="customer",
            content=display_q,
            channel=ch,
            has_image=bool(images),
        )

        # Master Auto-Reply Switch check: if owner paused global auto-reply, lock for human & do NOT call LLM
        if not db.is_auto_reply_enabled():
            pause_reply = "收到，当前已切为我本人直接接待，看到消息第一时间在这里回你。"
            was_takeover = bool(session["human_takeover"])
            if was_takeover:
                return {
                    "reply": "",
                    "should_handoff": True,
                    "human_takeover": True,
                    "queued_for_human": True,
                    "customer_msg_id": customer_msg["id"],
                    "bot_msg_id": customer_msg["id"],
                }
            bot_msg = db.add_chat_message(
                session_id=sid,
                sender="ai",
                content=pause_reply,
                channel=ch,
                should_handoff=True,
                handoff_reason="全局自动回复总开关已暂停",
            )
            return {
                "reply": pause_reply,
                "should_handoff": True,
                "human_takeover": True,
                "queued_for_human": False,
                "customer_msg_id": customer_msg["id"],
                "bot_msg_id": bot_msg["id"],
            }

        # CRITICAL HUMAN-TAKEOVER GUARD:
        # When owner has taken over (or session is locked for auth-code/human handoff),
        # AI stays completely silent and routes the message straight to owner's /admin takeover window!
        if session["human_takeover"]:
            return {
                "reply": "",
                "should_handoff": True,
                "human_takeover": True,
                "queued_for_human": True,
                "customer_msg_id": customer_msg["id"],
                "bot_msg_id": customer_msg["id"],
            }

        # Pull real conversation history from our unified chat archive
        prior_msgs = db.get_chat_messages(sid, limit=20)
        history = [
            {
                "role": "user" if m["sender"] == "customer" else "assistant",
                "content": m["content"],
            }
            for m in prior_msgs[:-1][-8:]
        ]

        prompt_text = (
            text
            if text
            else "客户发了一张截图，请结合截图里的具体内容，以湍流助理本人的简短直接口吻给出针对性回复。"
        )
        result = await llm.generate_reply(
            prompt_text, history=history, images=images or None
        )

        bot_msg = db.add_chat_message(
            session_id=sid,
            sender="ai",
            content=result.reply,
            channel=ch,
            should_handoff=result.should_handoff,
            handoff_reason=result.handoff_reason,
        )

        rec_msgid = f"web-{uuid.uuid4().hex[:12]}"
        db.upsert_reply_record(
            msgid=rec_msgid,
            open_kfid="web:public_chat",
            external_userid=sid,
            customer_text=display_q,
            ai_reply=result.reply,
            final_reply=result.reply,
            status="handoff" if result.should_handoff else "sent_auto",
            should_handoff=result.should_handoff,
            handoff_reason=result.handoff_reason,
            retrieved_knowledge=result.retrieved_knowledge,
            retrieved_experience=result.retrieved_experience,
        )
        return {
            "reply": result.reply,
            "should_handoff": result.should_handoff,
            "human_takeover": False,
            "needs_human": result.should_handoff,
            "queued_for_human": False,
            "customer_msg_id": customer_msg["id"],
            "bot_msg_id": bot_msg["id"],
        }

    # ==================== Chat Archive & Live Human Takeover API (Local Only) ====================

    @app.get("/api/sessions")
    async def list_chat_sessions(
        search: str = "",
        only_takeover: bool = False,
        channel: str = "",
        limit: int = 100,
    ) -> dict[str, Any]:
        return {
            "sessions": db.list_sessions(
                search=search,
                only_takeover=only_takeover,
                channel=channel,
                limit=limit,
            ),
            "stats": db.get_chat_stats(),
            "channel_counts": db.get_channel_counts(),
        }

    # ==================== Multi-Channel Hub & AI Copilot API ====================

    CHANNEL_URLS: dict[str, str] = {
        "xhs_shop": "https://ark.xiaohongshu.com/app-im/chat",
        "xhs_dm": "https://pro.xiaohongshu.com",
        "wecom_client": "https://work.weixin.qq.com/wework_admin/loginpage_wx",
        "wecom_admin": "https://work.weixin.qq.com/wework_admin/loginpage_wx",
    }

    def _launch_local_target(target: str) -> tuple[bool, str, str]:
        """Safely launch an official local app or official web login window (zero hacks)."""
        sys_name = platform.system().lower()
        fallback_url = CHANNEL_URLS.get(target, "https://ark.xiaohongshu.com")
        desktop = Path.home() / "Desktop"

        if sys_name == "windows":
            # Prefer official installed apps / Desktop shortcuts when available
            shortcut_candidates: dict[str, list[Path]] = {
                "xhs_shop": [desktop / "千帆客服工作台.lnk"],
                "xhs_dm": [desktop / "小红书私信通.lnk"],
                "wecom_client": [
                    Path(r"C:\Program Files (x86)\WXWork\WXWork.exe"),
                    Path(r"C:\Program Files\WXWork\WXWork.exe"),
                    desktop / "企业微信.lnk",
                ],
                "wecom_admin": [],
            }
            for cand in shortcut_candidates.get(target, []):
                if cand.exists():
                    try:
                        os.startfile(str(cand))  # type: ignore[attr-defined]
                        return True, f"已唤起本机官方窗口：{cand.name}", fallback_url
                    except Exception:
                        pass

            # Fallback: open official login URL in standalone Chrome/Edge app window (preserves login cookies)
            browsers = [
                Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "Google/Chrome/Application/chrome.exe",
                Path(os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")) / "Google/Chrome/Application/chrome.exe",
                Path(os.environ.get("LOCALAPPDATA", "")) / "Google/Chrome/Application/chrome.exe",
                Path(os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")) / "Microsoft/Edge/Application/msedge.exe",
                Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "Microsoft/Edge/Application/msedge.exe",
            ]
            for b in browsers:
                if b.exists():
                    subprocess.Popen(
                        [str(b), f"--app={fallback_url}", "--window-size=1180,820"],
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                    )
                    return True, f"已通过独立应用窗口打开官方页面", fallback_url
            try:
                os.startfile(fallback_url)  # type: ignore[attr-defined]
                return True, "已用默认浏览器打开官方页面", fallback_url
            except Exception:
                return False, "未能拉起本机窗口，请使用网页打开", fallback_url

        if sys_name == "darwin":
            mac_apps: dict[str, list[str]] = {
                "wecom_client": ["/Applications/企业微信.app", "/Applications/WeCom.app"],
            }
            for app_path in mac_apps.get(target, []):
                if Path(app_path).exists():
                    subprocess.Popen(["open", app_path])
                    return True, f"已唤起 macOS 客户端：{Path(app_path).name}", fallback_url
            subprocess.Popen(["open", fallback_url])
            return True, "已在 macOS 浏览器打开官方窗口", fallback_url

        return False, "请直接使用官方链接打开", fallback_url

    @app.post("/api/channels/open")
    async def open_channel_window(request: Request, body: ChannelOpenRequest) -> dict[str, Any]:
        # Only launch OS desktop windows when requested from localhost; remote/mobile opens fallback_url in browser
        host = (request.headers.get("host") or "").split(":")[0].lower()
        is_local = host in {"127.0.0.1", "localhost"} and not request.headers.get("cf-connecting-ip")

        targets = ["xhs_shop", "xhs_dm", "wecom_client"] if body.target == "all" else [body.target]
        if not is_local:
            urls = [CHANNEL_URLS[t] for t in targets if t in CHANNEL_URLS]
            return {
                "launched_locally": False,
                "message": "当前为远程/手机访问，将在浏览器中打开官方登录页",
                "urls": urls,
            }

        results = []
        for t in targets:
            ok, msg, url = _launch_local_target(t)
            results.append({"target": t, "ok": ok, "message": msg, "url": url})
        return {
            "launched_locally": True,
            "message": "、".join(r["message"] for r in results),
            "results": results,
            "urls": [r["url"] for r in results],
        }

    @app.post("/api/copilot/reply")
    async def copilot_generate_reply(
        channel: str = Form(default="xhs_shop"),
        customer_name: str = Form(default=""),
        message: str = Form(default=""),
        save_archive: bool = Form(default=True),
        image: UploadFile | None = File(default=None),
    ) -> dict[str, Any]:
        ch = channel.strip().lower()
        if ch not in {"web", "wecom", "xhs_dm", "xhs_shop"}:
            ch = "xhs_shop"
        text = (message or "").strip()
        images: list[tuple[str, bytes]] = []
        if image is not None:
            raw_bytes = await image.read()
            if len(raw_bytes) > 6 * 1024 * 1024:
                raise HTTPException(status_code=400, detail="图片不能超过 6MB")
            if raw_bytes:
                mime = image.content_type or "image/jpeg"
                if not mime.startswith("image/"):
                    mime = "image/jpeg"
                images.append((mime, raw_bytes))
        if not text and not images:
            raise HTTPException(status_code=400, detail="请粘贴客户消息或聊天截图")

        ch_names = {
            "xhs_shop": "小红书店铺(千帆)",
            "xhs_dm": "小红书私信(私信通)",
            "wecom": "企业微信",
            "web": "网页会员",
        }
        prompt = (
            text
            if text
            else f"这是来自{ch_names[ch]}的客户聊天截图，请直接看懂客户最后问的问题，以湍流助理本人的简短直接口吻给出可直接复制回复的纯文本答案。"
        )
        result = await llm.generate_reply(prompt, history=[], images=images or None)

        if save_archive:
            label = customer_name.strip() or f"{ch_names[ch]}副驾驶"
            sid = f"copilot-{ch}-{int(time.time()) // 3600}"
            db.ensure_session(sid, channel=ch, customer_label=label)
            display_q = f"[副驾驶含图] {text}" if (images and text) else (text or "[副驾驶截图]")
            db.add_chat_message(
                session_id=sid,
                sender="customer",
                content=display_q,
                channel=ch,
                has_image=bool(images),
            )
            db.add_chat_message(
                session_id=sid,
                sender="ai",
                content=result.reply,
                channel=ch,
                should_handoff=result.should_handoff,
                handoff_reason=result.handoff_reason,
            )

        return {
            "reply": result.reply,
            "should_handoff": result.should_handoff,
            "handoff_reason": result.handoff_reason,
            "channel": ch,
        }

    # ==================== Mobile Quick Voice + Paste Copilot ====================

    @app.get("/quick", response_class=HTMLResponse)
    async def quick_mobile_page() -> HTMLResponse:
        html_path = TEMPLATES_DIR / "quick.html"
        return HTMLResponse(content=html_path.read_text(encoding="utf-8"))

    @app.post("/api/quick/ask")
    async def quick_mobile_ask(
        message: str = Form(default=""),
        audio: UploadFile | None = File(default=None),
        image: UploadFile | None = File(default=None),
    ) -> dict[str, Any]:
        # Respect the Launcher's Master API Switch
        if not db.is_auto_reply_enabled():
            raise HTTPException(
                status_code=503,
                detail="API 状态当前已关闭，请先在桌面启动器打开 API 开关后再提问。",
            )

        text = (message or "").strip()
        audio_tuple: tuple[str, bytes] | None = None
        if audio is not None:
            raw_audio = await audio.read()
            if len(raw_audio) > 15 * 1024 * 1024:
                raise HTTPException(status_code=400, detail="语音文件不能超过 15MB")
            if raw_audio:
                audio_tuple = (audio.content_type or "audio/webm", raw_audio)

        images: list[tuple[str, bytes]] = []
        if image is not None:
            raw_img = await image.read()
            if len(raw_img) > 6 * 1024 * 1024:
                raise HTTPException(status_code=400, detail="图片不能超过 6MB")
            if raw_img:
                mime = image.content_type or "image/jpeg"
                if not mime.startswith("image/"):
                    mime = "image/jpeg"
                images.append((mime, raw_img))

        if not text and audio_tuple is None and not images:
            raise HTTPException(status_code=400, detail="请粘贴问题、发一段语音或上传截图")

        transcript, result = await llm.generate_quick_reply(
            text=text,
            audio=audio_tuple,
            images=images or None,
        )

        # Log every quick Q&A into configured storage directory (grouped by date)
        day_key = time.strftime("%Y-%m-%d", time.localtime())
        sid = f"quick-{day_key}"
        db.ensure_session(sid, channel="quick", customer_label=f"手机快速问答 · {day_key}")
        q_pieces = []
        if audio_tuple is not None:
            q_pieces.append(f"[语音] {transcript}" if transcript else "[语音输入]")
        if text:
            q_pieces.append(text)
        if images:
            q_pieces.append("[含截图]")
        display_q = " ".join(q_pieces) or "[快速提问]"

        db.add_chat_message(
            session_id=sid,
            sender="customer",
            content=display_q,
            channel="quick",
            has_image=bool(images),
        )
        db.add_chat_message(
            session_id=sid,
            sender="ai",
            content=result.reply,
            channel="quick",
            should_handoff=result.should_handoff,
            handoff_reason=result.handoff_reason,
        )

        return {
            "transcript": transcript,
            "question": display_q,
            "reply": result.reply,
            "should_handoff": result.should_handoff,
            "handoff_reason": result.handoff_reason,
        }

    @app.get("/api/quick/recent")
    async def quick_mobile_recent(limit: int = 10) -> dict[str, Any]:
        sessions = db.list_sessions(channel="quick", limit=5)
        items: list[dict[str, Any]] = []
        for s in sessions:
            msgs = db.get_chat_messages(s["session_id"], limit=60)
            pending_q = ""
            for m in msgs:
                if m["sender"] == "customer":
                    pending_q = m["content"]
                elif m["sender"] == "ai" and pending_q:
                    items.append(
                        {
                            "question": pending_q,
                            "reply": m["content"],
                            "created_at": m["created_at"],
                            "handoff_reason": m["handoff_reason"],
                        }
                    )
                    pending_q = ""
        items.sort(key=lambda x: x["created_at"], reverse=True)
        return {
            "api_enabled": db.is_auto_reply_enabled(),
            "items": items[:limit],
        }

    @app.get("/api/sessions/export", response_class=PlainTextResponse)
    async def export_chat_sessions() -> PlainTextResponse:
        md = db.export_all_chats_markdown()
        return PlainTextResponse(
            content=md,
            headers={
                "Content-Disposition": 'attachment; filename="turbulab_chat_archive.md"'
            },
        )

    @app.get("/api/sessions/{session_id}/messages")
    async def get_session_messages(
        session_id: str, after_id: int = 0
    ) -> dict[str, Any]:
        session = db.get_session(session_id)
        if not session:
            raise HTTPException(status_code=404, detail="会话不存在")
        db.mark_session_read(session_id)
        return {
            "session": db.get_session(session_id),
            "messages": db.get_chat_messages(session_id, after_id=after_id, limit=300),
        }

    @app.post("/api/sessions/{session_id}/takeover")
    async def toggle_session_takeover(
        session_id: str, body: TakeoverRequest
    ) -> dict[str, Any]:
        updated = db.set_session_takeover(
            session_id, active=body.active, reason=body.reason or ("人工主动接管" if body.active else "")
        )
        return {"session": updated}

    @app.post("/api/sessions/{session_id}/reply")
    async def send_human_takeover_reply(
        session_id: str, body: HumanReplyRequest
    ) -> dict[str, Any]:
        text = body.content.strip()
        if not text:
            raise ValueError("回复内容不能为空")
        # Automatically keep session in human takeover when owner replies directly
        db.set_session_takeover(session_id, active=True, reason="湍流助理本人已接管")
        msg = db.add_chat_message(
            session_id=session_id,
            sender="human",
            content=text,
            channel="web",
        )
        learned_exp = None
        if body.save_to_experience and body.question_context.strip():
            learned_exp = kb.add_experience(
                question=body.question_context.strip(),
                good_reply=text,
                source="human_takeover",
            )
        return {
            "message": msg,
            "session": db.get_session(session_id),
            "experience": learned_exp.to_dict() if learned_exp else None,
        }

    # ==================== Admin Web UI ====================

    @app.get("/", response_class=HTMLResponse)
    @app.get("/admin", response_class=HTMLResponse)
    async def admin_page() -> HTMLResponse:
        html_path = TEMPLATES_DIR / "admin.html"
        return HTMLResponse(content=html_path.read_text(encoding="utf-8"))

    return app


app = create_app()

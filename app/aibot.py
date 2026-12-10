"""WeCom Intelligent Robot (智能机器人 API 模式) support:
1. WebSocket Long-Connection mode (wss://openws.work.weixin.qq.com) - no public IP needed!
2. HTTP Callback mode (/wecom/aibot/callback) with JSON encrypt + response_url async reply.
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import re
import time
import uuid
from typing import Any

import httpx
import websockets
from Crypto.Cipher import AES

from app.config import Settings
from app.crypto import WeComCrypto
from app.db import AgentDB
from app.llm_agent import LLMAgent

logger = logging.getLogger("wecom-aibot")

_MENTION_PREFIX_RE = re.compile(r"^(?:@\S+\s+)+")


def _detect_image_mime(data: bytes) -> str:
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data.startswith(b"RIFF") and data[8:12] == b"WEBP":
        return "image/webp"
    if data.startswith(b"GIF8"):
        return "image/gif"
    return "image/jpeg"


def _decrypt_aibot_media(ciphertext: bytes, aeskey: str) -> bytes:
    if not aeskey:
        return ciphertext
    key_bytes = aeskey.encode("utf-8")
    if len(key_bytes) == 43:
        key_bytes = base64.b64decode(aeskey + "=")
    elif len(key_bytes) == 44 and aeskey.endswith("="):
        key_bytes = base64.b64decode(aeskey)
    if len(key_bytes) != 32:
        raise ValueError(f"Unsupported aeskey length: {len(key_bytes)}")
    iv = key_bytes[:16]
    cipher = AES.new(key_bytes, AES.MODE_CBC, iv)
    decrypted = cipher.decrypt(ciphertext)
    pad = decrypted[-1]
    if 1 <= pad <= 32 and decrypted[-pad:] == bytes([pad]) * pad:
        return decrypted[:-pad]
    return decrypted


async def _fetch_aibot_images(body: dict[str, Any]) -> list[tuple[str, bytes]]:
    targets: list[tuple[str, str]] = []
    msgtype = str(body.get("msgtype") or "")
    if msgtype == "image":
        img = body.get("image") or {}
        if img.get("url"):
            targets.append((str(img["url"]), str(img.get("aeskey") or "")))
    elif msgtype == "mixed":
        for item in (body.get("mixed") or {}).get("msg_item") or []:
            if item.get("msgtype") == "image":
                img = item.get("image") or {}
                if img.get("url"):
                    targets.append((str(img["url"]), str(img.get("aeskey") or "")))

    results: list[tuple[str, bytes]] = []
    if not targets:
        return results
    async with httpx.AsyncClient(timeout=20.0, trust_env=False) as client:
        for url, aeskey in targets[:3]:
            try:
                resp = await client.get(url)
                resp.raise_for_status()
                raw = resp.content
                data = _decrypt_aibot_media(raw, aeskey) if aeskey else raw
                results.append((_detect_image_mime(data), data))
            except Exception as exc:
                logger.warning("Failed to fetch/decrypt AI Bot image: %s", exc)
    return results


def clean_aibot_text(raw_text: str) -> str:
    """Strips leading @BotName mention from group messages."""
    return _MENTION_PREFIX_RE.sub("", (raw_text or "").strip()).strip()


def extract_aibot_message(body: dict[str, Any]) -> tuple[str, bool]:
    msgtype = str(body.get("msgtype") or "")
    if msgtype == "text":
        raw = str((body.get("text") or {}).get("content") or "")
        return clean_aibot_text(raw), True
    if msgtype == "mixed":
        items = (body.get("mixed") or {}).get("msg_item") or []
        texts = [
            str((item.get("text") or {}).get("content") or "")
            for item in items
            if item.get("msgtype") == "text"
        ]
        joined = clean_aibot_text(" ".join(texts))
        return (joined or "[混合图文消息]"), bool(joined)
    if msgtype == "image":
        return "[图片消息]", False
    if msgtype == "voice":
        return "[语音消息]", False
    if msgtype == "file":
        return "[文件消息]", False
    return f"[{msgtype or '未知消息'}]", False


class WeComAIBotHandler:
    """Shared message processor for both WebSocket and HTTP AI Bot callbacks."""

    def __init__(self, *, settings: Settings, db: AgentDB, llm: LLMAgent) -> None:
        self.settings = settings
        self.db = db
        self.llm = llm

    async def handle_message_payload(self, body: dict[str, Any]) -> str | None:
        """Processes an incoming AI Bot message payload and returns the reply text (or None if duplicate)."""
        msgid = str(body.get("msgid") or f"aibot-{uuid.uuid4().hex[:12]}")
        aibotid = str(body.get("aibotid") or self.settings.wecom_aibot_bot_id or "aibot")
        chatid = str(body.get("chatid") or "")
        sender = str((body.get("from") or {}).get("userid") or "unknown_user")
        session_key = chatid or sender

        content, is_text = extract_aibot_message(body)
        if not content:
            return None

        is_new = self.db.mark_msg_if_new(
            msgid=msgid,
            open_kfid=f"aibot:{aibotid}",
            external_userid=session_key,
            origin=3,
            msgtype=str(body.get("msgtype") or "text"),
            content=content,
            send_time=int(time.time()),
        )
        if not is_new:
            return None

        self.db.append_turn(f"aibot:{aibotid}", session_key, "user", content, "aibot_user")
        archive_sid = f"wecom-{session_key}"
        self.db.add_chat_message(
            session_id=archive_sid,
            sender="customer",
            content=content,
            channel="wecom_aibot",
            has_image=(not is_text),
        )

        if not self.db.is_auto_reply_enabled():
            pause_reply = "收到，当前已暂停自动回复，待我本人看到后直接回您。"
            self.db.add_chat_message(
                session_id=archive_sid,
                sender="ai",
                content=pause_reply,
                channel="wecom_aibot",
                should_handoff=True,
                handoff_reason="全局自动回复总开关已暂停",
            )
            return pause_reply

        images = await _fetch_aibot_images(body)
        if not is_text and not images:
            reply_text = "收到，这边没能加载出你发的附件，方便直接打字说下问题或把关键信息发我吗？"
            self.db.add_chat_message(
                session_id=archive_sid,
                sender="ai",
                content=reply_text,
                channel="wecom_aibot",
                should_handoff=True,
                handoff_reason="非文本消息未能解析",
            )
            self.db.upsert_reply_record(
                msgid=msgid,
                open_kfid=f"aibot:{aibotid}",
                external_userid=session_key,
                customer_text=content,
                ai_reply=reply_text,
                final_reply=reply_text,
                status="handoff",
                should_handoff=True,
                handoff_reason="非文本消息未能解析",
            )
            return reply_text

        prompt_text = (
            "客户发了一张截图，请结合截图里的具体文字和画面内容，用你简短直接的微信客服风格给出针对性回复。"
            if (not is_text and images)
            else content
        )
        history = self.db.get_recent_turns(
            f"aibot:{aibotid}", session_key, limit=self.settings.history_turns
        )
        result = await self.llm.generate_reply(prompt_text, history=history, images=images or None)

        self.db.append_turn(
            f"aibot:{aibotid}", session_key, "assistant", result.reply, "aibot_ai"
        )
        self.db.add_chat_message(
            session_id=archive_sid,
            sender="ai",
            content=result.reply,
            channel="wecom_aibot",
            should_handoff=result.should_handoff,
            handoff_reason=result.handoff_reason,
        )
        self.db.upsert_reply_record(
            msgid=msgid,
            open_kfid=f"aibot:{aibotid}",
            external_userid=session_key,
            customer_text=content,
            ai_reply=result.reply,
            final_reply=result.reply,
            status="handoff" if result.should_handoff else "sent_auto",
            should_handoff=result.should_handoff,
            handoff_reason=result.handoff_reason,
            retrieved_knowledge=result.retrieved_knowledge,
            retrieved_experience=result.retrieved_experience,
        )
        return result.reply

    async def reply_via_response_url(self, response_url: str, content: str) -> None:
        if not response_url or not content:
            return
        payload = {
            "msgtype": "markdown",
            "markdown": {"content": content},
        }
        async with httpx.AsyncClient(timeout=15.0) as client:
            resp = await client.post(response_url, json=payload)
            if resp.status_code >= 400:
                logger.error(
                    "AI Bot response_url failed: status=%s body=%s",
                    resp.status_code,
                    resp.text[:300],
                )


class WeComAIBotWSClient:
    """Persistent WebSocket client for WeCom Intelligent Robot (长连接模式)."""

    def __init__(self, *, settings: Settings, handler: WeComAIBotHandler) -> None:
        self.settings = settings
        self.handler = handler
        self._stop_event = asyncio.Event()
        self._task: asyncio.Task[None] | None = None
        self.connected: bool = False
        self.last_error: str = ""

    def start(self) -> None:
        if not self.settings.aibot_ws_configured:
            return
        if self._task is None or self._task.done():
            self._stop_event.clear()
            self._task = asyncio.create_task(self._run_loop())

    async def stop(self) -> None:
        self._stop_event.set()
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None
        self.connected = False

    async def _run_loop(self) -> None:
        backoff = 1.0
        while not self._stop_event.is_set():
            try:
                await self._connect_once()
                backoff = 1.0
            except asyncio.CancelledError:
                break
            except Exception as exc:
                self.connected = False
                self.last_error = str(exc)
                logger.warning(
                    "WeCom AI Bot WebSocket disconnected (%s); reconnecting in %.1fs...",
                    exc,
                    backoff,
                )
                try:
                    await asyncio.wait_for(self._stop_event.wait(), timeout=backoff)
                except asyncio.TimeoutError:
                    pass
                backoff = min(backoff * 2.0, 30.0)

    async def _connect_once(self) -> None:
        ws_url = self.settings.wecom_aibot_ws_url
        logger.info("Connecting to WeCom AI Bot WebSocket: %s", ws_url)
        async with websockets.connect(ws_url, ping_interval=None) as ws:
            sub_req_id = f"sub-{uuid.uuid4().hex[:10]}"
            await ws.send(
                json.dumps(
                    {
                        "cmd": "aibot_subscribe",
                        "headers": {"req_id": sub_req_id},
                        "body": {
                            "bot_id": self.settings.wecom_aibot_bot_id,
                            "secret": self.settings.wecom_aibot_secret,
                        },
                    },
                    ensure_ascii=False,
                )
            )
            ack_raw = await asyncio.wait_for(ws.recv(), timeout=15.0)
            ack = json.loads(ack_raw)
            if ack.get("errcode", 0) != 0:
                raise RuntimeError(
                    f"aibot_subscribe failed: errcode={ack.get('errcode')} errmsg={ack.get('errmsg')}"
                )
            self.connected = True
            self.last_error = ""
            logger.info("WeCom AI Bot WebSocket subscribed successfully!")

            ping_task = asyncio.create_task(self._heartbeat(ws))
            try:
                async for raw_frame in ws:
                    if self._stop_event.is_set():
                        break
                    try:
                        frame = json.loads(raw_frame)
                    except json.JSONDecodeError:
                        continue
                    if frame.get("cmd") == "aibot_msg_callback":
                        logger.info("Received WeCom AI Bot message frame: req_id=%s", (frame.get("headers") or {}).get("req_id"))
                        asyncio.create_task(self._handle_ws_callback(ws, frame))
                    elif frame.get("cmd") not in (None, "pong"):
                        logger.info("Received WeCom WS frame: %s", str(frame)[:300])
            finally:
                ping_task.cancel()
                self.connected = False

    async def _heartbeat(self, ws: Any) -> None:
        while not self._stop_event.is_set():
            await asyncio.sleep(30)
            try:
                await ws.send(
                    json.dumps(
                        {
                            "cmd": "ping",
                            "headers": {"req_id": f"ping-{uuid.uuid4().hex[:8]}"},
                        }
                    )
                )
            except Exception:
                break

    async def _handle_ws_callback(self, ws: Any, frame: dict[str, Any]) -> None:
        req_id = str((frame.get("headers") or {}).get("req_id") or "")
        body = frame.get("body") or {}
        stream_id = f"stream-{uuid.uuid4().hex[:12]}"
        t_first = time.monotonic()

        # Send immediate typing/thinking frame
        if req_id:
            try:
                await ws.send(
                    json.dumps(
                        {
                            "cmd": "aibot_respond_msg",
                            "headers": {"req_id": req_id},
                            "body": {
                                "msgtype": "stream",
                                "stream": {
                                    "id": stream_id,
                                    "finish": False,
                                    "content": "收到，正在看...",
                                },
                            },
                        },
                        ensure_ascii=False,
                    )
                )
            except Exception as exc:
                logger.warning("Failed sending initial stream frame: %s", exc)

        try:
            reply_text = await self.handler.handle_message_payload(body)
        except Exception as exc:
            logger.exception("Error generating AI Bot reply: %s", exc)
            reply_text = "刚刚稍微卡了一下，麻烦再发一次试试。"

        # Ensure at least 0.6s gap between initial and final stream frame so WeCom never drops the final frame
        elapsed = time.monotonic() - t_first
        if elapsed < 0.6:
            await asyncio.sleep(0.6 - elapsed)

        final_text = reply_text or "已收到。"
        if req_id:
            await ws.send(
                json.dumps(
                    {
                        "cmd": "aibot_respond_msg",
                        "headers": {"req_id": req_id},
                        "body": {
                            "msgtype": "stream",
                            "stream": {
                                "id": stream_id,
                                "finish": True,
                                "content": final_text,
                            },
                        },
                    },
                    ensure_ascii=False,
                )
            )


def build_encrypted_aibot_json_reply(
    crypto: WeComCrypto, plain_payload: dict[str, Any], nonce: str
) -> dict[str, Any]:
    """Packs a passive encrypted JSON reply for WeCom AI Bot HTTP callback."""
    ts = str(int(time.time()))
    enc = crypto.encrypt(json.dumps(plain_payload, ensure_ascii=False))
    sig = crypto.compute_signature(ts, nonce, enc)
    return {
        "encrypt": enc,
        "msgsignature": sig,
        "timestamp": int(ts),
        "nonce": nonce,
    }

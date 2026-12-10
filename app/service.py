"""Core orchestration service for WeCom KF sync, auto/draft replies, handoff, and human reply capture."""

from __future__ import annotations

import logging
import time
from typing import Any

from app.config import Settings
from app.crypto import CallbackEvent
from app.db import AgentDB
from app.knowledge import KnowledgeBase
from app.llm_agent import LLMAgent
from app.wecom_client import WeComAPIError, WeComKFClient

logger = logging.getLogger("wecom-kf-agent")


def extract_message_text(msg: dict[str, Any]) -> tuple[str, bool]:
    """Returns (content_text, is_text_msg)."""
    msgtype = msg.get("msgtype", "")
    if msgtype == "text":
        return str((msg.get("text") or {}).get("content") or "").strip(), True
    if msgtype == "image":
        return "[客户发送了一张图片]", False
    if msgtype == "voice":
        return "[客户发送了一条语音]", False
    if msgtype == "file":
        return "[客户发送了一个文件]", False
    if msgtype == "video":
        return "[客户发送了一段视频]", False
    if msgtype == "location":
        loc = msg.get("location") or {}
        return f"[客户发送了位置：{loc.get('name') or loc.get('address') or ''}]", False
    if msgtype == "event":
        ev = (msg.get("event") or {}).get("event_type", "")
        return f"[系统事件:{ev}]", False
    return f"[非文本消息:{msgtype}]", False


class WeComKFService:
    def __init__(
        self,
        *,
        settings: Settings,
        db: AgentDB,
        kb: KnowledgeBase,
        llm: LLMAgent,
        wecom: WeComKFClient | None,
    ) -> None:
        self.settings = settings
        self.db = db
        self.kb = kb
        self.llm = llm
        self.wecom = wecom

    async def process_callback_event(self, event: CallbackEvent) -> int:
        """Pulls all incremental messages for the callback's open_kfid and handles them."""
        if not self.wecom:
            logger.warning("WeCom client not configured; skipping callback sync.")
            return 0

        open_kfid = event.open_kfid
        if not open_kfid:
            logger.warning("Callback event missing open_kfid: %s", event)
            return 0

        cursor = self.db.get_cursor(open_kfid)
        is_first_sync = not bool(cursor)
        callback_token = event.token
        processed_count = 0

        while True:
            resp = await self.wecom.sync_msg(
                open_kfid=open_kfid,
                cursor=cursor,
                token=callback_token,
                limit=1000,
            )
            # Callback token only needs to be passed on the first page
            callback_token = ""
            next_cursor = resp.get("next_cursor") or ""
            msg_list = resp.get("msg_list") or []

            for msg in msg_list:
                handled = await self._handle_single_msg(
                    msg=msg,
                    default_open_kfid=open_kfid,
                    is_first_sync=is_first_sync,
                )
                if handled:
                    processed_count += 1

            if next_cursor:
                cursor = next_cursor
                self.db.set_cursor(open_kfid, cursor)

            if resp.get("has_more", 0) != 1:
                break

        return processed_count

    async def _handle_single_msg(
        self,
        *,
        msg: dict[str, Any],
        default_open_kfid: str,
        is_first_sync: bool,
    ) -> bool:
        msgid = str(msg.get("msgid") or "")
        if not msgid:
            return False

        open_kfid = str(msg.get("open_kfid") or default_open_kfid)
        external_userid = str(msg.get("external_userid") or "")
        origin = int(msg.get("origin") or 0)
        msgtype = str(msg.get("msgtype") or "")
        send_time = int(msg.get("send_time") or int(time.time()))
        content, is_text = extract_message_text(msg)

        is_new = self.db.mark_msg_if_new(
            msgid=msgid,
            open_kfid=open_kfid,
            external_userid=external_userid,
            origin=origin,
            msgtype=msgtype,
            content=content,
            send_time=send_time,
        )
        if not is_new:
            return False

        # Handle enter_session system event (origin == 4): send 3-button quick welcome menu
        if origin == 4 or msgtype == "event":
            ev = msg.get("event") or {}
            if (
                ev.get("event_type") == "enter_session"
                and ev.get("welcome_code")
                and self.wecom
                and (int(time.time()) - send_time) <= self.settings.max_message_age_seconds
            ):
                try:
                    await self.wecom.send_welcome_menu(welcome_code=str(ev["welcome_code"]))
                    logger.info("Sent welcome msgmenu for enter_session (kfid=%s)", open_kfid)
                except WeComAPIError as exc:
                    logger.warning("Failed sending welcome msgmenu: %s", exc)
            return False

        if not external_userid:
            return False

        # origin == 5: Human servicer (YOU) replied in WeCom client!
        # Automatically capture your real reply as a learning candidate!
        if origin == 5:
            if is_text and content:
                last_customer_q = self.db.get_last_customer_message(
                    open_kfid, external_userid
                )
                self.db.append_turn(
                    open_kfid, external_userid, "assistant", content, "wecom_human"
                )
                if last_customer_q:
                    self.db.upsert_reply_record(
                        msgid=msgid,
                        open_kfid=open_kfid,
                        external_userid=external_userid,
                        customer_text=last_customer_q,
                        ai_reply="",
                        final_reply=content,
                        status="human_captured",
                    )
            return True

        # origin == 3: Message sent by external WeChat customer
        if origin != 3:
            return False

        self.db.append_turn(open_kfid, external_userid, "user", content, "customer")

        # Safeguard: never auto-reply to stale historical messages on initial sync
        age_seconds = int(time.time()) - send_time
        if age_seconds > self.settings.max_message_age_seconds:
            logger.info(
                "Skipping stale message %s (age=%ss, first_sync=%s)",
                msgid,
                age_seconds,
                is_first_sync,
            )
            self.db.upsert_reply_record(
                msgid=msgid,
                open_kfid=open_kfid,
                external_userid=external_userid,
                customer_text=content,
                ai_reply="",
                final_reply="",
                status="ignored",
                handoff_reason=f"历史消息跳过自动回复（距今 {age_seconds} 秒）",
            )
            return True

        # Check WeCom session state: do NOT interrupt if already handled by human (state == 3)
        if self.wecom:
            try:
                state_info = await self.wecom.get_service_state(
                    open_kfid=open_kfid, external_userid=external_userid
                )
                if state_info.get("service_state") == 3:
                    logger.info(
                        "Session %s is currently handled by human servicer; skipping AI reply.",
                        external_userid,
                    )
                    self.db.upsert_reply_record(
                        msgid=msgid,
                        open_kfid=open_kfid,
                        external_userid=external_userid,
                        customer_text=content,
                        ai_reply="",
                        final_reply="",
                        status="ignored",
                        handoff_reason="当前会话正在由人工接待，AI 保持静默",
                    )
                    return True
            except WeComAPIError as exc:
                logger.warning("Failed to query service_state: %s", exc)

        # Non-text customer messages (image/voice/file) -> draft or handoff
        if not is_text:
            reply_text = "收到您发的内容了，我这边先安排人工同事查看一下，马上回复您哈。"
            status = "draft" if self.settings.reply_mode == "draft" else "handoff"
            if self.settings.reply_mode == "auto" and self.wecom:
                await self._send_and_handoff(
                    open_kfid=open_kfid,
                    external_userid=external_userid,
                    reply_text=reply_text,
                )
            self.db.upsert_reply_record(
                msgid=msgid,
                open_kfid=open_kfid,
                external_userid=external_userid,
                customer_text=content,
                ai_reply=reply_text,
                final_reply=reply_text if status == "handoff" else "",
                status=status,
                should_handoff=True,
                handoff_reason="非文本消息建议人工查看",
            )
            return True

        history = self.db.get_recent_turns(
            open_kfid, external_userid, limit=self.settings.history_turns
        )
        result = await self.llm.generate_reply(content, history=history)

        if self.settings.reply_mode == "draft":
            self.db.upsert_reply_record(
                msgid=msgid,
                open_kfid=open_kfid,
                external_userid=external_userid,
                customer_text=content,
                ai_reply=result.reply,
                final_reply="",
                status="draft",
                should_handoff=result.should_handoff,
                handoff_reason=result.handoff_reason,
                retrieved_knowledge=result.retrieved_knowledge,
                retrieved_experience=result.retrieved_experience,
            )
            return True

        # Auto reply mode
        if self.wecom:
            if result.should_handoff:
                await self._send_and_handoff(
                    open_kfid=open_kfid,
                    external_userid=external_userid,
                    reply_text=result.reply,
                )
                status = "handoff"
            else:
                await self.wecom.send_text_msg(
                    touser=external_userid,
                    open_kfid=open_kfid,
                    content=result.reply,
                )
                self.db.append_turn(
                    open_kfid, external_userid, "assistant", result.reply, "ai_auto"
                )
                status = "sent_auto"
        else:
            status = "draft"

        self.db.upsert_reply_record(
            msgid=msgid,
            open_kfid=open_kfid,
            external_userid=external_userid,
            customer_text=content,
            ai_reply=result.reply,
            final_reply=result.reply if status in ("sent_auto", "handoff") else "",
            status=status,
            should_handoff=result.should_handoff,
            handoff_reason=result.handoff_reason,
            retrieved_knowledge=result.retrieved_knowledge,
            retrieved_experience=result.retrieved_experience,
        )
        return True

    async def _send_and_handoff(
        self, *, open_kfid: str, external_userid: str, reply_text: str
    ) -> None:
        if not self.wecom:
            return
        if reply_text:
            await self.wecom.send_text_msg(
                touser=external_userid,
                open_kfid=open_kfid,
                content=reply_text,
            )
            self.db.append_turn(
                open_kfid, external_userid, "assistant", reply_text, "ai_handoff"
            )
        target_servicer = self.settings.wecom_handoff_servicer_userid.strip()
        target_state = 3 if target_servicer else 2
        try:
            await self.wecom.transfer_service_state(
                open_kfid=open_kfid,
                external_userid=external_userid,
                service_state=target_state,
                servicer_userid=target_servicer,
            )
        except WeComAPIError as exc:
            logger.error("Failed to transfer session to human: %s", exc)

    async def approve_and_send_record(
        self,
        *,
        record_id: int,
        final_reply: str,
        send_to_wecom: bool = True,
        save_to_experience: bool = True,
        note: str = "",
        tags: list[str] | None = None,
        trigger_handoff: bool = False,
    ) -> dict[str, Any]:
        record = self.db.get_reply_record(record_id)
        if not record:
            raise KeyError(f"Record {record_id} not found")

        reply_text = final_reply.strip()
        if not reply_text:
            raise ValueError("回复内容不能为空")

        sent = False
        if send_to_wecom and self.wecom and record["status"] == "draft":
            if trigger_handoff:
                await self._send_and_handoff(
                    open_kfid=record["open_kfid"],
                    external_userid=record["external_userid"],
                    reply_text=reply_text,
                )
            else:
                await self.wecom.send_text_msg(
                    touser=record["external_userid"],
                    open_kfid=record["open_kfid"],
                    content=reply_text,
                )
                self.db.append_turn(
                    record["open_kfid"],
                    record["external_userid"],
                    "assistant",
                    reply_text,
                    "manual_approved",
                )
            sent = True

        new_status = (
            "handoff"
            if (sent and trigger_handoff)
            else ("sent_manual" if sent else record["status"])
        )

        learned_exp = None
        if save_to_experience:
            bad_reply = (
                record["ai_reply"]
                if record["ai_reply"] and record["ai_reply"].strip() != reply_text
                else ""
            )
            source = (
                "wecom_human_capture"
                if record["status"] == "human_captured"
                else "manual_correction"
            )
            learned_exp = self.kb.add_experience(
                question=record["customer_text"],
                good_reply=reply_text,
                bad_reply=bad_reply,
                tags=tags or [],
                note=note,
                source=source,
            )

        self.db.update_reply_record(
            record_id,
            final_reply=reply_text,
            status=new_status,
            learned=bool(learned_exp) or record["learned"],
        )
        return {
            "record_id": record_id,
            "sent": sent,
            "status": new_status,
            "experience": learned_exp.to_dict() if learned_exp else None,
        }

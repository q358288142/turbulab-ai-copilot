"""SQLite persistence layer for WeCom cursors, message deduplication, history, and reply review."""

from __future__ import annotations

import datetime
import json
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator


class AgentDB:
    def __init__(self, db_path: Path, max_chat_messages: int = 0) -> None:
        self.db_path = db_path
        self.max_chat_messages = max(0, int(max_chat_messages))
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.chat_logs_dir = self.db_path.parent / "chat_logs"
        self.chat_logs_dir.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(str(self.db_path), timeout=15)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        try:
            yield conn
            conn.commit()
        finally:
            conn.close()

    def _init_schema(self) -> None:
        with self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS kf_cursors (
                    open_kfid TEXT PRIMARY KEY,
                    cursor TEXT NOT NULL,
                    updated_at INTEGER NOT NULL
                );

                CREATE TABLE IF NOT EXISTS processed_msgs (
                    msgid TEXT PRIMARY KEY,
                    open_kfid TEXT NOT NULL,
                    external_userid TEXT NOT NULL,
                    origin INTEGER NOT NULL,
                    msgtype TEXT NOT NULL,
                    content TEXT NOT NULL,
                    send_time INTEGER NOT NULL,
                    created_at INTEGER NOT NULL
                );

                CREATE TABLE IF NOT EXISTS conversation_turns (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    open_kfid TEXT NOT NULL,
                    external_userid TEXT NOT NULL,
                    role TEXT NOT NULL,
                    content TEXT NOT NULL,
                    source TEXT NOT NULL,
                    created_at INTEGER NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_turns_user
                    ON conversation_turns(open_kfid, external_userid, id);

                CREATE TABLE IF NOT EXISTS reply_records (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    msgid TEXT UNIQUE NOT NULL,
                    open_kfid TEXT NOT NULL,
                    external_userid TEXT NOT NULL,
                    customer_text TEXT NOT NULL,
                    ai_reply TEXT NOT NULL,
                    final_reply TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL,
                    should_handoff INTEGER NOT NULL DEFAULT 0,
                    handoff_reason TEXT NOT NULL DEFAULT '',
                    retrieved_knowledge TEXT NOT NULL DEFAULT '[]',
                    retrieved_experience TEXT NOT NULL DEFAULT '[]',
                    learned INTEGER NOT NULL DEFAULT 0,
                    created_at INTEGER NOT NULL,
                    updated_at INTEGER NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_records_status
                    ON reply_records(status, created_at DESC);

                CREATE TABLE IF NOT EXISTS chat_sessions (
                    session_id TEXT PRIMARY KEY,
                    channel TEXT NOT NULL DEFAULT 'web',
                    customer_label TEXT NOT NULL DEFAULT '访客',
                    human_takeover INTEGER NOT NULL DEFAULT 0,
                    needs_human INTEGER NOT NULL DEFAULT 0,
                    takeover_reason TEXT NOT NULL DEFAULT '',
                    unread_count INTEGER NOT NULL DEFAULT 0,
                    last_message TEXT NOT NULL DEFAULT '',
                    last_sender TEXT NOT NULL DEFAULT 'customer',
                    created_at INTEGER NOT NULL,
                    updated_at INTEGER NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_sessions_updated
                    ON chat_sessions(human_takeover DESC, updated_at DESC);

                CREATE TABLE IF NOT EXISTS chat_messages (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    session_id TEXT NOT NULL,
                    sender TEXT NOT NULL,
                    content TEXT NOT NULL,
                    has_image INTEGER NOT NULL DEFAULT 0,
                    should_handoff INTEGER NOT NULL DEFAULT 0,
                    handoff_reason TEXT NOT NULL DEFAULT '',
                    created_at INTEGER NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_chat_msgs_session
                    ON chat_messages(session_id, id);

                CREATE TABLE IF NOT EXISTS app_settings (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL,
                    updated_at INTEGER NOT NULL
                );
                """
            )
            # Safe migration for existing databases lacking needs_human column
            cols = {
                r["name"]
                for r in conn.execute("PRAGMA table_info(chat_sessions)").fetchall()
            }
            if "needs_human" not in cols:
                conn.execute(
                    "ALTER TABLE chat_sessions ADD COLUMN needs_human INTEGER NOT NULL DEFAULT 0"
                )

    def get_cursor(self, open_kfid: str) -> str:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT cursor FROM kf_cursors WHERE open_kfid = ?", (open_kfid,)
            ).fetchone()
            return row["cursor"] if row else ""

    def set_cursor(self, open_kfid: str, cursor: str) -> None:
        now = int(time.time())
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO kf_cursors (open_kfid, cursor, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(open_kfid) DO UPDATE SET cursor = excluded.cursor, updated_at = excluded.updated_at
                """,
                (open_kfid, cursor, now),
            )

    def mark_msg_if_new(
        self,
        msgid: str,
        open_kfid: str,
        external_userid: str,
        origin: int,
        msgtype: str,
        content: str,
        send_time: int,
    ) -> bool:
        """Returns True if message is new and recorded; False if already processed."""
        now = int(time.time())
        with self._connect() as conn:
            cur = conn.execute(
                """
                INSERT OR IGNORE INTO processed_msgs
                (msgid, open_kfid, external_userid, origin, msgtype, content, send_time, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (msgid, open_kfid, external_userid, origin, msgtype, content, send_time, now),
            )
            return cur.rowcount > 0

    def append_turn(
        self,
        open_kfid: str,
        external_userid: str,
        role: str,
        content: str,
        source: str,
    ) -> None:
        now = int(time.time())
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO conversation_turns (open_kfid, external_userid, role, content, source, created_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (open_kfid, external_userid, role, content, source, now),
            )

    def get_recent_turns(
        self, open_kfid: str, external_userid: str, limit: int = 8
    ) -> list[dict[str, str]]:
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT role, content FROM conversation_turns
                WHERE open_kfid = ? AND external_userid = ?
                ORDER BY id DESC LIMIT ?
                """,
                (open_kfid, external_userid, limit),
            ).fetchall()
            return [{"role": r["role"], "content": r["content"]} for r in reversed(rows)]

    def get_last_customer_message(
        self, open_kfid: str, external_userid: str
    ) -> str | None:
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT content FROM conversation_turns
                WHERE open_kfid = ? AND external_userid = ? AND role = 'user'
                ORDER BY id DESC LIMIT 1
                """,
                (open_kfid, external_userid),
            ).fetchone()
            return row["content"] if row else None

    def upsert_reply_record(
        self,
        *,
        msgid: str,
        open_kfid: str,
        external_userid: str,
        customer_text: str,
        ai_reply: str,
        final_reply: str,
        status: str,
        should_handoff: bool = False,
        handoff_reason: str = "",
        retrieved_knowledge: list[dict[str, Any]] | None = None,
        retrieved_experience: list[dict[str, Any]] | None = None,
    ) -> int:
        now = int(time.time())
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO reply_records (
                    msgid, open_kfid, external_userid, customer_text, ai_reply, final_reply,
                    status, should_handoff, handoff_reason, retrieved_knowledge, retrieved_experience,
                    learned, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?)
                ON CONFLICT(msgid) DO UPDATE SET
                    ai_reply = excluded.ai_reply,
                    final_reply = excluded.final_reply,
                    status = excluded.status,
                    should_handoff = excluded.should_handoff,
                    handoff_reason = excluded.handoff_reason,
                    updated_at = excluded.updated_at
                """,
                (
                    msgid,
                    open_kfid,
                    external_userid,
                    customer_text,
                    ai_reply,
                    final_reply,
                    status,
                    1 if should_handoff else 0,
                    handoff_reason,
                    json.dumps(retrieved_knowledge or [], ensure_ascii=False),
                    json.dumps(retrieved_experience or [], ensure_ascii=False),
                    now,
                    now,
                ),
            )
            row = conn.execute(
                "SELECT id FROM reply_records WHERE msgid = ?", (msgid,)
            ).fetchone()
            return int(row["id"])

    def list_reply_records(
        self, status: str | None = None, limit: int = 50
    ) -> list[dict[str, Any]]:
        with self._connect() as conn:
            if status:
                rows = conn.execute(
                    "SELECT * FROM reply_records WHERE status = ? ORDER BY created_at DESC LIMIT ?",
                    (status, limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM reply_records ORDER BY created_at DESC LIMIT ?",
                    (limit,),
                ).fetchall()
            return [self._row_to_record(r) for r in rows]

    def get_reply_record(self, record_id: int) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM reply_records WHERE id = ?", (record_id,)
            ).fetchone()
            return self._row_to_record(row) if row else None

    def update_reply_record(
        self,
        record_id: int,
        *,
        final_reply: str | None = None,
        status: str | None = None,
        learned: bool | None = None,
    ) -> None:
        fields: list[str] = ["updated_at = ?"]
        values: list[Any] = [int(time.time())]
        if final_reply is not None:
            fields.append("final_reply = ?")
            values.append(final_reply)
        if status is not None:
            fields.append("status = ?")
            values.append(status)
        if learned is not None:
            fields.append("learned = ?")
            values.append(1 if learned else 0)
        values.append(record_id)
        with self._connect() as conn:
            conn.execute(
                f"UPDATE reply_records SET {', '.join(fields)} WHERE id = ?",
                tuple(values),
            )

    def _row_to_record(self, row: sqlite3.Row) -> dict[str, Any]:
        item = dict(row)
        item["should_handoff"] = bool(item["should_handoff"])
        item["learned"] = bool(item["learned"])
        item["retrieved_knowledge"] = json.loads(item["retrieved_knowledge"] or "[]")
        item["retrieved_experience"] = json.loads(item["retrieved_experience"] or "[]")
        return item

    # ==================== Full Chat Archive & Human Takeover ====================

    def ensure_session(
        self,
        session_id: str,
        *,
        channel: str = "web",
        customer_label: str | None = None,
    ) -> dict[str, Any]:
        now = int(time.time())
        label = customer_label or (
            f"访客-{session_id[-4:].upper()}" if len(session_id) >= 4 else session_id
        )
        with self._connect() as conn:
            conn.execute(
                """
                INSERT OR IGNORE INTO chat_sessions (
                    session_id, channel, customer_label, human_takeover, takeover_reason,
                    unread_count, last_message, last_sender, created_at, updated_at
                ) VALUES (?, ?, ?, 0, '', 0, '', 'customer', ?, ?)
                """,
                (session_id, channel, label, now, now),
            )
            row = conn.execute(
                "SELECT * FROM chat_sessions WHERE session_id = ?", (session_id,)
            ).fetchone()
            return self._row_to_session(row)

    def get_session(self, session_id: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM chat_sessions WHERE session_id = ?", (session_id,)
            ).fetchone()
            return self._row_to_session(row) if row else None

    def set_session_takeover(
        self, session_id: str, active: bool, reason: str = ""
    ) -> dict[str, Any]:
        self.ensure_session(session_id)
        now = int(time.time())
        with self._connect() as conn:
            conn.execute(
                """
                UPDATE chat_sessions
                SET human_takeover = ?, needs_human = CASE WHEN ? = 0 THEN 0 ELSE needs_human END,
                    takeover_reason = ?, updated_at = ?
                WHERE session_id = ?
                """,
                (1 if active else 0, 1 if active else 0, reason if active else "", now, session_id),
            )
            row = conn.execute(
                "SELECT * FROM chat_sessions WHERE session_id = ?", (session_id,)
            ).fetchone()
            return self._row_to_session(row)

    def mark_session_read(self, session_id: str) -> None:
        with self._connect() as conn:
            conn.execute(
                "UPDATE chat_sessions SET unread_count = 0 WHERE session_id = ?",
                (session_id,),
            )

    def add_chat_message(
        self,
        *,
        session_id: str,
        sender: str,
        content: str,
        channel: str = "web",
        has_image: bool = False,
        should_handoff: bool = False,
        handoff_reason: str = "",
    ) -> dict[str, Any]:
        """sender: 'customer' | 'ai' | 'human'"""
        self.ensure_session(session_id, channel=channel)
        now = int(time.time())
        with self._connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO chat_messages (
                    session_id, sender, content, has_image, should_handoff, handoff_reason, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    session_id,
                    sender,
                    content,
                    1 if has_image else 0,
                    1 if should_handoff else 0,
                    handoff_reason,
                    now,
                ),
            )
            msg_id = int(cur.lastrowid)
            inc_unread = 1 if sender == "customer" else 0
            if should_handoff:
                # Mark as needs_human so owner sees it highlighted in /admin,
                # WITHOUT locking out AI from answering subsequent normal questions!
                conn.execute(
                    """
                    UPDATE chat_sessions
                    SET last_message = ?, last_sender = ?, updated_at = ?,
                        unread_count = unread_count + ?,
                        needs_human = 1,
                        takeover_reason = CASE WHEN ? != '' THEN ? ELSE takeover_reason END
                    WHERE session_id = ?
                    """,
                    (
                        content[:120],
                        sender,
                        now,
                        inc_unread,
                        handoff_reason,
                        handoff_reason,
                        session_id,
                    ),
                )
            else:
                conn.execute(
                    """
                    UPDATE chat_sessions
                    SET last_message = ?, last_sender = ?, updated_at = ?,
                        needs_human = CASE WHEN ? = 'human' THEN 0 ELSE needs_human END,
                        unread_count = CASE WHEN ? = 'human' THEN 0 ELSE unread_count + ? END
                    WHERE session_id = ?
                    """,
                    (content[:120], sender, now, sender, sender, inc_unread, session_id),
                )
            row = conn.execute(
                "SELECT * FROM chat_messages WHERE id = ?", (msg_id,)
            ).fetchone()

            if self.max_chat_messages > 0:
                conn.execute(
                    """
                    DELETE FROM chat_messages
                    WHERE id NOT IN (
                        SELECT id FROM chat_messages ORDER BY id DESC LIMIT ?
                    )
                    """,
                    (self.max_chat_messages,),
                )
                conn.execute(
                    """
                    DELETE FROM chat_sessions
                    WHERE session_id NOT IN (SELECT DISTINCT session_id FROM chat_messages)
                    """
                )
                conn.execute(
                    """
                    DELETE FROM reply_records
                    WHERE id NOT IN (
                        SELECT id FROM reply_records ORDER BY id DESC LIMIT ?
                    )
                    """,
                    (self.max_chat_messages,),
                )

        if self.max_chat_messages > 0:
            # Keep a single rolling Markdown snapshot instead of unbounded daily log files
            try:
                (self.chat_logs_dir / "latest.md").write_text(
                    self.export_all_chats_markdown(), encoding="utf-8"
                )
            except Exception:
                pass
        else:
            self._append_daily_markdown_log(
                session_id=session_id,
                channel=channel,
                sender=sender,
                content=content,
                handoff_reason=handoff_reason,
                ts=now,
            )
        return self._row_to_chat_msg(row)

    def list_sessions(
        self,
        *,
        search: str = "",
        only_takeover: bool = False,
        channel: str = "",
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        query = "SELECT * FROM chat_sessions WHERE 1=1"
        params: list[Any] = []
        if only_takeover:
            query += " AND (human_takeover = 1 OR needs_human = 1)"
        ch = channel.strip().lower()
        if ch and ch != "all":
            if ch == "wecom":
                query += " AND (channel = 'wecom' OR channel LIKE 'wecom%')"
            else:
                query += " AND channel = ?"
                params.append(ch)
        if search.strip():
            like = f"%{search.strip()}%"
            query += " AND (customer_label LIKE ? OR session_id LIKE ? OR last_message LIKE ?)"
            params.extend([like, like, like])
        query += " ORDER BY human_takeover DESC, needs_human DESC, updated_at DESC LIMIT ?"
        params.append(limit)
        with self._connect() as conn:
            rows = conn.execute(query, tuple(params)).fetchall()
            return [self._row_to_session(r) for r in rows]

    def get_channel_counts(self) -> dict[str, int]:
        counts = {"all": 0, "quick": 0, "web": 0, "wecom": 0, "xhs_dm": 0, "xhs_shop": 0}
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT channel, COUNT(*) AS cnt FROM chat_sessions GROUP BY channel"
            ).fetchall()
            for row in rows:
                ch = str(row["channel"] or "web").lower()
                cnt = int(row["cnt"])
                counts["all"] += cnt
                if ch.startswith("wecom"):
                    counts["wecom"] += cnt
                elif ch in counts:
                    counts[ch] += cnt
                else:
                    counts["web"] += cnt
        return counts

    def get_chat_messages(
        self, session_id: str, *, after_id: int = 0, limit: int = 200
    ) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT * FROM chat_messages
                WHERE session_id = ? AND id > ?
                ORDER BY id ASC LIMIT ?
                """,
                (session_id, after_id, limit),
            ).fetchall()
            return [self._row_to_chat_msg(r) for r in rows]

    def get_chat_stats(self) -> dict[str, int]:
        with self._connect() as conn:
            total_sessions = conn.execute("SELECT COUNT(*) FROM chat_sessions").fetchone()[0]
            takeover_sessions = conn.execute(
                "SELECT COUNT(*) FROM chat_sessions WHERE human_takeover = 1 OR needs_human = 1"
            ).fetchone()[0]
            total_messages = conn.execute("SELECT COUNT(*) FROM chat_messages").fetchone()[0]
            return {
                "total_sessions": int(total_sessions),
                "takeover_sessions": int(takeover_sessions),
                "total_messages": int(total_messages),
            }

    def export_all_chats_markdown(self) -> str:
        sessions = self.list_sessions(limit=500)
        lines = [
            f"# TurbuLAB 湍流助理 · 全量聊天记录归档（共 {len(sessions)} 个会话）",
            "",
        ]
        for s in sessions:
            status_tag = "⚠️ 人工接管中" if s["human_takeover"] else "AI 托管"
            lines.append(
                f"## {s['customer_label']} (`{s['session_id']}` | {s['channel']} | {status_tag})"
            )
            msgs = self.get_chat_messages(s["session_id"], limit=500)
            for m in msgs:
                ts_str = datetime.datetime.fromtimestamp(m["created_at"]).strftime(
                    "%Y-%m-%d %H:%M:%S"
                )
                role_label = {"customer": "客户", "ai": "湍流助理(AI)", "human": "湍流助理(本人)"}.get(
                    m["sender"], m["sender"]
                )
                lines.append(f"- [{ts_str}] **{role_label}**：{m['content']}")
            lines.append("")
        return "\n".join(lines)

    def _append_daily_markdown_log(
        self,
        *,
        session_id: str,
        channel: str,
        sender: str,
        content: str,
        handoff_reason: str,
        ts: int,
    ) -> None:
        dt = datetime.datetime.fromtimestamp(ts)
        log_file = self.chat_logs_dir / f"{dt.strftime('%Y-%m-%d')}.md"
        role_label = {"customer": "客户", "ai": "湍流助理(AI)", "human": "湍流助理(本人)"}.get(
            sender, sender
        )
        single_line = content.replace("\n", " / ")
        suffix = f" [接管触发: {handoff_reason}]" if handoff_reason else ""
        entry = f"- `{dt.strftime('%H:%M:%S')}` [{channel}:{session_id}] **{role_label}**: {single_line}{suffix}\n"
        if not log_file.exists():
            log_file.write_text(f"# 聊天记录归档 {dt.strftime('%Y-%m-%d')}\n\n", encoding="utf-8")
        with log_file.open("a", encoding="utf-8") as fh:
            fh.write(entry)

    def _row_to_session(self, row: sqlite3.Row) -> dict[str, Any]:
        item = dict(row)
        item["human_takeover"] = bool(item["human_takeover"])
        item["needs_human"] = bool(item.get("needs_human", 0))
        return item

    def _row_to_chat_msg(self, row: sqlite3.Row) -> dict[str, Any]:
        item = dict(row)
        item["has_image"] = bool(item["has_image"])
        item["should_handoff"] = bool(item["should_handoff"])
        return item

    # ==================== Persistent App Settings (Master Switch) ====================

    def get_setting(self, key: str, default: str = "") -> str:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT value FROM app_settings WHERE key = ?", (key,)
            ).fetchone()
            return str(row["value"]) if row else default

    def set_setting(self, key: str, value: str) -> None:
        now = int(time.time())
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO app_settings (key, value, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at
                """,
                (key, value, now),
            )

    def is_auto_reply_enabled(self) -> bool:
        return self.get_setting("auto_reply_enabled", "1") == "1"

    def set_auto_reply_enabled(self, enabled: bool) -> bool:
        self.set_setting("auto_reply_enabled", "1" if enabled else "0")
        return enabled

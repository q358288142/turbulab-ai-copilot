"""Comprehensive unit & integration tests for WeCom KF AI Agent."""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from app.config import Settings
from app.crypto import CallbackEvent, WeComCrypto, WeComCryptoError
from app.db import AgentDB
from app.knowledge import KnowledgeBase
from app.llm_agent import LLMAgent, ReplyResult
from app.main import create_app
from app.service import WeComKFService

# Valid 43-char base64 EncodingAESKey (decodes to 32 zero-padded bytes)
TEST_TOKEN = "test_wecom_token_123"
TEST_AES_KEY = "abcdefghijklmnopqrstuvwxyz0123456789ABCDEFG"
TEST_CORP_ID = "ww1234567890abcdef"


def test_wecom_crypto_roundtrip_and_xml() -> None:
    crypto = WeComCrypto(TEST_TOKEN, TEST_AES_KEY, TEST_CORP_ID)
    ts, nonce = "1700000000", "987654"

    # 1. URL verification roundtrip
    plain_echo = "hello_wecom_echostr_12345"
    enc_echo = crypto.encrypt(plain_echo)
    sig = crypto.compute_signature(ts, nonce, enc_echo)
    assert crypto.verify_url(sig, ts, nonce, enc_echo) == plain_echo

    # 2. Tampered signature rejected
    with pytest.raises(WeComCryptoError):
        crypto.verify_url("bad_sig", ts, nonce, enc_echo)

    # 3. Callback XML decrypt
    inner_xml = f"""<xml>
        <ToUserName><![CDATA[{TEST_CORP_ID}]]></ToUserName>
        <CreateTime>1700000001</CreateTime>
        <MsgType><![CDATA[event]]></MsgType>
        <Event><![CDATA[kf_msg_or_event]]></Event>
        <Token><![CDATA[ENC_TOKEN_XYZ]]></Token>
        <OpenKfId><![CDATA[wk_test_kf_001]]></OpenKfId>
    </xml>"""
    enc_xml = crypto.encrypt(inner_xml)
    outer_xml = f"<xml><Encrypt><![CDATA[{enc_xml}]]></Encrypt></xml>"
    xml_sig = crypto.compute_signature(ts, nonce, enc_xml)
    event = crypto.decrypt_callback_xml(xml_sig, ts, nonce, outer_xml)
    assert event.event == "kf_msg_or_event"
    assert event.token == "ENC_TOKEN_XYZ"
    assert event.open_kfid == "wk_test_kf_001"


def test_knowledge_and_experience_retrieval(tmp_path: Path) -> None:
    kb = KnowledgeBase(
        persona_path=tmp_path / "persona.md",
        knowledge_dir=tmp_path / "knowledge",
        experience_path=tmp_path / "experience.json",
    )
    kb.save_persona("语气真诚简洁，不用 Markdown 符号。")
    kb.save_knowledge_file(
        "pricing.md",
        "## 报价与周期\n标准版设计报价在 2 万到 5 万之间，周期约 2 周。\n\n## 售后支持\n交付后提供 3 个月免费微调支持。",
    )
    exp = kb.add_experience(
        question="你们设计怎么收费，能优惠吗",
        good_reply="哈喽，费用主要看具体体量哈，标准区间大概 2~5 万，您方便说下需求我先帮您细算吗？",
        bad_reply="您好，标准版 2 万到 5 万，暂不议价。",
        tags=["报价", "优惠"],
        note="语气亲切，先问需求",
        source="manual_correction",
    )

    kb_hits = kb.search_knowledge("设计报价和周期大概多久", top_k=2)
    assert kb_hits
    assert "报价" in kb_hits[0]["title"]

    exp_hits = kb.search_experiences("怎么收费啊能便宜一点吗", top_k=2)
    assert exp_hits
    assert exp_hits[0]["id"] == exp.id


class FakeWeComClient:
    def __init__(self, msg_list: list[dict[str, Any]], service_state: int = 0) -> None:
        self.msg_list = msg_list
        self.service_state = service_state
        self.sent_messages: list[dict[str, Any]] = []
        self.transfers: list[dict[str, Any]] = []

    async def sync_msg(self, **_kwargs: Any) -> dict[str, Any]:
        return {"errcode": 0, "next_cursor": "cursor_v2", "has_more": 0, "msg_list": self.msg_list}

    async def get_service_state(self, **_kwargs: Any) -> dict[str, Any]:
        return {"errcode": 0, "service_state": self.service_state}

    async def send_text_msg(self, **kwargs: Any) -> dict[str, Any]:
        self.sent_messages.append(kwargs)
        return {"errcode": 0, "msgid": "sent_1"}

    async def transfer_service_state(self, **kwargs: Any) -> dict[str, Any]:
        self.transfers.append(kwargs)
        return {"errcode": 0}


class FakeLLMAgent(LLMAgent):
    def __init__(self, kb: KnowledgeBase, handoff: bool = False) -> None:
        super().__init__(api_key="", base_url="", model="", temperature=0.3, kb=kb)
        self._handoff = handoff

    async def generate_reply(
        self, customer_text: str, history: list[dict[str, str]] | None = None
    ) -> ReplyResult:
        return ReplyResult(
            reply="哈喽，收到您的咨询，我先帮您看下具体方案哈。"
            if not self._handoff
            else "明白，我马上帮您转接负责同事直接跟您对接。",
            should_handoff=self._handoff,
            handoff_reason="需要人工确认报价" if self._handoff else "",
            confidence=0.92,
            retrieved_knowledge=[],
            retrieved_experience=[],
        )


@pytest.mark.asyncio
async def test_service_draft_learn_and_human_capture(tmp_path: Path) -> None:
    cfg = Settings(
        data_dir=str(tmp_path),
        chat_storage_dir="",
        reply_mode="draft",
        max_message_age_seconds=300,
    )
    db = AgentDB(cfg.db_path)
    kb = KnowledgeBase(cfg.persona_path, cfg.knowledge_dir, cfg.experience_path)
    llm = FakeLLMAgent(kb)
    now = int(time.time())

    fake_wecom = FakeWeComClient(
        msg_list=[
            # Stale historical message -> must be ignored
            {
                "msgid": "msg_old",
                "open_kfid": "wk_1",
                "external_userid": "ext_old",
                "send_time": now - 3600,
                "origin": 3,
                "msgtype": "text",
                "text": {"content": "一周前的问题"},
            },
            # Fresh customer message -> creates draft
            {
                "msgid": "msg_fresh",
                "open_kfid": "wk_1",
                "external_userid": "ext_u1",
                "send_time": now - 5,
                "origin": 3,
                "msgtype": "text",
                "text": {"content": "请问你们能做极简展厅设计吗？"},
            },
            # User replies manually in WeCom client (origin == 5) -> captured as learning candidate
            {
                "msgid": "msg_human_reply",
                "open_kfid": "wk_1",
                "external_userid": "ext_u1",
                "send_time": now - 2,
                "origin": 5,
                "msgtype": "text",
                "text": {"content": "可以的哈，展厅我们做过不少极简案例，您大概多大面积？"},
            },
        ]
    )
    svc = WeComKFService(settings=cfg, db=db, kb=kb, llm=llm, wecom=fake_wecom)  # type: ignore[arg-type]
    event = CallbackEvent(
        to_user_name=TEST_CORP_ID,
        create_time=now,
        msg_type="event",
        event="kf_msg_or_event",
        token="tk_1",
        open_kfid="wk_1",
    )
    count = await svc.process_callback_event(event)
    assert count == 3
    assert db.get_cursor("wk_1") == "cursor_v2"
    assert len(fake_wecom.sent_messages) == 0  # draft mode does not auto-send

    drafts = db.list_reply_records(status="draft")
    assert len(drafts) == 1
    assert drafts[0]["msgid"] == "msg_fresh"

    captured = db.list_reply_records(status="human_captured")
    assert len(captured) == 1
    assert "展厅" in captured[0]["customer_text"]
    assert "多大面积" in captured[0]["final_reply"]

    # Approve draft with human edit -> sends to WeCom + saves to experience bank
    res = await svc.approve_and_send_record(
        record_id=drafts[0]["id"],
        final_reply="可以的老板，极简展厅正好是我们强项，方便发下大概面积吗？",
        send_to_wecom=True,
        save_to_experience=True,
        tags=["展厅", "咨询"],
    )
    assert res["sent"] is True
    assert len(fake_wecom.sent_messages) == 1
    assert len(kb.list_experiences()) == 1
    assert kb.list_experiences()[0]["bad_reply"] == drafts[0]["ai_reply"]


@pytest.mark.asyncio
async def test_service_auto_handoff_and_human_silence(tmp_path: Path) -> None:
    cfg = Settings(
        data_dir=str(tmp_path),
        chat_storage_dir="",
        reply_mode="auto",
        wecom_handoff_servicer_userid="neo_user",
    )
    db = AgentDB(cfg.db_path)
    kb = KnowledgeBase(cfg.persona_path, cfg.knowledge_dir, cfg.experience_path)
    now = int(time.time())

    # 1. When human is already serving (state == 3), AI stays silent
    fake_busy = FakeWeComClient(
        msg_list=[
            {
                "msgid": "msg_busy",
                "open_kfid": "wk_1",
                "external_userid": "ext_u2",
                "send_time": now - 3,
                "origin": 3,
                "msgtype": "text",
                "text": {"content": "在吗"},
            }
        ],
        service_state=3,
    )
    svc_busy = WeComKFService(settings=cfg, db=db, kb=kb, llm=FakeLLMAgent(kb), wecom=fake_busy)  # type: ignore[arg-type]
    await svc_busy.process_callback_event(
        CallbackEvent(TEST_CORP_ID, now, "event", "kf_msg_or_event", "t", "wk_1")
    )
    assert len(fake_busy.sent_messages) == 0

    # 2. When LLM signals handoff in auto mode, sends reply and transfers to configured servicer
    fake_handoff = FakeWeComClient(
        msg_list=[
            {
                "msgid": "msg_handoff",
                "open_kfid": "wk_1",
                "external_userid": "ext_u3",
                "send_time": now - 2,
                "origin": 3,
                "msgtype": "text",
                "text": {"content": "给我打五折行不行"},
            }
        ],
        service_state=0,
    )
    svc_handoff = WeComKFService(
        settings=cfg, db=db, kb=kb, llm=FakeLLMAgent(kb, handoff=True), wecom=fake_handoff  # type: ignore[arg-type]
    )
    await svc_handoff.process_callback_event(
        CallbackEvent(TEST_CORP_ID, now, "event", "kf_msg_or_event", "t", "wk_1")
    )
    assert len(fake_handoff.sent_messages) == 1
    assert len(fake_handoff.transfers) == 1
    assert fake_handoff.transfers[0]["service_state"] == 3
    assert fake_handoff.transfers[0]["servicer_userid"] == "neo_user"


def test_fastapi_callback_and_admin_endpoints(tmp_path: Path) -> None:
    cfg = Settings(
        data_dir=str(tmp_path),
        chat_storage_dir="",
        wecom_corp_id=TEST_CORP_ID,
        wecom_kf_secret="dummy_secret",
        wecom_callback_token=TEST_TOKEN,
        wecom_encoding_aes_key=TEST_AES_KEY,
        llm_api_key="",
        admin_password="",
        reply_mode="draft",
    )
    app = create_app(cfg)
    client = TestClient(app)

    # Admin UI & health
    assert client.get("/health").status_code == 200
    assert "湍流助理控制台" in client.get("/admin").text
    status = client.get("/api/status").json()
    assert status["wecom_configured"] is True
    assert status["reply_mode"] == "draft"

    # GET callback URL verification
    crypto = WeComCrypto(TEST_TOKEN, TEST_AES_KEY, TEST_CORP_ID)
    ts, nonce = "1700000100", "112233"
    echostr = crypto.encrypt("verify_ok_777")
    sig = crypto.compute_signature(ts, nonce, echostr)
    resp = client.get(
        "/wecom/kf/callback",
        params={"msg_signature": sig, "timestamp": ts, "nonce": nonce, "echostr": echostr},
    )
    assert resp.status_code == 200
    assert resp.text == "verify_ok_777"

    # Simulate endpoint works cleanly even offline
    sim_resp = client.post("/api/simulate", json={"message": "你好，怎么收费？"})
    assert sim_resp.status_code == 200
    assert "reply" in sim_resp.json()

    # Auth-code hard security guard test: NEVER reveal or generate any code, always flag handoff
    auth_resp = client.post("/api/simulate", json={"message": "我刚付完款，发我一个授权码吧"})
    assert auth_resp.status_code == 200
    auth_data = auth_resp.json()
    assert auth_data["should_handoff"] is True
    assert "最高红线拦截" in auth_data["handoff_reason"]
    assert "本人" in auth_data["reply"]


def test_aibot_http_callback_and_auth_guard(tmp_path: Path) -> None:
    cfg = Settings(
        data_dir=str(tmp_path),
        chat_storage_dir="",
        wecom_aibot_callback_token=TEST_TOKEN,
        wecom_aibot_encoding_aes_key=TEST_AES_KEY,
    )
    app = create_app(cfg)
    client = TestClient(app)

    # AI Bot GET callback uses empty receiveid ""
    aibot_crypto = WeComCrypto(TEST_TOKEN, TEST_AES_KEY, "")
    ts, nonce = "1700000200", "445566"
    echostr = aibot_crypto.encrypt("aibot_verify_ok")
    sig = aibot_crypto.compute_signature(ts, nonce, echostr)
    resp = client.get(
        "/wecom/aibot/callback",
        params={"msg_signature": sig, "timestamp": ts, "nonce": nonce, "echostr": echostr},
    )
    assert resp.status_code == 200
    assert resp.text == "aibot_verify_ok"


def test_public_chat_and_tunnel_admin_protection(tmp_path: Path) -> None:
    cfg = Settings(data_dir=str(tmp_path), chat_storage_dir="", llm_api_key="", admin_password="")
    app = create_app(cfg)
    client = TestClient(app)

    # Public /chat page works
    chat_resp = client.get("/chat")
    assert chat_resp.status_code == 200
    assert "湍流助理" in chat_resp.text

    # Public chat endpoint blocks auth-code requests cleanly and flags needs_human (without blocking normal Q&A!)
    auth_resp = client.post(
        "/api/public/chat",
        data={"session_id": "web-test1", "message": "我买好了，发我授权码"},
    )
    assert auth_resp.status_code == 200
    assert auth_resp.json()["should_handoff"] is True
    assert auth_resp.json()["needs_human"] is True
    assert auth_resp.json()["human_takeover"] is False

    # Customer asks another normal question -> AI STILL answers smoothly!
    normal_q = client.post(
        "/api/public/chat",
        data={"session_id": "web-test1", "message": "顺便问下8G显存能跑吗"},
    )
    assert normal_q.status_code == 200
    assert normal_q.json()["queued_for_human"] is False
    assert normal_q.json()["reply"] != ""

    # Owner replies directly from /admin -> locks manual human takeover, customer sees it via /api/public/poll
    owner_reply = client.post(
        "/api/sessions/web-test1/reply",
        json={"content": "收到，我本人核对好订单马上发你。", "save_to_experience": False},
    )
    assert owner_reply.status_code == 200

    # Follow-up AFTER manual takeover -> AI stays 100% SILENT and queues for owner
    followup = client.post(
        "/api/public/chat",
        data={"session_id": "web-test1", "message": "好，谢谢"},
    )
    assert followup.status_code == 200
    assert followup.json()["queued_for_human"] is True
    assert followup.json()["reply"] == ""

    poll = client.get("/api/public/poll", params={"session_id": "web-test1", "after_id": 0}).json()
    assert poll["human_takeover"] is True
    assert any(m["sender"] == "human" and "本人核对" in m["content"] for m in poll["messages"])

    # Export full Markdown chat archive works
    export_md = client.get("/api/sessions/export")
    assert export_md.status_code == 200
    assert "web-test1" in export_md.text

    # Proxied Cloudflare tunnel requests: / redirects to /chat, /admin & /api/sessions are 403
    cf_headers = {"cf-connecting-ip": "1.2.3.4"}
    root_resp = client.get("/", headers=cf_headers, follow_redirects=False)
    assert root_resp.status_code == 302
    assert root_resp.headers["location"] == "/chat"
    assert client.get("/admin", headers=cf_headers).status_code == 403
    assert client.get("/api/persona", headers=cf_headers).status_code == 403
    assert client.get("/api/sessions", headers=cf_headers).status_code == 403
    assert client.get("/chat", headers=cf_headers).status_code == 200


def test_admin_login_and_master_auto_reply_switch(tmp_path: Path) -> None:
    cfg = Settings(
        data_dir=str(tmp_path),
        chat_storage_dir="",
        llm_api_key="",
        admin_username="turbulab",
        admin_password="StrongPassword123",
        admin_session_secret="test-secret-xyz",
    )
    app = create_app(cfg)
    client = TestClient(app)

    # Unauthenticated requests to /admin redirect to /login, /api/* returns 401
    assert client.get("/admin", follow_redirects=False).status_code == 302
    assert client.get("/admin", follow_redirects=False).headers["location"] == "/login"
    assert client.get("/api/sessions").status_code == 401

    # Wrong password rejected
    bad = client.post("/api/auth/login", json={"username": "turbulab", "password": "wrong"})
    assert bad.status_code == 401

    # Correct login sets HttpOnly session cookie and unlocks /admin + /api/sessions
    ok = client.post(
        "/api/auth/login",
        json={"username": "turbulab", "password": "StrongPassword123"},
    )
    assert ok.status_code == 200
    assert client.get("/admin").status_code == 200
    assert client.get("/api/sessions").status_code == 200

    # Turn OFF global master auto-reply switch -> public chat locks for human & skips LLM
    sw = client.post("/api/auto-reply-switch", json={"enabled": False})
    assert sw.status_code == 200
    assert sw.json()["auto_reply_enabled"] is False

    pub = client.post(
        "/api/public/chat",
        data={"session_id": "web-paused-1", "message": "你好，请问多少钱？"},
    )
    assert pub.status_code == 200
    assert pub.json()["human_takeover"] is True
    assert "本人直接接待" in pub.json()["reply"]

    # Logout clears cookie -> /api/sessions is 401 again
    assert client.post("/api/auth/logout").status_code == 200
    assert client.get("/api/sessions").status_code == 401


def test_rolling_chat_message_retention_cap(tmp_path: Path) -> None:
    db = AgentDB(tmp_path / "cloud.db", max_chat_messages=100)
    for i in range(1, 131):
        sid = f"s-{i // 10}"
        db.ensure_session(sid, channel="quick")
        db.add_chat_message(
            session_id=sid,
            sender="customer" if i % 2 else "ai",
            content=f"msg-{i}",
            channel="quick",
        )
    stats = db.get_chat_stats()
    assert stats["total_messages"] == 100
    # Oldest 30 messages (s-0, s-1, s-2) must have been pruned cleanly
    assert db.get_session("s-0") is None
    assert db.get_session("s-1") is None
    assert (tmp_path / "chat_logs" / "latest.md").exists()




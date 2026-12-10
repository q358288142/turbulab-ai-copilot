"""OpenAI-compatible LLM agent for style-matched replies, human handoff detection, and chat log learning."""

from __future__ import annotations

import base64
import json
import logging
import re
from dataclasses import dataclass
from typing import Any

import httpx
from openai import AsyncOpenAI

from app.knowledge import KnowledgeBase

logger = logging.getLogger(__name__)


HANDOFF_KEYWORDS = (
    "转人工",
    "找人工",
    "人工客服",
    "真人客服",
    "找真人",
    "投诉",
    "退钱",
    "退款",
    "授权码",
    "激活码",
    "卡密",
    "注册码",
    "序列号",
    "换绑",
    "解绑",
    "机器码",
)

AUTH_CODE_KEYWORDS = ("授权码", "激活码", "卡密", "注册码", "序列号", "换绑", "解绑", "机器码")


@dataclass
class ReplyResult:
    reply: str
    should_handoff: bool
    handoff_reason: str
    confidence: float
    retrieved_knowledge: list[dict[str, Any]]
    retrieved_experience: list[dict[str, Any]]


def _parse_json_object(raw_text: str) -> dict[str, Any] | None:
    text = raw_text.strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*", "", text)
        text = re.sub(r"\s*```$", "", text)
    try:
        obj = json.loads(text)
        return obj if isinstance(obj, dict) else None
    except json.JSONDecodeError:
        match = re.search(r"\{.*\}", text, re.DOTALL)
        if not match:
            return None
        try:
            obj = json.loads(match.group(0))
            return obj if isinstance(obj, dict) else None
        except json.JSONDecodeError:
            return None


class LLMAgent:
    def __init__(
        self,
        *,
        api_key: str,
        base_url: str,
        model: str,
        temperature: float,
        kb: KnowledgeBase,
        thinking_level: str = "MEDIUM",
    ) -> None:
        self.api_key = api_key
        self.base_url = base_url
        self.model = model
        self.temperature = temperature
        self.thinking_level = (thinking_level or "").strip().upper()
        self.kb = kb
        self._client = (
            AsyncOpenAI(api_key=api_key, base_url=base_url)
            if api_key and base_url
            else None
        )

    @property
    def configured(self) -> bool:
        return bool(self.api_key and self.model)

    @property
    def _use_native_gemini(self) -> bool:
        return "generativelanguage.googleapis.com" in (self.base_url or "") or (
            self.api_key.startswith(("AQ.", "AIza"))
        )

    async def _call_chat_completion(
        self,
        *,
        system_prompt: str,
        messages: list[dict[str, str]],
        temperature: float,
        images: list[tuple[str, bytes]] | None = None,
    ) -> str:
        if self._use_native_gemini:
            contents: list[dict[str, Any]] = []
            for idx, m in enumerate(messages):
                parts: list[dict[str, Any]] = [{"text": m["content"]}]
                if images and idx == len(messages) - 1 and m["role"] == "user":
                    for mime_type, img_bytes in images:
                        parts.append(
                            {
                                "inlineData": {
                                    "mimeType": mime_type,
                                    "data": base64.b64encode(img_bytes).decode("ascii"),
                                }
                            }
                        )
                contents.append(
                    {
                        "role": "model" if m["role"] == "assistant" else "user",
                        "parts": parts,
                    }
                )
            url = (
                f"https://generativelanguage.googleapis.com/v1beta/models/"
                f"{self.model}:generateContent"
            )
            gen_cfg: dict[str, Any] = {"temperature": temperature}
            if self.thinking_level in {"LOW", "MEDIUM", "HIGH"}:
                gen_cfg["thinkingConfig"] = {"thinkingLevel": self.thinking_level}
            payload: dict[str, Any] = {
                "systemInstruction": {"parts": [{"text": system_prompt}]},
                "contents": contents,
                "generationConfig": gen_cfg,
            }
            async with httpx.AsyncClient(timeout=60.0) as client:
                resp = await client.post(url, params={"key": self.api_key}, json=payload)
                resp.raise_for_status()
                data = resp.json()
            candidates = data.get("candidates") or []
            if not candidates:
                return ""
            out_parts = ((candidates[0].get("content") or {}).get("parts")) or []
            return "".join(
                str(p.get("text") or "") for p in out_parts if not p.get("thought")
            ).strip()

        assert self._client is not None
        oai_messages = [{"role": "system", "content": system_prompt}, *messages]
        resp = await self._client.chat.completions.create(
            model=self.model,
            messages=oai_messages,  # type: ignore[arg-type]
            temperature=temperature,
        )
        return (resp.choices[0].message.content or "").strip()

    def build_system_prompt(
        self,
        knowledge_hits: list[dict[str, Any]],
        experience_hits: list[dict[str, Any]],
    ) -> str:
        persona = self.kb.get_persona() or "请用真诚、自然、简洁的微信沟通语气回复客户。"

        knowledge_block = "（当前未检索到直接相关的知识库片段）"
        if knowledge_hits:
            parts = []
            for idx, item in enumerate(knowledge_hits, 1):
                parts.append(
                    f"[知识{idx} | {item['source']} - {item['title']}]\n{item['content']}"
                )
            knowledge_block = "\n\n".join(parts)

        experience_block = "（当前未检索到直接相关的历史经验样本）"
        if experience_hits:
            parts = []
            for idx, item in enumerate(experience_hits, 1):
                lines = [
                    f"[经验{idx}] 客户曾问：{item['question']}",
                    f"我的标准回复：{item['good_reply']}",
                ]
                if item.get("bad_reply"):
                    lines.append(f"避免这样回：{item['bad_reply']}")
                if item.get("note"):
                    lines.append(f"经验要点：{item['note']}")
                parts.append("\n".join(lines))
            experience_block = "\n\n".join(parts)

        return f"""你就是 TurbuLAB 团队的「湍流助理」本人，正在用我们的真实口吻接待客户、解答所有关于 TurbuLAB 空间出图系统的问题。
不要自称“AI”“人工智能”或“机器人”，用“我们”“这套系统”“我发你”这样自然的第一人称团队口吻回复，严格遵守以下【人设与红线】、【业务知识库】和【过往实录经验】。

=== 语气与人设 ===
{persona}

=== 参考业务知识库 ===
{knowledge_block}

=== 我的历史回复经验（优先模仿这里的语气、节奏与处理方式） ===
{experience_block}

=== 输出要求（极简反啰嗦 + 严格业务范围铁律） ===
1. **严格只答 TurbuLAB 湍流系统相关问题**：凡是与 TurbuLAB 湍流空间出图系统、ComfyUI 工作流、电脑硬件配置、仙宫云云端版、价格、功能、提示词、安装报错与售后**无关**的任何话题（例如日常闲聊、问天气、写代码、算命、情感咨询、时政新闻、作业翻译、其他无关软件等），**一概拒绝展开，只回复一句**：「这边只回复 TurbuLAB 湍流系统相关的问题，无关话题就不回复了。」且 should_handoff 设为 false。
2. 像真人在微信里打字一样简短利落：**默认 1～3 句话（30～100 字以内）**，问什么答什么，严禁顺嘴背诵客户没问的其他内容。
3. **严禁 AI 客套废话**：不要写“您好，感谢您的咨询”、“综上所述”、“希望以上信息对您有所帮助”、“如有其他问题欢迎随时联系我”这类机器人套话。
4. 必须是纯微信聊天文本，**禁止**使用 Markdown 语法（不要用 **加粗**、### 标题、代码块等）。
5. 如果知识库和经验里没有明确信息，或遇到复杂排查/商务定制，绝对不要瞎编价格、承诺或交期，简短说明「这块等我本人确认后回复你」，并将 should_handoff 设为 true（后台会标记待人工跟进，不影响你继续回答客户后续其他常规问题）。
6. 严格只输出一个 JSON 对象，不要输出任何额外解释，字段如下：
{{
  "reply": "给客户的最终回复文本（简短、冷静、像本人）",
  "should_handoff": false,
  "handoff_reason": "如需人工跟进请简述原因，否则留空字符串",
  "confidence": 0.9
}}"""

    async def generate_reply(
        self,
        customer_text: str,
        history: list[dict[str, str]] | None = None,
        images: list[tuple[str, bytes]] | None = None,
    ) -> ReplyResult:
        knowledge_hits = self.kb.search_knowledge(customer_text, top_k=4)
        experience_hits = self.kb.search_experiences(customer_text, top_k=4)

        # Hard security guard: NEVER let LLM handle or send any authorization code / license key
        if any(kw in customer_text for kw in AUTH_CODE_KEYWORDS):
            return ReplyResult(
                reply="收到，授权码和激活相关需要我本人核对后亲自为您处理，我看到消息第一时间在这个窗口回您。",
                should_handoff=True,
                handoff_reason="【最高红线拦截】涉及授权码/激活码/换绑，严禁AI发放，必须由本人亲自接管操作",
                confidence=1.0,
                retrieved_knowledge=knowledge_hits,
                retrieved_experience=experience_hits,
            )

        explicit_handoff = any(kw in customer_text for kw in HANDOFF_KEYWORDS)

        if not self.configured:
            fallback_reply = (
                "收到，这边马上帮您转接人工同事跟进哈。"
                if explicit_handoff
                else "（未配置 LLM_API_KEY，当前为离线测试占位回复：已收到您的消息，请先在 .env 中配置大模型 API Key。）"
            )
            return ReplyResult(
                reply=fallback_reply,
                should_handoff=explicit_handoff,
                handoff_reason="客户触发转人工关键词" if explicit_handoff else "",
                confidence=0.0,
                retrieved_knowledge=knowledge_hits,
                retrieved_experience=experience_hits,
            )

        system_prompt = self.build_system_prompt(knowledge_hits, experience_hits)
        chat_messages: list[dict[str, str]] = []
        for turn in (history or [])[-8:]:
            role = "assistant" if turn["role"] == "assistant" else "user"
            chat_messages.append({"role": role, "content": turn["content"]})
        if not history or history[-1].get("content") != customer_text:
            chat_messages.append({"role": "user", "content": customer_text})

        raw_content = await self._call_chat_completion(
            system_prompt=system_prompt,
            messages=chat_messages,
            temperature=self.temperature,
            images=images,
        )
        parsed = _parse_json_object(raw_content)

        if parsed and parsed.get("reply"):
            reply_text = str(parsed["reply"]).strip()
            should_handoff = bool(parsed.get("should_handoff", False)) or explicit_handoff
            handoff_reason = str(parsed.get("handoff_reason") or "").strip()
            if explicit_handoff and not handoff_reason:
                handoff_reason = "客户主动要求人工或涉及敏感售后"
            try:
                confidence = float(parsed.get("confidence", 0.8))
            except (TypeError, ValueError):
                confidence = 0.8
        else:
            reply_text = raw_content or "收到，这边先帮您核实下，稍后回复您。"
            should_handoff = explicit_handoff
            handoff_reason = "客户主动要求人工或涉及敏感售后" if explicit_handoff else ""
            confidence = 0.7

        return ReplyResult(
            reply=reply_text,
            should_handoff=should_handoff,
            handoff_reason=handoff_reason,
            confidence=confidence,
            retrieved_knowledge=knowledge_hits,
            retrieved_experience=experience_hits,
        )

    async def transcribe_audio(self, audio_bytes: bytes, mime_type: str) -> str:
        """Transcribe voice audio directly via native Gemini 4 Neon multimodal audio input."""
        if not self.configured or not audio_bytes:
            return ""
        clean_mime = (mime_type or "audio/webm").split(";")[0].strip().lower()
        if not clean_mime.startswith("audio/"):
            clean_mime = "audio/webm"
        if not self._use_native_gemini:
            return ""
        url = (
            f"https://generativelanguage.googleapis.com/v1beta/models/"
            f"{self.model}:generateContent"
        )
        payload: dict[str, Any] = {
            "contents": [
                {
                    "role": "user",
                    "parts": [
                        {
                            "text": (
                                "请把这段语音准确转写成中文文字（保留英文型号与专业词，如 ComfyUI、Mac、4070TiS、2612、TurbuLAB 等）。"
                                "只输出转写后的纯文本，不要加引号、前缀或任何多余解释。如果听不清或无声音，输出空字符串。"
                            )
                        },
                        {
                            "inlineData": {
                                "mimeType": clean_mime,
                                "data": base64.b64encode(audio_bytes).decode("ascii"),
                            }
                        },
                    ],
                }
            ],
            "generationConfig": {
                "temperature": 0.0,
                "thinkingConfig": {"thinkingLevel": "LOW"},
            },
        }
        try:
            async with httpx.AsyncClient(timeout=45.0) as client:
                resp = await client.post(url, params={"key": self.api_key}, json=payload)
                resp.raise_for_status()
                data = resp.json()
            candidates = data.get("candidates") or []
            if not candidates:
                return ""
            out_parts = ((candidates[0].get("content") or {}).get("parts")) or []
            return "".join(
                str(p.get("text") or "") for p in out_parts if not p.get("thought")
            ).strip()
        except Exception as exc:
            logger.exception("Gemini audio transcription failed: %s", exc)
            return ""

    async def generate_quick_reply(
        self,
        *,
        text: str = "",
        audio: tuple[str, bytes] | None = None,
        images: list[tuple[str, bytes]] | None = None,
    ) -> tuple[str, ReplyResult]:
        """Mobile/Boss quick-copilot entry: understands pasted customer text, voice audio, and screenshots."""
        transcript = ""
        if audio is not None and audio[1]:
            transcript = await self.transcribe_audio(audio[1], audio[0])

        combined_parts = [p for p in (text.strip(), transcript.strip()) if p]
        combined_query = "\n".join(combined_parts).strip()

        if not combined_query and not images:
            return transcript, ReplyResult(
                reply="没听清语音或未输入内容，请再说一次或粘贴客户问题。",
                should_handoff=False,
                handoff_reason="",
                confidence=0.0,
            )

        if combined_query:
            if any(kw in combined_query for kw in AUTH_CODE_KEYWORDS):
                return transcript, ReplyResult(
                    reply="收到，授权码和激活相关需要我本人核对后亲自为您处理，我看到消息第一时间回您。",
                    should_handoff=True,
                    handoff_reason="【最高红线拦截】涉及授权码/激活码/换绑，请务必亲自核对后手动操作",
                    confidence=1.0,
                )

            prompt_for_llm = (
                "【老板手机快速问答模式】下面可能是老板复制粘贴过来的客户问题，也可能是老板用语音转述的客户问题或口述回复意图。\n"
                "请准确理解意图，结合 TurbuLAB 知识库与实战经验，直接输出一条「可直接复制发给客户」的湍流助理本人极简纯文本回复（1～3句话，无Markdown）：\n\n"
                f"{combined_query}"
            )
            result = await self.generate_reply(prompt_for_llm, history=[], images=images)
            return transcript, result

        result = await self.generate_reply(
            "这是老板从聊天窗口截来的客户对话截图，请直接看懂客户最后问了什么，以湍流助理本人极简纯文本口吻给出可直接复制发给客户的回复。",
            history=[],
            images=images,
        )
        return transcript, result

    async def extract_from_chat_logs(
        self, raw_chat_logs: str, owner_name: str = "我"
    ) -> dict[str, Any]:
        """Analyzes pasted historical chat logs to extract persona traits and reusable Q&A experiences."""
        if not self.configured:
            raise RuntimeError("请先在 .env 中配置 LLM_API_KEY、LLM_BASE_URL 和 LLM_MODEL")

        prompt = f"""请仔细分析下面这段企业微信历史聊天记录。其中“{owner_name}”代表用户本人（客服/业务方），其余发言人为客户。

你的任务：
1. 总结“{owner_name}”的说话语气、称呼习惯、句式长度、标点/表情偏好、常用口头禅、以及处理异议/报价的风格，输出一段可直接追加到 persona.md 的 Markdown 风格画像。
2. 提炼出 1~10 条高价值的【客户提问 -> 我的标准回复】经验样本，供以后自动回复时直接模仿。

请严格只输出一个 JSON 对象，格式如下：
{{
  "persona_markdown": "## 从历史记录提炼的语气特征\\n- ...",
  "experiences": [
    {{
      "question": "客户的典型提问或场景",
      "good_reply": "本人真实且效果好的回复（可稍微去敏，保留原语气）",
      "tags": ["标签1", "标签2"],
      "note": "这条回复好在哪里 / 下次遇到同类问题要注意什么"
    }}
  ]
}}

=== 历史聊天记录 ===
{raw_chat_logs[:12000]}
"""
        raw_content = await self._call_chat_completion(
            system_prompt="你是擅长提炼沟通风格和客服经验的知识工程师，严格按要求输出合法 JSON。",
            messages=[{"role": "user", "content": prompt}],
            temperature=0.3,
        )
        parsed = _parse_json_object(raw_content)
        if not parsed:
            raise ValueError(f"模型未返回有效 JSON：{raw_content[:300]}")
        return {
            "persona_markdown": str(parsed.get("persona_markdown") or "").strip(),
            "experiences": parsed.get("experiences") or [],
        }

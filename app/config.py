from pathlib import Path
from typing import Literal

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # WeCom KF credentials
    wecom_corp_id: str = ""
    wecom_kf_secret: str = ""
    wecom_callback_token: str = ""
    wecom_encoding_aes_key: str = ""
    wecom_handoff_servicer_userid: str = ""

    # WeCom 智能机器人 (AI Bot) API 模式配置
    # 方式一（强烈推荐，免公网IP/内网穿透）：WebSocket 长连接模式
    wecom_aibot_bot_id: str = ""
    wecom_aibot_secret: str = ""
    wecom_aibot_ws_url: str = "wss://openws.work.weixin.qq.com"
    # 方式二（可选）：智能机器人 HTTP 回调模式
    wecom_aibot_callback_token: str = ""
    wecom_aibot_encoding_aes_key: str = ""

    # OpenAI-compatible / Native Gemini LLM settings
    llm_api_key: str = ""
    llm_base_url: str = "https://generativelanguage.googleapis.com/v1beta/openai/"
    llm_model: str = "gemini-4-neon"
    llm_thinking_level: str = "MEDIUM"
    llm_temperature: float = 0.3

    # Runtime strategy
    reply_mode: Literal["draft", "auto"] = "draft"
    max_message_age_seconds: int = 300
    history_turns: int = 8

    # Admin auth & security
    admin_username: str = "admin"
    admin_password: str = ""
    admin_session_secret: str = "turbulab-local-session-secret"

    # Server & storage
    host: str = "0.0.0.0"
    port: int = 8000
    data_dir: str = "data"
    chat_storage_dir: str = ""
    max_chat_messages: int = 0  # 0 = unlimited; e.g. 100 on cloud server keeps only latest 100 messages

    @property
    def data_path(self) -> Path:
        path = Path(self.data_dir)
        path.mkdir(parents=True, exist_ok=True)
        (path / "knowledge").mkdir(parents=True, exist_ok=True)
        return path

    @property
    def chat_storage_path(self) -> Path:
        raw = self.chat_storage_dir.strip()
        if raw:
            path = Path(raw)
            path.mkdir(parents=True, exist_ok=True)
            return path
        return self.data_path

    @property
    def persona_path(self) -> Path:
        return self.data_path / "persona.md"

    @property
    def knowledge_dir(self) -> Path:
        return self.data_path / "knowledge"

    @property
    def experience_path(self) -> Path:
        return self.data_path / "experience.json"

    @property
    def db_path(self) -> Path:
        return self.chat_storage_path / "agent.db"

    @property
    def wecom_configured(self) -> bool:
        return bool(
            self.wecom_corp_id
            and self.wecom_kf_secret
            and self.wecom_callback_token
            and self.wecom_encoding_aes_key
        )

    @property
    def aibot_ws_configured(self) -> bool:
        return bool(self.wecom_aibot_bot_id and self.wecom_aibot_secret)

    @property
    def aibot_http_configured(self) -> bool:
        return bool(self.wecom_aibot_callback_token and self.wecom_aibot_encoding_aes_key)

    @property
    def llm_configured(self) -> bool:
        return bool(self.llm_api_key and self.llm_base_url and self.llm_model)


settings = Settings()

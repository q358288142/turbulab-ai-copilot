"""Async HTTP client for official WeCom Customer Service (微信客服) APIs."""

from __future__ import annotations

import asyncio
import time
from typing import Any

import httpx


class WeComAPIError(RuntimeError):
    """Raised when WeCom API returns a non-zero errcode."""

    def __init__(self, errcode: int, errmsg: str, endpoint: str) -> None:
        self.errcode = errcode
        self.errmsg = errmsg
        self.endpoint = endpoint
        super().__init__(f"WeCom API {endpoint} failed: errcode={errcode}, errmsg={errmsg}")


class WeComKFClient:
    BASE_URL = "https://qyapi.weixin.qq.com/cgi-bin"

    def __init__(self, corp_id: str, kf_secret: str) -> None:
        self.corp_id = corp_id
        self.kf_secret = kf_secret
        self._access_token: str = ""
        self._token_expires_at: float = 0.0
        self._token_lock = asyncio.Lock()
        self._http = httpx.AsyncClient(timeout=15.0)

    async def close(self) -> None:
        await self._http.aclose()

    async def get_access_token(self, force_refresh: bool = False) -> str:
        async with self._token_lock:
            now = time.time()
            if not force_refresh and self._access_token and now < self._token_expires_at:
                return self._access_token

            resp = await self._http.get(
                f"{self.BASE_URL}/gettoken",
                params={"corpid": self.corp_id, "corpsecret": self.kf_secret},
            )
            resp.raise_for_status()
            data = resp.json()
            if data.get("errcode", 0) != 0:
                raise WeComAPIError(
                    data.get("errcode", -1), data.get("errmsg", "unknown"), "gettoken"
                )
            self._access_token = data["access_token"]
            expires_in = int(data.get("expires_in", 7200))
            self._token_expires_at = now + max(60, expires_in - 300)
            return self._access_token

    async def _post(self, endpoint: str, payload: dict[str, Any]) -> dict[str, Any]:
        token = await self.get_access_token()
        resp = await self._http.post(
            f"{self.BASE_URL}/{endpoint}",
            params={"access_token": token},
            json=payload,
        )
        resp.raise_for_status()
        data = resp.json()
        # Retry once if token expired (40014 / 42001)
        if data.get("errcode") in (40014, 42001):
            token = await self.get_access_token(force_refresh=True)
            resp = await self._http.post(
                f"{self.BASE_URL}/{endpoint}",
                params={"access_token": token},
                json=payload,
            )
            resp.raise_for_status()
            data = resp.json()

        if data.get("errcode", 0) != 0:
            raise WeComAPIError(
                data.get("errcode", -1), data.get("errmsg", "unknown"), endpoint
            )
        return data

    async def sync_msg(
        self,
        *,
        open_kfid: str,
        cursor: str = "",
        token: str = "",
        limit: int = 1000,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "open_kfid": open_kfid,
            "limit": limit,
            "voice_format": 0,
        }
        if cursor:
            payload["cursor"] = cursor
        if token:
            payload["token"] = token
        return await self._post("kf/sync_msg", payload)

    async def send_text_msg(
        self,
        *,
        touser: str,
        open_kfid: str,
        content: str,
        msgid: str | None = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "touser": touser,
            "open_kfid": open_kfid,
            "msgtype": "text",
            "text": {"content": content},
        }
        if msgid:
            payload["msgid"] = msgid
        return await self._post("kf/send_msg", payload)

    async def send_welcome_menu(self, *, welcome_code: str) -> dict[str, Any]:
        """Sends an official clickable msgmenu welcome message upon enter_session event."""
        payload: dict[str, Any] = {
            "code": welcome_code,
            "msgtype": "msgmenu",
            "msgmenu": {
                "head_content": "你好，这里是 TurbuLAB 湍流 AI 空间出图系统。直接发问题就行，也可以点下面快速了解：",
                "list": [
                    {
                        "type": "click",
                        "click": {"id": "q_price", "content": "多少钱，买了具体拿到什么"},
                    },
                    {
                        "type": "click",
                        "click": {"id": "q_spec", "content": "我的电脑配置能不能跑"},
                    },
                    {
                        "type": "click",
                        "click": {"id": "q_cloud", "content": "云端版怎么收费，都能做什么功能"},
                    },
                ],
                "tail_content": "涉及授权码或下单确认，我会本人亲自为您处理。",
            },
        }
        return await self._post("kf/send_msg_on_event", payload)

    async def get_service_state(
        self, *, open_kfid: str, external_userid: str
    ) -> dict[str, Any]:
        """Returns service_state:
        0: 未处理, 1: 智能助手接待, 2: 待接入池排队, 3: 人工接待, 4: 已结束/未开始
        """
        return await self._post(
            "kf/service_state/get",
            {"open_kfid": open_kfid, "external_userid": external_userid},
        )

    async def transfer_service_state(
        self,
        *,
        open_kfid: str,
        external_userid: str,
        service_state: int,
        servicer_userid: str = "",
    ) -> dict[str, Any]:
        """Transfer session state (e.g., 2=待接入池, 3=指定人工接待)."""
        payload: dict[str, Any] = {
            "open_kfid": open_kfid,
            "external_userid": external_userid,
            "service_state": service_state,
        }
        if servicer_userid:
            payload["servicer_userid"] = servicer_userid
        return await self._post("kf/service_state/trans", payload)

    async def list_kf_accounts(self) -> list[dict[str, Any]]:
        data = await self._post("kf/account/list", {"offset": 0, "limit": 100})
        return data.get("account_list", [])

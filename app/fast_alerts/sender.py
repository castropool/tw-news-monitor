"""Message texts and the Feishu calls that send them."""

from __future__ import annotations

import json
import logging
import time
from datetime import datetime

import httpx

from ..time_utils import TAIPEI
from .config import Channels
from .store import ANALYST, GROUP

logger = logging.getLogger(__name__)
BASE = "https://open.feishu.cn/open-apis"
AT_ALL = '<at user_id="all">所有人</at>\n'
CONNECT_ERRORS = (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout)


def clean(text: str | None, limit: int = 300) -> str:
    """Outside text on one line, without the angle brackets that Feishu would read as an @mention."""
    s = " ".join(str(text or "").split()).replace("<", "＜").replace(">", "＞")
    return s if len(s) <= limit else s[:limit - 1] + "…"


def clock(value: datetime | None) -> str:
    return value.astimezone(TAIPEI).strftime("%m-%d %H:%M") if value else "未注明"


def event_message(*, title: str, source_name: str, url: str, reason: str = "", published_at: datetime | None = None,
                  official: bool = False, unverified: str = "") -> str:
    head = "【突发事件提醒】" + (f"待核实：{unverified}" if unverified else "官方发布" if official else "媒体报道")
    lines = [head, "", f"事件：{clean(title)}"]
    if reason:
        lines.append(f"判断：{clean(reason)}")
    lines += [f"来源：{clean(source_name, 40)}｜发布 {clock(published_at)}", f"链接：{clean(url, 500)}"]
    return "\n".join(lines)


def for_group(message: str) -> str:
    return AT_ALL + message


def for_analyst(message: str, note: str = "", alert_id: int | None = None) -> str:
    """The analyst's copy carries the number used to correct it ("更正 12 …"): the group alert's
    when given, else its own ({id} is filled in on sending)."""
    return message + f"\n\n编号 {alert_id if alert_id is not None else '{id}'}{'｜' + note if note else ''}"


class Feishu:
    """The app bot.  Results: sent, pending (certainly not delivered), uncertain (may have arrived)."""

    def __init__(self, channels: Channels, client: httpx.Client | None = None):
        self.ch = channels
        self.client = client or httpx.Client(timeout=10, follow_redirects=False)
        self._token, self._until = "", 0.0

    def _bearer(self) -> str | None:
        if self._token and time.monotonic() < self._until:
            return self._token
        try:
            data = self.client.post(f"{BASE}/auth/v3/tenant_access_token/internal",
                                    json={"app_id": self.ch.app_id, "app_secret": self.ch.app_secret}).json()
        except (httpx.HTTPError, ValueError):
            return None
        if not isinstance(data, dict) or data.get("code") != 0 or not data.get("tenant_access_token"):
            logger.warning("Feishu auth failed: code=%s", data.get("code") if isinstance(data, dict) else None)
            return None
        self._token = data["tenant_access_token"]
        self._until = time.monotonic() + max(0, int(data.get("expire") or 0) - 300)
        return self._token

    def send(self, chat_id: str, content: dict, msg_type: str = "text") -> str:
        token = self._bearer()
        if token is None:
            return "pending"
        try:
            r = self.client.post(f"{BASE}/im/v1/messages", params={"receive_id_type": "chat_id"},
                                 headers={"Authorization": f"Bearer {token}"},
                                 json={"receive_id": chat_id, "msg_type": msg_type,
                                       "content": json.dumps(content, ensure_ascii=False)})
        except CONNECT_ERRORS:
            return "pending"
        except httpx.RequestError:
            return "uncertain"
        try:
            data = r.json()
        except ValueError:
            data = None
        code = data.get("code") if isinstance(data, dict) else None
        if r.is_success and code == 0:
            return "sent"
        logger.warning("Feishu send failed: http=%s code=%s", r.status_code, code)
        if 400 <= r.status_code < 500 or code:
            self._token = ""        # it may be the token; get a fresh one next time
            return "pending"
        return "uncertain"

    def text(self, chat_id: str, text: str) -> str:
        return self.send(chat_id, {"text": text})

    def reply(self, message_id: str, text: str) -> None:
        """A best-effort receipt under a member's message."""
        token = self._bearer()
        if token is None or self.ch.paused:
            return
        try:
            self.client.post(f"{BASE}/im/v1/messages/{message_id}/reply", headers={"Authorization": f"Bearer {token}"},
                             json={"msg_type": "text", "content": json.dumps({"text": text}, ensure_ascii=False)})
        except httpx.HTTPError as exc:
            logger.info("Feishu reply failed: %s", type(exc).__name__)

    def senders(self) -> dict:
        """Audience -> sender.  No sender means queued alerts of that audience wait, then expire."""
        out = {}
        if self.ch.paused or not (self.ch.app_id and self.ch.app_secret):
            return out
        if self.ch.group_chat and self.ch.live:
            out[GROUP] = lambda message: self.text(self.ch.group_chat, message)
        if self.ch.analyst_chat:
            out[ANALYST] = lambda message: self.text(self.ch.analyst_chat, message)
        return out

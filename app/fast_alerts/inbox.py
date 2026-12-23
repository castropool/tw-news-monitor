"""Reports from group members, and the analyst's decisions on them.

A member writes "@bot what I saw" in the group.  The analyst's chat gets it
with 确认 / 忽略 buttons (or types "确认 R3"), and only then does the group
hear of it.  The analyst's chat also takes "更正 12 <text>".

Events come over Feishu's long connection (``lark-oapi``), so the server needs
no public address, and with the ``im:message.group_at_msg:readonly`` scope the
bot is given only the messages that mention it.
"""

from __future__ import annotations

import json
import logging
import queue
import re
import threading
from dataclasses import dataclass
from datetime import datetime, timedelta

from . import lane, sender, store

logger = logging.getLogger(__name__)
COMMAND_RE = re.compile(r"^(确认|確認|忽略)\s*[Rr]?(\d+)$")
CORRECT_RE = re.compile(r"^更正\s*(\d+)\s+(.+)$", re.S)
HELP = "可用指令：确认 R3 ／ 忽略 R3 ／ 更正 12 更正内容"
PER_HOUR = 5


@dataclass(frozen=True, slots=True)
class Message:
    message_id: str
    chat_id: str
    sender: str
    text: str


@dataclass(frozen=True, slots=True)
class Press:
    chat_id: str
    sender: str
    action: str
    report: int


def plain_text(message_type: str, content: str) -> str:
    """The words of a text message, without the @mention placeholders."""
    if message_type != "text":
        return ""
    try:
        text = json.loads(content).get("text") or ""
    except (ValueError, AttributeError):
        return ""
    return re.sub(r"@_user_\d+|@_all", "", text).strip()


def card(report_id: int, text: str) -> dict:
    def button(label: str, action: str, style: str) -> dict:
        return {"tag": "button", "text": {"tag": "plain_text", "content": label}, "type": style,
                "value": {"action": action, "report": report_id}}

    return {"header": {"title": {"tag": "plain_text", "content": f"群成员回报 R{report_id}"}, "template": "orange"},
            "elements": [{"tag": "div", "text": {"tag": "plain_text", "content": text}},
                         {"tag": "action", "actions": [button("确认并发到群里", "confirm", "danger"),
                                                       button("忽略", "ignore", "default")]}]}


class Inbox:
    def __init__(self, conn, feishu, *, live: bool, analysts: set[str] = frozenset()):
        self.conn, self.feishu, self.live, self.analysts = conn, feishu, live, analysts

    def handle(self, event: Message | Press, now: datetime) -> None:
        ch = self.feishu.ch
        if isinstance(event, Press):
            if event.chat_id == ch.analyst_chat and self.may_decide(event.sender):
                self.say(self.decide(event.report, event.action == "confirm", event.sender, now))
        elif event.chat_id == ch.analyst_chat:
            self.command(event, now)
        elif event.chat_id == ch.group_chat:
            self.report(event, now)

    def may_decide(self, who: str) -> bool:
        return not self.analysts or who in self.analysts

    def say(self, text: str) -> None:
        if not self.feishu.ch.paused:
            self.feishu.text(self.feishu.ch.analyst_chat, text)

    def report(self, m: Message, now: datetime) -> int | None:
        if len(m.text) < 4:
            return None
        recent = self.conn.execute("SELECT COUNT(*) FROM reports WHERE sender = ? AND received_at >= ?",
                                   (m.sender, store.utc(now - timedelta(hours=1)))).fetchone()[0]
        if recent >= PER_HOUR:
            return None
        cur = self.conn.execute("INSERT OR IGNORE INTO reports(message_id, sender, text, received_at, status) "
                                "VALUES (?, ?, ?, ?, 'waiting')", (m.message_id, m.sender, m.text[:1000], store.utc(now)))
        self.conn.commit()
        if cur.rowcount != 1:       # Feishu delivers an event again when our answer was late
            return None
        rid = cur.lastrowid
        if not self.feishu.ch.paused:
            self.feishu.send(self.feishu.ch.analyst_chat, card(rid, sender.clean(m.text, 800)), "interactive")
            self.feishu.reply(m.message_id, "已收到，核实后会通知大家。")
        return rid

    def command(self, m: Message, now: datetime) -> None:
        if not self.may_decide(m.sender):
            return
        if hit := COMMAND_RE.match(m.text):
            self.say(self.decide(int(hit.group(2)), hit.group(1) != "忽略", m.sender, now))
        elif hit := CORRECT_RE.match(m.text):
            try:
                lane.correct(self.conn, int(hit.group(1)), hit.group(2), now)
                self.say(f"已更正提醒 {hit.group(1)}。")
            except (LookupError, ValueError) as exc:
                self.say(str(exc))
        else:
            self.say(HELP)

    def decide(self, rid: int, confirm: bool, who: str, now: datetime) -> str:
        row = self.conn.execute("SELECT * FROM reports WHERE id = ?", (rid,)).fetchone()
        if row is None:
            return f"没有回报 R{rid}。"
        taken = self.conn.execute("UPDATE reports SET status = ?, decided_by = ? WHERE id = ? AND status = 'waiting'",
                                  ("confirmed" if confirm else "ignored", who, rid))
        self.conn.commit()
        if taken.rowcount != 1:
            return f"R{rid} 已经处理过了。"
        if not confirm:
            return f"已忽略 R{rid}。"
        text = sender.clean(row["text"], 500)
        message = f"【突发事件提醒】群成员回报，已经分析员确认\n\n{text}\n回报时间：{sender.clock(datetime.fromisoformat(row['received_at']))}"
        alert_id = lane.raise_alert(self.conn, message, live=self.live, now=now, origin="member", title=text[:200],
                                    detected_at=datetime.fromisoformat(row["received_at"]))
        if alert_id is None:
            return f"R{rid} 已确认；同一事件此前已提醒过，没有重复发送。"
        self.conn.execute("UPDATE reports SET alert_id = ? WHERE id = ?", (alert_id, rid))
        self.conn.commit()
        return f"R{rid} 已确认，" + ("正在发到群里。" if self.live else "目前是试运行，没有发到群里。")


def start(channels) -> queue.Queue:
    """Listen in the background; events arrive on the returned queue."""
    out: queue.Queue = queue.Queue()

    def listen() -> None:
        try:
            import lark_oapi as lark
            from lark_oapi.event.callback.model.p2_card_action_trigger import P2CardActionTriggerResponse

            def on_message(data) -> None:
                m, who = data.event.message, data.event.sender.sender_id
                out.put(Message(m.message_id, m.chat_id, who.open_id or "", plain_text(m.message_type, m.content)))

            def on_press(data):
                value = data.event.action.value or {}
                if value.get("action") in ("confirm", "ignore") and str(value.get("report", "")).isdigit():
                    out.put(Press(data.event.context.open_chat_id, data.event.operator.open_id or "",
                                  value["action"], int(value["report"])))
                return P2CardActionTriggerResponse({"toast": {"type": "info", "content": "已收到"}})

            handler = (lark.EventDispatcherHandler.builder("", "").register_p2_im_message_receive_v1(on_message)
                       .register_p2_card_action_trigger(on_press).build())
            lark.ws.Client(channels.app_id, channels.app_secret, event_handler=handler,
                           log_level=lark.LogLevel.WARNING).start()
        except Exception as exc:  # noqa: BLE001 - the rest of the lane goes on without member reports
            logger.error("Member reports are off: %s: %s", type(exc).__name__, exc)

    threading.Thread(target=listen, daemon=True, name="feishu-inbox").start()
    return out

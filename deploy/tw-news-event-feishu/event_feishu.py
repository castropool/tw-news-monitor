"""Write newly qualified event reports and deliver them to one Feishu group."""
from datetime import datetime, timedelta, timezone
import json
import logging
import os
from pathlib import Path

import httpx

from app import event_reports as events
from app.database import Database
from app.fast_alerts import config as fast_config, sender as fast_sender, store as fast_store
from app.fast_alerts.judge import EDITORIAL_STANDARD, is_drill
from app.settings import get_settings

logger = logging.getLogger("event_feishu")
HEADER = "【台海战略研判】突发事件专报"


class EditorialJudge:
    def __init__(self, client):
        self.client = client
        self.model = getattr(client, "model", None)

    def analyze(self, prompt, payload):
        return self.client.analyze(prompt + "\n" + EDITORIAL_STANDARD, payload)


def prepare_outbox(conn):
    events.ensure_tables(conn)
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS event_feishu_outbox (
            event_id TEXT PRIMARY KEY,
            folder TEXT NOT NULL,
            next_part INTEGER NOT NULL DEFAULT 0,
            status TEXT NOT NULL DEFAULT 'pending'
        );
        CREATE TABLE IF NOT EXISTS event_feishu_group_alert (
            event_id TEXT PRIMARY KEY,
            folder TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'pending'
        );
        CREATE TEMP TRIGGER IF NOT EXISTS queue_automatic_event_report
        AFTER UPDATE OF status ON main.event_reports
        WHEN OLD.status = 'pending' AND NEW.status = 'draft'
        BEGIN
            INSERT OR IGNORE INTO event_feishu_outbox(event_id, folder)
            VALUES (NEW.event_id, NEW.folder);
        END;
    """)


def expected_folder(event_id):
    root = events.reports_root().resolve()
    folder = root / event_id[4:12] / event_id
    if folder.resolve() != folder or not folder.is_relative_to(root):
        raise ValueError("Invalid report folder")
    return folder


def message_parts(folder, mention_open_id=""):
    import re as _re
    raw = (folder / "generated.md").read_text(encoding="utf-8").strip()
    cleaned_lines = [
        ln for ln in raw.splitlines()
        if not ln.startswith(("> 状态：", "> 突发判定：", "> 狀態：", "> 突發判定："))
    ]
    report = "\n".join(cleaned_lines)
    report = _re.sub(r"〔\??\d+〕", "", report)
    report = report.replace("「", "“").replace("」", "”").replace("『", "‘").replace("』", "’")
    report = _re.sub(r"\n{3,}", "\n\n", report).strip()
    if not report:
        raise ValueError("Empty report")
    message = report
    # Keep each serialized text payload comfortably below the bot's 20 KB limit.
    parts = []
    while len(message) > 2800:
        end = message.rfind("\n", 1400, 2800)
        end = 2800 if end < 0 else end + 1
        parts.append(message[:end])
        message = message[end:]
    parts.append(message)
    mention = f'<at user_id="{mention_open_id}"></at>\n' if mention_open_id else ""
    return [
        f"{HEADER}（{i}/{len(parts)}）\n{mention if i == 1 else ''}\n{part}"
        for i, part in enumerate(parts, 1)
    ]



def _clean_text(raw: str) -> str:
    import re as _re
    out = _re.sub(r"〔\??\d+〕", "", raw)
    out = out.replace("「", "“").replace("」", "”").replace("『", "‘").replace("』", "’")
    return _re.sub(r"\n{3,}", "\n\n", out).strip()


def group_alert_message(folder: Path) -> str:
    title = ""
    summary = ""
    meta_path = folder / "meta.json"
    if meta_path.exists():
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        title = str(meta.get("report_title") or meta.get("trigger_title") or "").strip()
        summary = str(meta.get("summary") or "").strip()
    if not summary:
        raw = (folder / "generated.md").read_text(encoding="utf-8").strip()
        lines = [
            ln.strip() for ln in raw.splitlines()
            if ln.strip() and not ln.lstrip().startswith(("#", ">"))
        ]
        summary = lines[0] if lines else ""
        if not title:
            for ln in raw.splitlines():
                if ln.startswith("# "):
                    title = ln[2:].removeprefix("突发事件专报：").strip()
                    break
    title = _clean_text(title)
    summary = _clean_text(summary)
    if len(summary) > 400:
        summary = summary[:399].rstrip("，。；、 ") + "…"
    if not (title or summary):
        raise ValueError("Empty alert content")
    parts = [
        "<at user_id=\"all\">所有人</at>",
        "【突发事件提醒】检测到台海相关突发事件",
        "",
    ]
    if title:
        parts.append(f"事件：{title}")
    if summary:
        parts.append(f"简要情况：{summary}")
    return "\n".join(parts)


def alert_now(event, judgment, alert_sender, now, *, path=None):
    """Tell the group as soon as the event is judged, before its report is written.

    Goes through the ledger shared with the fast-alert service: whichever finds
    the event first alerts, and an undelivered alert is tried again next run.
    PLA drills are not alerted on (user decision 2026-12-23); their reports
    are written as before.
    """
    if alert_sender is None:
        return
    title, etype, url, source, published = event
    if is_drill(title, fast_config.load_config()):
        return
    published = events._aware(published)
    message = fast_sender.for_group(fast_sender.event_message(
        title=title, source_name=source or "", url=url or "", reason=judgment.get("reason") or "", published_at=published))
    ledger = fast_store.connect(path)
    try:
        fast_store.claim_alert(ledger, audience=fast_store.GROUP, origin="event_report", title=title, etype=etype, url=url,
                               source_name=source, message=message, published_at=published, detected_at=now, now=now)
    finally:
        ledger.close()


def flush_alerts(alert_sender, now, *, path=None):
    if alert_sender is None:
        return
    ledger = fast_store.connect(path)
    try:
        fast_store.flush_alerts(ledger, {fast_store.GROUP: alert_sender}, now)
    finally:
        ledger.close()


def first_report(conn, event_id):
    """(title, type, url, source, published) of the event's first report."""
    return conn.execute(
        """SELECT m.title, e.type, m.url, a.source_name, COALESCE(a.published_at, a.fetched_at)
           FROM event_report_articles m JOIN event_reports e USING (event_id) LEFT JOIN articles a ON a.url = m.url
           WHERE m.event_id = ? ORDER BY COALESCE(a.published_at, a.fetched_at), m.url LIMIT 1""", (event_id,)).fetchone()


def dispatch_group_alerts(conn, alert_sender):
    """Alerts queued before 2026-12-23, when they waited for the written report."""
    if alert_sender is None:
        return
    rows = conn.execute(
        "SELECT event_id, folder FROM event_feishu_group_alert WHERE status='pending' ORDER BY event_id"
    ).fetchall()
    for event_id, path in rows:
        try:
            folder = expected_folder(event_id)
            if Path(path) != folder:
                raise ValueError("Unexpected report folder")
            text = group_alert_message(folder)
        except (OSError, ValueError, KeyError):
            logger.error("Alert files need attention: %s", event_id)
            continue
        conn.execute("UPDATE event_feishu_group_alert SET status='sending' WHERE event_id=?", (event_id,))
        conn.commit()
        result = alert_sender(text)
        conn.execute("UPDATE event_feishu_group_alert SET status=? WHERE event_id=?", (result, event_id))
        conn.commit()
        if result == "sent":
            logger.info("Feishu group alert delivered: %s", event_id)
        else:
            logger.warning("Feishu group alert %s: %s", event_id, result)

def post_part(client, webhook, text):
    try:
        response = client.post(webhook, json={"msg_type": "text", "content": {"text": text}})
    except (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout):
        return "pending"
    except httpx.RequestError:
        return "uncertain"
    if 400 <= response.status_code < 500:
        return "pending"
    if not response.is_success:
        return "uncertain"
    try:
        result = response.json()
    except ValueError:
        return "uncertain"
    if not isinstance(result, dict):
        return "uncertain"
    code = result.get("code", result.get("StatusCode"))
    if code == 0:
        return "sent"
    return "uncertain" if code is None else "pending"


def post_part_app(client, app_id, app_secret, chat_id, text):
    try:
        auth_resp = client.post(
            "https://open.feishu.cn/open-apis/auth/v3/tenant_access_token/internal",
            json={"app_id": app_id, "app_secret": app_secret},
        )
    except (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout, httpx.RequestError):
        return "pending"
    if not auth_resp.is_success:
        return "pending"
    try:
        auth_data = auth_resp.json()
    except ValueError:
        return "pending"
    if not isinstance(auth_data, dict) or auth_data.get("code") != 0:
        return "pending"
    token = auth_data.get("tenant_access_token")
    if not token:
        return "pending"
    try:
        response = client.post(
            "https://open.feishu.cn/open-apis/im/v1/messages",
            params={"receive_id_type": "chat_id"},
            headers={"Authorization": f"Bearer {token}"},
            json={
                "receive_id": chat_id,
                "msg_type": "text",
                "content": json.dumps({"text": text}, ensure_ascii=False),
            },
        )
    except (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout):
        return "pending"
    except httpx.RequestError:
        return "uncertain"
    if 400 <= response.status_code < 500:
        return "pending"
    if not response.is_success:
        return "uncertain"
    try:
        result = response.json()
    except ValueError:
        return "uncertain"
    if not isinstance(result, dict):
        return "uncertain"
    code = result.get("code", result.get("StatusCode"))
    if code == 0:
        return "sent"
    return "uncertain" if code is None else "pending"


def send_docx_app(app_id, app_secret, chat_id, docx_path: Path) -> str:
    """Upload and send the formatted .docx attachment via Feishu app bot."""
    try:
        from app.feishu import send_document
        send_document(docx_path, app_id, app_secret, chat_id)
        return "sent"
    except Exception as exc:  # noqa: BLE001
        logger.warning("Feishu docx send failed (%s): %s", docx_path.name, exc)
        return "pending"


def _resolve_docx(folder: Path) -> Path | None:
    try:
        meta = json.loads((folder / "meta.json").read_text(encoding="utf-8"))
        name = str(meta.get("docx_file") or "").strip()
        if name:
            cand = folder / name
            if cand.exists():
                return cand
    except (OSError, ValueError):
        pass
    fallback = folder / "report.docx"
    return fallback if fallback.exists() else None


def dispatch(conn, client, webhook, mention_open_id="", file_sender=None):
    rows = conn.execute(
        "SELECT event_id, folder, next_part FROM event_feishu_outbox WHERE status='pending' ORDER BY event_id"
    ).fetchall()
    for event_id, path, part in rows:
        try:
            folder = expected_folder(event_id)
            if Path(path) != folder:
                raise ValueError("Unexpected report folder")
            parts = message_parts(folder, mention_open_id=mention_open_id)
            docx_path = _resolve_docx(folder) if file_sender is not None else None
        except (OSError, ValueError, KeyError):
            logger.error("Report files need attention: %s", event_id)
            continue
        total_steps = len(parts) + (1 if docx_path is not None else 0)
        for index in range(part, total_steps):
            # A crash or lost response after POST needs reconciliation before resend.
            conn.execute("UPDATE event_feishu_outbox SET status='sending' WHERE event_id=?", (event_id,))
            conn.commit()
            if index < len(parts):
                result = webhook(parts[index]) if callable(webhook) else post_part(client, webhook, parts[index])
            else:
                result = file_sender(docx_path)
            if result == "sent":
                new_status = "sent" if index + 1 == total_steps else "pending"
                conn.execute("UPDATE event_feishu_outbox SET status=?, next_part=? WHERE event_id=?",
                             (new_status, index + 1, event_id))
                conn.commit()
                if new_status == "sent":
                    logger.info("Feishu report delivered: %s", event_id)
                continue
            conn.execute("UPDATE event_feishu_outbox SET status=? WHERE event_id=?", (result, event_id))
            conn.commit()
            logger.warning("Feishu report %s: %s", event_id, result)
            break


def scan(db, cfg, started_at, now, deliver, alert=lambda event, judgment: None):
    conn = db.conn
    settings = cfg["settings"]
    candidates = [item for item in events.recent_candidates(db, cfg, now) if started_at <= item.when <= now]
    events.assign(conn, candidates, cfg, now)
    start = max(started_at, now - timedelta(hours=int(settings.get("expire_hours", 24))))
    due = now - timedelta(minutes=int(settings.get("settle_minutes", 0)))
    pending = conn.execute(
        """SELECT event_id FROM event_reports WHERE status='pending' AND attempts < 3
           AND julianday(first_seen) BETWEEN julianday(?) AND julianday(?)
           ORDER BY CASE level WHEN 'critical' THEN 0 ELSE 1 END, score DESC, first_seen""",
        (start.isoformat(), due.isoformat()),
    ).fetchall()
    room = max(0, int(settings.get("daily_max", 5)) - events.written_today(conn, now))
    rules = events._rules()
    client = events._judge_client()
    judge = EditorialJudge(client) if client is not None else None
    to_write = []
    # Judge and alert on every event first: neither the daily cap on reports nor
    # the minutes it takes to write one may hold an alert back.
    for (event_id,) in pending:
        j = events.judge_event(db, event_id, cfg, now, rules=rules, client=judge)
        if j.get("error"):
            if j["error"] == "budget_exceeded":
                break
            conn.execute("UPDATE event_reports SET attempts=attempts+1, error=? WHERE event_id=?",
                         ("突發判定失敗", event_id))
            conn.commit()
            continue
        verdict = events.outcome(j)
        if verdict in {"not_sudden", "not_key"}:
            conn.execute("UPDATE event_reports SET status=? WHERE event_id=?", (verdict, event_id))
            conn.commit()
        if verdict != "write":
            continue
        try:
            alert(first_report(conn, event_id), j)
        except Exception:  # an alert that fails must not cost the report
            logger.exception("Group alert failed: %s", event_id)
        to_write.append((event_id, j))
    for event_id, j in to_write:
        if room == 0:
            break
        if expected_folder(event_id).exists():
            logger.warning("Existing report directory preserved: %s", event_id)
            continue
        result = events.generate(db, event_id, cfg, now, fetch=False, sudden=j.get("reasons", []))
        if result["status"] == "draft":
            room -= 1
            deliver()
        elif result.get("error") == "budget_exceeded":
            break


def main():
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    logging.getLogger("httpx").setLevel(logging.CRITICAL)
    settings = get_settings()
    raw_webhook = os.getenv("EVENT_FEISHU_WEBHOOK", "").strip()
    if raw_webhook:
        try:
            webhook = httpx.URL(raw_webhook)
        except httpx.InvalidURL:
            raise SystemExit("Event Feishu webhook is invalid.") from None
        if (webhook.scheme != "https" or webhook.host != "open.feishu.cn"
                or not webhook.path.startswith("/open-apis/bot/v2/hook/")):
            raise SystemExit("Event Feishu webhook is missing or invalid.")
        sender_factory = lambda client: (lambda text: post_part(client, webhook, text))
        alert_sender_factory = None
        file_sender = None
    else:
        app_id = (os.getenv("EVENT_FEISHU_APP_ID", "") or os.getenv("FEISHU_APP_ID", "")).strip()
        app_secret = (os.getenv("EVENT_FEISHU_APP_SECRET", "") or os.getenv("FEISHU_APP_SECRET", "")).strip()
        chat_id = (os.getenv("EVENT_FEISHU_CHAT_ID", "") or os.getenv("FEISHU_CHAT_ID", "")).strip()
        alert_chat_id = (os.getenv("EVENT_FEISHU_ALERT_CHAT_ID", "") or os.getenv("FEISHU_CHAT_ID", "")).strip()
        if not (app_id and app_secret and chat_id):
            raise SystemExit("Event Feishu webhook or app bot credentials are missing.")
        sender_factory = lambda client: (lambda text: post_part_app(client, app_id, app_secret, chat_id, text))
        alert_sender_factory = (
            (lambda client: (lambda text: post_part_app(client, app_id, app_secret, alert_chat_id, text)))
            if alert_chat_id and alert_chat_id != chat_id
            else None
        )
        file_sender = lambda docx_path: send_docx_app(app_id, app_secret, chat_id, docx_path)
    now = datetime.now(timezone.utc)
    checkpoint = Path(os.environ["STATE_DIRECTORY"]) / "started_at"
    # Start with new events after activation, keeping preexisting drafts outside the queue.
    if not checkpoint.exists():
        with checkpoint.open("x", encoding="utf-8") as stream:
            configured_at = datetime.fromtimestamp(Path("/etc/tw-news-event-feishu.env").stat().st_mtime, tz=timezone.utc)
            stream.write(min(now, configured_at).isoformat())
    started_at = datetime.fromisoformat(checkpoint.read_text(encoding="utf-8"))
    with Database(settings.news_db_path) as db, httpx.Client(timeout=15, follow_redirects=False) as client:
        prepare_outbox(db.conn)
        sender = sender_factory(client)
        alert_sender = alert_sender_factory(client) if alert_sender_factory is not None else None
        mention_open_id = os.getenv("EVENT_FEISHU_AT_OPEN_ID", "").strip()
        def deliver():
            dispatch(db.conn, client, sender, mention_open_id=mention_open_id, file_sender=file_sender)
            dispatch_group_alerts(db.conn, alert_sender)
        def alert(event, judgment):
            alert_now(event, judgment, alert_sender, now)
            flush_alerts(alert_sender, now)
        try:
            flush_alerts(alert_sender, now)
        except Exception:
            logger.exception("Queued group alerts failed")
        deliver()
        scan(db, events.load_config(), started_at, now, deliver, alert)


if __name__ == "__main__":
    main()


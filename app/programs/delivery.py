"""Scheduled drafting and Feishu delivery for the research programs.

Decisions recorded in the design doc (2026-11-14): output is for a team, in
the existing Feishu group; a daily digest each morning; weekly assessments on
Sunday; immediate alerts only for PLA activity anomalies and facts at formal
decision or higher on the evidence ladder; drafts are never sent, only
analyst-approved assessments.

Called from every regular run (``run_safe``); each part has its own switch
and does nothing until set:

- ``WEEKLY_AUTO_DRAFT=true``: on Sunday from ``WEEKLY_DRAFT_HOUR`` (default 9,
  Taipei) generate the draft for the week ending Saturday, for each program
  in ``WEEKLY_PROGRAMS`` (default P4), if it does not exist yet.
- ``PROGRAM_DELIVERY_ENABLED=true``: send to the regular notifier (the
  existing Feishu group when ``NOTIFIER=feishu``) the kinds listed in
  ``PROGRAM_DELIVERY_KINDS`` (default ``weekly``; user decision 2026-12-03:
  only the approved weekly report goes to the group for now):
    * ``weekly``: approved weekly assessments not yet sent;
    * ``daily``: the daily digest for yesterday, from ``DAILY_DIGEST_HOUR``
      (default 8);
    * ``alert``: new alerts (classes in ``DAILY_ALERT_CLASSES``) for today
      and yesterday;
    * ``event``: approved event reports (``app/event_reports.py``).
  The daily digest is written locally (``data/assessments/daily/``) from the
  digest hour either way, so the analyst can judge it before it is sent.

``python -m app.programs.delivery preview`` shows what the next run would
send without sending; ``skip --key ...`` marks a message as never to be sent
(e.g. an old approved pilot report that should not be backfilled).

Every message is sent at most once (table ``program_deliveries``).

Channel: the regular ``NOTIFIER`` by default, paused by ``DISABLE_FEISHU_SEND``.
``PROGRAM_NOTIFIER=feishu`` gives these messages their own channel (paused
only by ``PROGRAM_DISABLE_SEND``), so a server whose news digest is off or
console-only can still deliver the strategic messages.  Held or failed
messages are not marked sent and go out on a later run.  Never blocks news
delivery.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import logging
import os
import re
import sqlite3
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from .. import programs as prog
from ..time_utils import TAIPEI

logger = logging.getLogger(__name__)
HEADER = "【台海戰略研判】"
KINDS = ("weekly", "daily", "alert", "event")


def _flag(name: str) -> bool:
    return os.getenv(name, "").strip().lower() in ("1", "true", "yes", "on")


def _int(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, str(default)))
    except ValueError:
        return default


def delivery_kinds() -> set[str]:
    """Message kinds to send; ``weekly`` only unless PROGRAM_DELIVERY_KINDS says otherwise."""
    raw = os.getenv("PROGRAM_DELIVERY_KINDS", "").strip().lower()
    if not raw:
        return {"weekly"}
    if raw in ("all", "*"):
        return set(KINDS)
    return {k.strip() for k in raw.split(",") if k.strip() in KINDS}


def program_notifier_type() -> str | None:
    value = os.getenv("PROGRAM_NOTIFIER", "").strip().lower()
    return value or None


def sending_paused() -> bool:
    """With its own PROGRAM_NOTIFIER, only PROGRAM_DISABLE_SEND pauses program
    messages (DISABLE_FEISHU_SEND then governs the news digest alone)."""
    if program_notifier_type():
        return _flag("PROGRAM_DISABLE_SEND")
    return _flag("DISABLE_FEISHU_SEND")


def ensure_table(conn: sqlite3.Connection) -> None:
    conn.execute(
        "CREATE TABLE IF NOT EXISTS program_deliveries (key TEXT PRIMARY KEY, kind TEXT NOT NULL, sent_at TEXT NOT NULL)"
    )
    conn.commit()


def already_sent(conn: sqlite3.Connection, key: str) -> bool:
    ensure_table(conn)
    return conn.execute("SELECT 1 FROM program_deliveries WHERE key = ?", (key,)).fetchone() is not None


def send_once(conn: sqlite3.Connection, key: str, kind: str, text: str, notifier, *, now: datetime) -> str:
    """Send ``text`` unless ``key`` was sent before. Returns sent / duplicate / disabled / failed."""
    if already_sent(conn, key):
        return "duplicate"
    if sending_paused():
        return "disabled"
    try:
        ok = notifier.send_long(text)
    except Exception as exc:  # noqa: BLE001
        logger.warning("Program delivery %s failed: %s", key, exc)
        return "failed"
    if ok is False:
        return "failed"
    conn.execute("INSERT INTO program_deliveries(key, kind, sent_at) VALUES (?, ?, ?)", (key, kind, now.isoformat()))
    conn.commit()
    return "sent"


# ── weekly ────────────────────────────────────────────────────────────


def weekly_programs() -> list[str]:
    raw = os.getenv("WEEKLY_PROGRAMS", "P4")
    return [p.strip() for p in raw.split(",") if p.strip() in prog.PROGRAM_IDS]


def last_saturday(today: date) -> date:
    return today - timedelta(days=(today.weekday() - 5) % 7 or 7)


def auto_draft(conn: sqlite3.Connection, now: datetime) -> list[str]:
    """Sunday drafts for the week ending Saturday; returns programs drafted."""
    from ..pilot import weekly as pw

    local = now.astimezone(TAIPEI)
    if local.weekday() != 6 or local.hour < _int("WEEKLY_DRAFT_HOUR", 9):
        return []
    week_end = last_saturday(local.date())
    done = []
    if os.getenv("WEEKLY_FORMAT", "combined").strip().lower() == "combined":
        # One combined report for all six programs (decided 2026-12-02).
        from . import combined

        if pw.read_meta(week_end, combined.PROGRAM) is None:
            pw.write_draft(combined.build(conn, week_end, now=now), week_end, now=now)
            done.append(combined.PROGRAM)
        return done
    for pid in weekly_programs():
        if pw.read_meta(week_end, pid) is not None:
            continue
        from . import weekly as gw

        draft = gw.build_draft(conn, pid, week_end, now=now)
        pw.write_draft(draft, week_end, now=now)
        done.append(pid)
    return done


def approved_assessments() -> list[tuple[str, date, str]]:
    """(program, week_end, approved text) for every approved assessment on disk."""
    from ..pilot import weekly as pw

    out = []
    for pid in (*prog.PROGRAM_IDS, "ALL"):
        folder = pw.assessment_dir(pid)
        for meta_path in sorted(folder.glob("*/meta.json")) if folder.exists() else []:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
            approved = meta_path.parent / "approved.md"
            if meta.get("status") == "approved" and approved.exists():
                out.append((pid, date.fromisoformat(meta["week_end"]), approved.read_text(encoding="utf-8")))
    return out


def _without_status(text: str) -> str:
    """The status line (and an event report's suddenness verdict) is for the analyst, not the readers."""
    body = "\n".join(line for line in text.splitlines() if not line.startswith(("> 狀態：", "> 突發判定：", "> 状态：", "> 突发判定：")))
    return re.sub(r"\n{3,}", "\n\n", body).strip()


def event_message(text: str) -> str:
    return f"{HEADER}事件報告（已經分析員核准）\n\n{_without_status(text)}"


def weekly_message(pid: str, week_end: date, text: str) -> str:
    mention = '\n<at user_id="all">所有人</at>' if _flag("WEEKLY_FEISHU_AT_ALL") else ""
    if pid == "ALL":
        from .combined import TITLE

        return f"{HEADER}{TITLE}（已經分析員核准）截至 {week_end}{mention}\n\n{_without_status(text)}"
    name = prog.program(pid)["name"]
    return f"{HEADER}{pid} {name} 週報（已經分析員核准）截至 {week_end}{mention}\n\n{text}"


# ── daily digest and alerts ───────────────────────────────────────────


def alert_key(day: date, item: dict) -> str:
    digest = hashlib.sha256(f"{item['class']}|{item['text']}".encode("utf-8")).hexdigest()[:16]
    return f"alert:{day}:{digest}"


def alert_message(day: date, item: dict) -> str:
    src = f"\n來源：{item['source']}" if item.get("source") else ""
    return f"{HEADER}即時警示 {day}\n[{','.join(item['programs'])}] {item['text']}{src}"


def daily_message(day: date, markdown: str) -> str:
    return (f"{HEADER}每日戰略摘要 {day}\n（自動整理，含未經分析員審核的自動抽取事實）\n\n"
            + markdown.split("\n", 2)[-1].lstrip())


def pending(conn: sqlite3.Connection, now: datetime, kinds: set[str] | None = None) -> list[tuple[str, str, str]]:
    """(key, kind, message) for everything the next run would send, oldest first."""
    from . import daily

    kinds = delivery_kinds() if kinds is None else kinds
    out: list[tuple[str, str, str]] = []
    if "weekly" in kinds:
        for pid, week_end, text in approved_assessments():
            key = f"weekly:{pid}:{week_end}"
            if not already_sent(conn, key):
                out.append((key, "weekly", weekly_message(pid, week_end, text)))
    if "event" in kinds:
        from .. import event_reports

        for event_id, text in event_reports.approved_reports(conn):
            key = f"event:{event_id}"
            if not already_sent(conn, key):
                out.append((key, "event", event_message(text)))
    local = now.astimezone(TAIPEI)
    if "alert" in kinds:
        for day in (local.date() - timedelta(days=1), local.date()):
            for item in daily.collect(conn, day):
                if item["alert"]:
                    key = alert_key(day, item)
                    if not already_sent(conn, key):
                        out.append((key, "alert", alert_message(day, item)))
    if "daily" in kinds and local.hour >= _int("DAILY_DIGEST_HOUR", 8):
        day = local.date() - timedelta(days=1)
        key = f"daily:{day}"
        if not already_sent(conn, key):
            items = daily.collect(conn, day)
            out.append((key, "daily", daily_message(day, daily.render(day, items, now))))
    return out


def write_daily_locally(conn: sqlite3.Connection, now: datetime) -> None:
    """Yesterday's digest as a local file (not sent), once, from the digest hour."""
    from . import daily

    local = now.astimezone(TAIPEI)
    if local.hour < _int("DAILY_DIGEST_HOUR", 8):
        return
    day = local.date() - timedelta(days=1)
    root = os.getenv("ASSESSMENT_ROOT", "").strip()
    folder = (Path(root) if root else Path(__file__).resolve().parents[2] / "data" / "assessments") / "daily"
    if (folder / f"{day}.md").exists():
        return
    items = daily.collect(conn, day)
    daily.write(day, daily.render(day, items, now), items)


def run(db, *, now: datetime | None = None, notifier=None) -> dict:
    now = now or datetime.now(timezone.utc)
    conn = db.conn
    result: dict = {}
    if _flag("WEEKLY_AUTO_DRAFT"):
        result["drafted"] = auto_draft(conn, now)
    if not _flag("PROGRAM_DELIVERY_ENABLED"):
        return result
    write_daily_locally(conn, now)
    if notifier is None:
        from ..notifier import create_notifier

        try:
            notifier = create_notifier(program_notifier_type())
        except SystemExit:  # the factory exits on missing Feishu settings; never stop the news run
            logger.warning("Program delivery skipped: notifier %r is not configured", program_notifier_type())
            result["status"] = "notifier_not_configured"
            return result
    sent: list[str] = []
    for key, kind, message in pending(conn, now):
        if send_once(conn, key, kind, message, notifier, now=now) == "sent":
            sent.append(key)
    result["sent"] = sent
    return result


def run_safe(db, **kw) -> dict:
    if db is None:
        return {}
    try:
        return run(db, **kw)
    except Exception as exc:  # noqa: BLE001 - must never block news delivery
        logger.warning("Program scheduling/delivery failed safely: %s", exc)
        return {"status": "error", "error": str(exc)}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m app.programs.delivery")
    sub = parser.add_subparsers(dest="cmd", required=True)
    pv = sub.add_parser("preview", help="show what the next run would send; sends nothing")
    pv.add_argument("--full", action="store_true", help="print whole messages, not the first lines")
    sk = sub.add_parser("skip", help="mark a message key as never to be sent")
    sk.add_argument("--key", required=True, action="append")
    for p in (pv, sk):
        p.add_argument("--db")
    args = parser.parse_args(argv)
    try:
        sys.stdout.reconfigure(encoding="utf-8")  # type: ignore[attr-defined]
    except (AttributeError, ValueError):
        pass
    from ..database import Database
    from ..settings import get_settings

    with Database(args.db or get_settings().news_db_path) as db:
        conn = db.conn
        if args.cmd == "skip":
            now = datetime.now(timezone.utc).isoformat()
            ensure_table(conn)
            for key in args.key:
                conn.execute("INSERT OR IGNORE INTO program_deliveries(key, kind, sent_at) VALUES (?, 'skipped', ?)",
                             (key, now))
                print(f"skipped: {key}")
            conn.commit()
            return 0
        enabled = _flag("PROGRAM_DELIVERY_ENABLED")
        print(f"PROGRAM_DELIVERY_ENABLED={'on' if enabled else 'off'}  kinds={','.join(sorted(delivery_kinds()))}"
              f"  channel={program_notifier_type() or os.getenv('NOTIFIER', '') or 'console'}"
              f"  paused={'yes' if sending_paused() else 'no'}")
        items = pending(conn, datetime.now(timezone.utc))
        if not items:
            print("Nothing to send.")
        for key, kind, message in items:
            print(f"\n=== {key}  ({kind}, {len(message)} chars) ===")
            lines = message.splitlines()
            print("\n".join(lines if args.full else lines[:12]))
            if not args.full and len(lines) > 12:
                print(f"…（另 {len(lines) - 12} 行）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

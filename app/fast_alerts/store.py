"""The lane's own ledger.  Shared by the fast-alert and event-report services,
so that whichever finds an event first alerts and the other stays quiet."""

from __future__ import annotations

import re
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

from ..event_reports import OTHER_TYPE, SAME_TYPE, similar
from .config import db_path

GROUP, ANALYST = "group", "analyst"

SCHEMA = """
CREATE TABLE IF NOT EXISTS sources (
    source_id TEXT PRIMARY KEY, first_ok TEXT, last_ok TEXT, last_error TEXT,
    failures INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS items (
    url TEXT PRIMARY KEY, source_id TEXT NOT NULL, source_name TEXT NOT NULL, lane TEXT NOT NULL,
    title TEXT NOT NULL, summary TEXT, published_at TEXT, first_seen TEXT NOT NULL,
    type TEXT, status TEXT NOT NULL, attempts INTEGER NOT NULL DEFAULT 0, reason TEXT
);
CREATE INDEX IF NOT EXISTS idx_items_status ON items(status, first_seen);
CREATE TABLE IF NOT EXISTS alerts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    audience TEXT NOT NULL, origin TEXT NOT NULL, type TEXT, title TEXT NOT NULL, url TEXT,
    source_name TEXT, message TEXT NOT NULL, status TEXT NOT NULL,
    published_at TEXT, detected_at TEXT, created_at TEXT NOT NULL, sent_at TEXT, corrected_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_alerts_created ON alerts(audience, created_at);
CREATE TABLE IF NOT EXISTS signals (
    key TEXT PRIMARY KEY, kind TEXT NOT NULL, area TEXT NOT NULL, detail TEXT NOT NULL,
    started_at TEXT NOT NULL, last_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS reports (
    id INTEGER PRIMARY KEY AUTOINCREMENT, message_id TEXT UNIQUE NOT NULL, sender TEXT NOT NULL,
    text TEXT NOT NULL, received_at TEXT NOT NULL, status TEXT NOT NULL, decided_by TEXT, alert_id INTEGER
);
"""

_DIGITS = str.maketrans("一二三四五六七八九", "123456789")
_NUMBERED_RE = re.compile(r"([1-9一二三四五六七八九])\s*號")


def utc(value: datetime | None) -> str | None:
    return value.astimezone(timezone.utc).isoformat() if value else None


def _numbers(title: str) -> set[str]:
    return {n.translate(_DIGITS) for n in _NUMBERED_RE.findall(title)}


def same_event(a: str, type_a: str | None, b: str, type_b: str | None) -> bool:
    """Titles about one event.  台馬二號 and 台馬三號 being cut are two events, however alike the wording."""
    na, nb = _numbers(a), _numbers(b)
    if na and nb and not na & nb:
        return False
    return similar(a, b, **(SAME_TYPE if type_a and type_a == type_b else OTHER_TYPE))


def connect(path: Path | str | None = None) -> sqlite3.Connection:
    path = Path(path or db_path())
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.executescript(SCHEMA)
    return conn


# ── sources and items ────────────────────────────────────────────────


def source_ok(conn, source_id: str, now: datetime) -> bool:
    """Record a good fetch; True when it is this source's first (its items are then the baseline)."""
    row = conn.execute("SELECT first_ok FROM sources WHERE source_id = ?", (source_id,)).fetchone()
    first = row is None or row["first_ok"] is None
    conn.execute(
        """INSERT INTO sources(source_id, first_ok, last_ok, failures) VALUES (?, ?, ?, 0)
           ON CONFLICT(source_id) DO UPDATE SET first_ok = COALESCE(first_ok, excluded.first_ok),
           last_ok = excluded.last_ok, failures = 0, last_error = NULL""", (source_id, utc(now), utc(now)))
    conn.commit()
    return first


def source_failed(conn, source_id: str, error: str) -> int:
    conn.execute(
        """INSERT INTO sources(source_id, last_error, failures) VALUES (?, ?, 1)
           ON CONFLICT(source_id) DO UPDATE SET last_error = excluded.last_error, failures = failures + 1""",
        (source_id, error[:300]))
    conn.commit()
    return conn.execute("SELECT failures FROM sources WHERE source_id = ?", (source_id,)).fetchone()[0]


def add_item(conn, article, lane: str, now: datetime, *, status: str, etype: str | None = None,
             published_at: datetime | None = None) -> bool:
    """True when the URL is new."""
    return conn.execute(
        """INSERT OR IGNORE INTO items(url, source_id, source_name, lane, title, summary, published_at, first_seen,
           type, status) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (article.url, article.source_id, article.source_name, lane, article.title, (article.summary or "")[:400],
         utc(published_at), utc(now), etype, status)).rowcount == 1


def set_item(conn, url: str, status: str, reason: str | None = None, *, attempt: bool = False) -> None:
    conn.execute("UPDATE items SET status = ?, reason = COALESCE(?, reason), attempts = attempts + ? WHERE url = ?",
                 (status, reason, int(attempt), url))
    conn.commit()


def related_items(conn, item, now: datetime, hours: float = 12) -> list[sqlite3.Row]:
    """Other recent items of the lane about the same event, oldest first."""
    rows = conn.execute("SELECT * FROM items WHERE url != ? AND first_seen >= ? AND type IS NOT NULL "
                        "ORDER BY first_seen", (item["url"], utc(now - timedelta(hours=hours)))).fetchall()
    return [r for r in rows if same_event(item["title"], item["type"], r["title"], r["type"])]


def prune(conn, now: datetime, days: int = 30) -> None:
    """Old items and signals go; alerts and member reports stay as the record."""
    old = utc(now - timedelta(days=days))
    # A page can list an item for longer than this; only drop those no longer needed for dedup.
    conn.execute("DELETE FROM items WHERE first_seen < ? AND (published_at IS NOT NULL AND published_at < ?)", (old, old))
    conn.execute("DELETE FROM signals WHERE last_at < ?", (old,))
    conn.commit()


# ── alerts ───────────────────────────────────────────────────────────


def find_alert(conn, audience: str, title: str, etype: str | None, now: datetime, hours: float,
               url: str | None = None) -> int | None:
    for r in conn.execute("SELECT id, title, type, url FROM alerts WHERE audience = ? AND created_at >= ? "
                          "AND status != 'expired' ORDER BY id DESC", (audience, utc(now - timedelta(hours=hours)))):
        if (url and r["url"] == url) or same_event(title, etype, r["title"], r["type"]):
            return r["id"]
    return None


def claim_alert(conn, *, audience: str, origin: str, title: str, message: str, now: datetime,
                etype: str | None = None, url: str | None = None, source_name: str | None = None,
                published_at: datetime | None = None, detected_at: datetime | None = None,
                hours: float = 24, dedupe: bool = True) -> int | None:
    """Queue an alert, or None when this audience already has one for the event.

    The check and the insert are one write transaction, so two services that
    see the event together cannot both alert.
    """
    conn.commit()
    conn.execute("BEGIN IMMEDIATE")
    try:
        if dedupe and find_alert(conn, audience, title, etype, now, hours, url) is not None:
            conn.rollback()
            return None
        cur = conn.execute(
            """INSERT INTO alerts(audience, origin, type, title, url, source_name, message, status, published_at,
               detected_at, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, 'pending', ?, ?, ?)""",
            (audience, origin, etype, title, url, source_name, message, utc(published_at), utc(detected_at), utc(now)))
        conn.commit()
        return cur.lastrowid
    except BaseException:
        conn.rollback()
        raise


def flush_alerts(conn, senders: dict, now: datetime, *, expire_hours: float = 3) -> dict:
    """Send every queued alert whose audience has a sender.

    ``senders[audience](message)`` returns sent, pending (certainly not
    delivered: tried again next time) or uncertain (may have arrived: left
    alone rather than sent twice).
    """
    out = {"sent": 0, "pending": 0, "uncertain": 0}
    conn.execute("UPDATE alerts SET status = 'expired' WHERE status = 'pending' AND created_at < ?",
                 (utc(now - timedelta(hours=expire_hours)),))
    conn.commit()
    for r in conn.execute("SELECT id, audience, message FROM alerts WHERE status = 'pending' ORDER BY id").fetchall():
        send = senders.get(r["audience"])
        if send is None:
            continue
        taken = conn.execute("UPDATE alerts SET status = 'sending' WHERE id = ? AND status = 'pending'", (r["id"],))
        conn.commit()
        if taken.rowcount != 1:     # the other service has it
            continue
        result = "uncertain"
        try:
            result = send(r["message"].replace("{id}", str(r["id"])))
        finally:
            sent_at = utc(datetime.now(timezone.utc)) if result == "sent" else None
            conn.execute("UPDATE alerts SET status = ?, sent_at = ? WHERE id = ?", (result, sent_at, r["id"]))
            conn.commit()
        out[result] += 1
    return out


# ── signals ──────────────────────────────────────────────────────────


def touch_signal(conn, key: str, kind: str, area: str, detail: str, now: datetime) -> bool:
    """Record a signal; True when it is new."""
    new = conn.execute("INSERT OR IGNORE INTO signals(key, kind, area, detail, started_at, last_at) "
                       "VALUES (?, ?, ?, ?, ?, ?)", (key, kind, area, detail, utc(now), utc(now))).rowcount == 1
    if not new:
        conn.execute("UPDATE signals SET last_at = ?, detail = ? WHERE key = ?", (utc(now), detail, key))
    conn.commit()
    return new


def recent_signals(conn, area: str, now: datetime, hours: float) -> list[sqlite3.Row]:
    return conn.execute("SELECT * FROM signals WHERE area = ? AND last_at >= ? ORDER BY started_at",
                        (area, utc(now - timedelta(hours=hours)))).fetchall()

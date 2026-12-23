"""The minute-by-minute lane: poll, pick out candidates, judge, alert.

``start_poll`` hands every due source to a worker; ``pump`` takes whatever has
finished, so one slow site never delays an alert from a quick one.  Workers
only fetch pages or ask the model; the database is touched by the calling
thread alone.
"""

from __future__ import annotations

import logging
import sqlite3
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .. import event_reports as er
from ..time_utils import TAIPEI
from . import judge as jd
from . import sender as sd
from . import store

logger = logging.getLogger(__name__)


def fetch(cls, source: dict) -> list:
    collector = cls(source)
    collector.MAX_RETRIES = 0       # the next poll is the retry
    collector.CONNECT_TIMEOUT, collector.READ_TIMEOUT = 5.0, 10.0
    try:
        articles = collector.collect()
        outcome = collector.last_outcome
        if outcome is not None and (outcome.error_code or not outcome.schema_valid):
            raise RuntimeError(f"{outcome.error_code or 'schema'} (http {outcome.http_status})")
        if not articles and outcome is None:
            raise RuntimeError("no items on the page")
        return articles
    finally:
        collector.close()


class Lane:
    def __init__(self, conn: sqlite3.Connection, cfg: dict, sources: list[dict], *, collectors: dict,
                 judge, live: bool, senders: dict, news_db: Path, workers: int = 16):
        self.conn, self.cfg, self.sources = conn, cfg, sources
        self.collectors, self.judge = collectors, judge
        self.live, self.senders, self.news_db = live, senders, news_db
        self.s = cfg.get("settings") or {}
        self.ecfg, self.rules, self.international = er.load_config(), er._rules(), er._international()
        self.fetchers = ThreadPoolExecutor(workers, thread_name_prefix="fetch")
        self.judges = ThreadPoolExecutor(3, thread_name_prefix="judge")
        self.fetching: dict[Future, dict] = {}
        self.judging: dict[Future, sqlite3.Row] = {}
        self.next_try: dict[str, datetime] = {}

    # ── polling ──────────────────────────────────────────────────────

    def start_poll(self, now: datetime) -> int:
        busy = {s["id"] for s in self.fetching.values()}
        n = 0
        for source in self.sources:
            if source["id"] in busy or self.next_try.get(source["id"], now) > now:
                continue
            cls = self.collectors.get(source["type"])
            if cls is None:
                raise ValueError(f"unknown collector type: {source['type']}")
            self.fetching[self.fetchers.submit(fetch, cls, source)] = source
            n += 1
        return n

    def pump(self, now: datetime, timeout: float = 1.0) -> None:
        """Handle finished fetches and judgments, then send what is queued."""
        futures = [*self.fetching, *self.judging]
        if futures:
            wait(futures, timeout=timeout, return_when=FIRST_COMPLETED)
        for f in [f for f in self.fetching if f.done()]:
            source = self.fetching.pop(f)
            try:
                self.ingest(source, f.result(), now)
            except Exception as exc:  # noqa: BLE001 - one source must not stop the others
                failures = store.source_failed(self.conn, source["id"], f"{type(exc).__name__}: {exc}")
                self.next_try[source["id"]] = now + timedelta(minutes=min(30, 2 ** min(failures - 1, 5)))
                logger.warning("Source %s failed (%d in a row): %s", source["id"], failures, exc)
        for f in [f for f in self.judging if f.done()]:
            item = self.judging.pop(f)
            try:
                verdict = f.result()
            except Exception as exc:  # noqa: BLE001
                verdict = {"error": f"{type(exc).__name__}: {exc}"}
            self.settle(item, verdict, now)
        self.submit_judgments(now)
        store.flush_alerts(self.conn, self.senders, now)

    def ingest(self, source: dict, articles: list, now: datetime) -> None:
        first = store.source_ok(self.conn, source["id"], now)
        for a in articles:
            published = er._aware(a.published_at)
            status, etype = ("baseline", None) if first else self.screen(source, a, published, now)
            store.add_item(self.conn, a, source["lane"], now, status=status, etype=etype,
                           published_at=published if a.published_at_precision == "exact" else None)
        self.conn.commit()

    def screen(self, source: dict, a, published: datetime | None, now: datetime) -> tuple[str, str | None]:
        """(status, event type) of a new item."""
        if published is not None:
            if a.published_at_precision == "date_only":
                # Released today; just after midnight, yesterday's last releases still count, and so
                # do those dated in a time zone behind Taipei (date_lag_days).
                oldest = now - timedelta(days=int(source.get("date_lag_days", 0)), hours=1)
                if published.astimezone(TAIPEI).date() < oldest.astimezone(TAIPEI).date():
                    return "old", None
            elif now - published > timedelta(minutes=int(self.s.get("max_age_minutes", 180))):
                return "old", None
        if jd.is_drill(a.title, self.cfg):
            return "drill", None
        if source.get("require") and not er._found(a.title, source["require"]):
            return "ignored", None      # a page that covers much else
        etype = jd.urgent_type(a.title, self.cfg)
        if etype is None:
            c = er.classify(a, self.ecfg, self.rules, self.international)
            etype = c.type if c else None
        if etype is None and source["lane"] == "official":
            etype = source["event_type"]
        if etype and source["lane"] == "media" and not jd.urgent_type(a.title, self.cfg):
            sudden = self.ecfg.get("suddenness") or {}
            if er._found(a.title, sudden.get("scheduled_markers")) and not er._found(a.title, sudden.get("outcome_markers")):
                return "scheduled", None    # comment, timetables: nothing the regular run cannot take its time over
        return ("candidate", etype) if etype else ("ignored", None)

    # ── judging ──────────────────────────────────────────────────────

    @property
    def audience(self) -> str:
        return store.GROUP if self.live else store.ANALYST

    def submit_judgments(self, now: datetime) -> None:
        running = list(self.judging.values())
        for item in self.conn.execute("SELECT * FROM items WHERE status = 'candidate' ORDER BY first_seen, url").fetchall():
            if any(r["url"] == item["url"] or store.same_event(item["title"], item["type"], r["title"], r["type"])
                   for r in running):
                continue        # wait for the verdict on the same event
            hours = float(self.s.get("same_event_hours", 24))
            if store.find_alert(self.conn, self.audience, item["title"], item["type"], now, hours, item["url"]):
                store.set_item(self.conn, item["url"], "duplicate")
                continue
            others = store.related_items(self.conn, item, now)
            if self.enough(item, others, self.judged_today(now) + len(running)):
                store.set_item(self.conn, item["url"], "skipped")
                continue
            body = jd.payload(item, others[-5:], self.ecfg, self.rules, self.news_db)
            self.judging[self.judges.submit(jd.ask, self.judge, body)] = item
            running.append(item)

    def enough(self, item: sqlite3.Row, others: list, judged: int) -> bool:
        """Leave the item to the event-report service, which judges every key article in its own run.

        The AI budget is shared with summaries and reports, so the day's calls
        go first to official releases and headlines with a sudden-event word.
        """
        if jd.urgent_type(item["title"], self.cfg):
            return False
        if sum(r["status"] in ("not_sudden", "not_key") for r in others) >= 2:
            return True
        first = item["lane"] == "official" or er.sudden_types(item["title"], self.ecfg)
        return judged >= int(self.s.get("judge_daily_max", 120) if first else self.s.get("judge_plain_max", 80))

    def judged_today(self, now: datetime) -> int:
        return self.conn.execute("SELECT COALESCE(SUM(attempts), 0) FROM items WHERE first_seen >= ?",
                                 (store.utc(now - timedelta(hours=24)),)).fetchone()[0]

    def settle(self, item: sqlite3.Row, verdict: dict, now: datetime) -> None:
        if verdict.get("error"):
            urgent = jd.urgent_type(item["title"], self.cfg)
            if urgent:
                store.set_item(self.conn, item["url"], "alerted", verdict["error"], attempt=True)
                self.alert(item, now, unverified="系统未能完成判定")
            else:
                done = item["attempts"] + 1 >= int(self.s.get("judge_attempts", 3))
                store.set_item(self.conn, item["url"], "failed" if done else "candidate", verdict["error"], attempt=True)
            logger.warning("Judgment failed (%s): %s", verdict["error"], item["title"])
            return
        outcome = er.outcome(verdict)
        store.set_item(self.conn, item["url"], {"write": "alerted"}.get(outcome, outcome), verdict["reason"], attempt=True)
        logger.info("Judged %s: %s (%s)", outcome, item["title"], verdict["reason"])
        if outcome == "write":
            self.alert(item, now, reason=verdict["reason"])

    # ── alerting ─────────────────────────────────────────────────────

    def alert(self, item: sqlite3.Row, now: datetime, *, reason: str = "", unverified: str = "") -> int | None:
        published = er._aware(item["published_at"])
        message = sd.event_message(title=item["title"], source_name=item["source_name"], url=item["url"], reason=reason,
                                   published_at=published, official=item["lane"] == "official", unverified=unverified)
        return raise_alert(self.conn, message, live=self.live, now=now, origin=item["lane"], title=item["title"],
                           etype=item["type"], url=item["url"], source_name=item["source_name"], published_at=published,
                           detected_at=er._aware(item["first_seen"]), hours=float(self.s.get("same_event_hours", 24)))

    def close(self) -> None:
        self.fetchers.shutdown(wait=False, cancel_futures=True)
        self.judges.shutdown(wait=False, cancel_futures=True)


def raise_alert(conn, message: str, *, live: bool, now: datetime, **fields) -> int | None:
    """Queue a group alert and the analyst's numbered copy; in the trial period the analyst's only."""
    if not live:
        return store.claim_alert(conn, audience=store.ANALYST, now=now,
                                 message=sd.for_analyst(message, "试运行，未发到群里"), **fields)
    alert_id = store.claim_alert(conn, audience=store.GROUP, now=now, message=sd.for_group(message), **fields)
    if alert_id is not None:
        store.claim_alert(conn, audience=store.ANALYST, now=now, dedupe=False,
                          message=sd.for_analyst(message, "已发到群里", alert_id), **{k: v for k, v in fields.items() if k != "dedupe"})
    return alert_id


def correct(conn, alert_id: int, text: str, now: datetime) -> int:
    """Tell whoever got the alert that it was wrong."""
    row = conn.execute("SELECT audience, title FROM alerts WHERE id = ?", (alert_id,)).fetchone()
    if row is None:
        raise LookupError(f"没有编号 {alert_id} 的提醒")
    if not text.strip():
        raise ValueError("更正内容不能为空")
    message = f"【更正】此前的提醒有误\n\n原提醒：{sd.clean(row['title'])}\n更正：{sd.clean(text, 500)}"
    if row["audience"] == store.GROUP:
        message = sd.for_group(message)
    new = store.claim_alert(conn, audience=row["audience"], origin="correction", title=f"更正 {alert_id}", message=message,
                            now=now, dedupe=False)
    conn.execute("UPDATE alerts SET corrected_at = ? WHERE id = ?", (store.utc(now), alert_id))
    conn.commit()
    return new


def utcnow() -> datetime:
    return datetime.now(timezone.utc)

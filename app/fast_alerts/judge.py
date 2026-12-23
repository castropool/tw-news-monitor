"""Is a new item a sudden, key event?  The event reports' own rules and judgment, on one fresh item."""

from __future__ import annotations

import json
import logging
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

from .. import event_reports as er

logger = logging.getLogger(__name__)

EDITORIAL_STANDARD = """
編審補充：先確認今天新發生或首次證實的具體事實，再判斷和臺灣研究課題的直接關聯。
既有案件的新刊文或評論、例行巡航或驅離、僅恢復巡航均不足以通過。
外海海事事故須有證據表明與臺灣的直接影響。地點敏感或未預告都不能代替實質後果。
同一案件以已核實的新程序、政策或安全變化為準，避開重複的舊進展。
"""
NO_DRILLS = "共軍軍演、實彈射擊、聯合戰備警巡及其相關表態一律不算重點（significant 填「否」），無論是否預告。\n"


def is_drill(title: str, cfg: dict) -> bool:
    """A PLA drill (left out by user decision 2026-12-23), unless the headline reports an accident."""
    d = cfg.get("drills") or {}
    return bool(er._found(title, d.get("markers"))) and not er._found(title, d.get("unless"))


def urgent_type(title: str, cfg: dict) -> str | None:
    """Type of a headline grave enough to go out unverified if the model cannot answer."""
    u = cfg.get("urgent") or {}
    if er._found(title, u.get("exclude")):
        return None
    for rule in u.get("rules") or []:
        if er._found(title, rule["subjects"]) and er._found(title, rule["actions"]):
            return rule["type"]
    return None


def earlier_reports(news_db: Path, terms: list[str], *, before: datetime, days: int, limit: int) -> list:
    """Headlines on the subject from before the event, read-only from news.db; [] when unavailable."""
    if not terms or not Path(news_db).exists():
        return []
    since, until = (before - timedelta(days=days)).isoformat(), (before - timedelta(hours=12)).isoformat()
    found: dict[str, SimpleNamespace] = {}
    try:
        conn = sqlite3.connect(f"{Path(news_db).resolve().as_uri()}?mode=ro", uri=True, timeout=2)
        try:
            for term in terms:
                words = term.split()
                where = " AND ".join(["title LIKE ?"] * len(words))
                for title, source, published, url in conn.execute(
                        f"SELECT title, source_name, published_at, url FROM articles WHERE {where} AND published_at "
                        "BETWEEN ? AND ? ORDER BY published_at DESC LIMIT ?",
                        (*[f"%{w}%" for w in words], since, until, limit)):
                    found[url] = SimpleNamespace(title=title, source_name=source, summary="", published_at=published,
                                                 fetched_at=None)
        finally:
            conn.close()
    except sqlite3.Error as exc:
        logger.info("Earlier reports unavailable: %s", exc)
    return sorted(found.values(), key=lambda a: a.published_at or "")[-limit:]


def _article(row) -> SimpleNamespace:
    return SimpleNamespace(title=row["title"], source_name=row["source_name"], summary=row["summary"] or "",
                           published_at=row["published_at"], fetched_at=row["first_seen"])


def payload(item, others: list, ecfg: dict, rules: dict, news_db: Path) -> str:
    sd = ecfg.get("suddenness") or {}
    members = [_article(r) for r in (*others, item)]
    etype = item["type"]
    words: dict[str, list[str]] = {"sudden": [], "outcome": [], "scheduled": []}
    for a in members:
        for key, found in er.signals(a, ecfg, [etype]).items():
            words[key] += [w for w in found if w not in words[key]]
    start = min((er._when(a) or datetime.now(timezone.utc)) for a in members)
    earlier = earlier_reports(news_db, er._terms(members, etype, ecfg, rules)[:4], before=start,
                              days=int(sd.get("prior_days", 14)), limit=int(sd.get("max_earlier", 8)))
    ev = {"type": etype, "types": [etype], "members": members, "earlier": earlier,
          "sudden_words": words["sudden"], "outcome_words": words["outcome"], "scheduled_words": words["scheduled"],
          "outlets": sorted({a.source_name for a in members})}
    return json.dumps(er.judge_payload(ev, ecfg), ensure_ascii=False)


def make_judge(timeout: int):
    """The budgeted fast model with a short leash: an alert cannot wait out the usual five-minute timeout."""
    client = er._judge_client()
    if client is not None:
        client.timeout, client.max_retries = timeout, 0
    return client


def ask(client, body: str) -> dict:
    """The parsed judgment, or {"error": …}."""
    if client is None:
        return {"error": "未配置模型"}
    result = client.analyze(er.judge_prompt() + "\n" + EDITORIAL_STANDARD + NO_DRILLS, body)
    if result.get("status") != "success":
        return {"error": str(result.get("error") or "模型呼叫失敗")}
    return er.parse_judgment(result)

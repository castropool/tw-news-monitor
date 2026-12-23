"""Event reports: a ~1200-character account of each key event the sources pick up.

User request 2026-12-03: when the system detects an event of the kinds listed
in 《重點新聞篩選標準與典型案例》 (part three, types 05–16), write a report
that explains the event from beginning to end along that document's points.
Event types, their reporting points and known date nodes are in
``config/event_reports.yaml``.

Flow, in each regular run when ``EVENT_REPORTS_ENABLED`` is set (never blocks
the news run):

1. Detect: articles fetched in the last ``window_hours`` are scored with the
   existing ``config/importance_rules.yaml`` rules (the same pure function the
   digest uses).  Those at ``min_level`` or above whose best-scoring rule is a
   configured type are candidates.
2. Group: a candidate joins an event of the last ``group_hours`` when their
   titles share enough character pairs; otherwise it opens a new event.
   Tables ``event_reports`` and ``event_report_articles`` (created here, not
   in Database.connect()) remember which article went where.
3. Judge (user decisions 2026-12-03: a report is for a sudden event, a
   stricter bar than "key news" — a scheduled delivery update such as the
   M109A7 timetable does not qualify; and neither headline words like 驚傳 nor
   the number of outlets decide it, since sudden events are often reported
   plainly and Taiwan's many outlets also cover small matters).  As soon as
   the first report is in (``settle_minutes`` is 0: the analyst wants reports
   out fast, 2026-12-03), the fast-tier model reads the event's reports, reports on the same subject in the ``prior_days`` before
   (did they announce it?), the type's focus and known dates, and the word
   hints, and answers: sudden (是/否/待定) and key for its type (是/否), with a
   kind and a one-line reason.  否 is final (``not_sudden`` / ``not_key``);
   待定 is asked again when more reports join, until the event expires.
4. Write: a qualifying event is written in the same pass; at most ``daily_max`` a day
   (Taipei), most important first.  Events left unwritten for
   ``expire_hours`` are dropped.  The strong-tier model writes from the
   event's reports (with stored or fetched text), earlier related reports
   found by full-text search, earlier event reports, and the type's points.
5. Check, as for the weekly report: the two factual parts cite sources, every
   citation exists, every number appears in the cited material, the type's
   guidance or nodes (years may be background), no internal labels.  Failures
   carry a ⚠ line, which blocks approval.
6. Approve: reports are local drafts under ``data/event_reports/`` until the
   analyst approves them; only approved reports can be sent (delivery kind
   ``event``).

CLI::

    python -m app.event_reports scan [--hours N]  # candidate articles and word hints (no model, writes nothing)
    python -m app.event_reports review --hours N  # replay: which events would get a report, and why
    python -m app.event_reports run               # one detection + writing pass
    python -m app.event_reports judge --url URL   # judge one article's event, no writing
    python -m app.event_reports generate --url URL [--force]   # --force writes even if not judged sudden
    python -m app.event_reports list
    python -m app.event_reports approve --id evr_… --reviewer NAME
    python -m app.event_reports reject --id evr_… --reviewer NAME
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
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path

import yaml

from .election2026.hanzi_utils import to_traditional
from .programs import report as rpt
from .time_utils import TAIPEI

logger = logging.getLogger(__name__)

ROOT = Path(__file__).resolve().parents[1]
CONFIG_PATH = ROOT / "config" / "event_reports.yaml"
PROMPT_PATH = ROOT / "prompts" / "event_report.md"
JUDGE_PROMPT_PATH = ROOT / "prompts" / "event_suddenness.md"
RULES_PATH = ROOT / "config" / "importance_rules.yaml"
LEVELS = {"normal": 0, "important": 1, "critical": 2}
PARTS = (
    ("overview", "事件基本情况"),
    ("mainland_impact", "事件影响与危害"),
    ("lai_gov_assessment", "赖清德政府内部评估"),
)
MUST_CITE = ()
TIMELINE_KINDS = ("发生", "发布", "生效", "预定", "待公告", "發生", "發佈", "預定")
CHECK = "⚠ 自动检查"
_LEGACY_CHECK = "⚠ 自動檢查"
_ANY_CITE_RE = re.compile(r"〔\??\d+〕")
_DISCLAIMER_LINE_RE = re.compile(r"^以下为基于公开事实的研判推演[。：:]?$")


def _tidy_sc(text) -> str:
    """Normalize to mainland quotes, strip stray inline citations and meta disclaimers."""
    s = str(text or "").strip()
    s = _ANY_CITE_RE.sub("", s)
    s = s.replace("「", "“").replace("」", "”").replace("『", "‘").replace("』", "’")
    lines = [ln for ln in s.splitlines() if not _DISCLAIMER_LINE_RE.match(ln.strip())]
    return re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()


def _flag(name: str, default: bool = False) -> bool:
    value = os.getenv(name)
    if value is None or not value.strip():
        return default
    return value.strip().lower() in ("1", "true", "yes", "on")


def load_config(path: Path | None = None) -> dict:
    cfg = yaml.safe_load((path or CONFIG_PATH).read_text(encoding="utf-8")) or {}
    settings = cfg.setdefault("settings", {})
    for key, env in (("daily_max", "EVENT_REPORTS_DAILY_MAX"), ("settle_minutes", "EVENT_REPORTS_SETTLE_MINUTES")):
        raw = os.getenv(env, "").strip()
        if raw:
            try:
                settings[key] = int(raw)
            except ValueError:
                logger.warning("Ignoring %s=%r (not a number)", env, raw)
    level = os.getenv("EVENT_REPORTS_MIN_LEVEL", "").strip().lower()
    if level in LEVELS:
        settings["min_level"] = level
    for t in (cfg.get("types") or {}).values():
        t.setdefault("points", [])
        t.setdefault("nodes", [])
    return cfg


def reports_root() -> Path:
    value = os.getenv("EVENT_REPORTS_DIR", "").strip()
    return Path(value) if value else ROOT / "data" / "event_reports"


# ── storage ───────────────────────────────────────────────────────────


def ensure_tables(conn: sqlite3.Connection) -> None:
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS event_reports (
            event_id TEXT PRIMARY KEY,
            type TEXT NOT NULL,
            title TEXT NOT NULL,
            level TEXT NOT NULL,
            score INTEGER NOT NULL,
            status TEXT NOT NULL,
            first_seen TEXT NOT NULL,
            last_seen TEXT NOT NULL,
            created_at TEXT NOT NULL,
            generated_at TEXT,
            folder TEXT,
            attempts INTEGER NOT NULL DEFAULT 0,
            error TEXT,
            sudden TEXT,
            judgment TEXT
        )
        """
    )
    have = {r[1] for r in conn.execute("PRAGMA table_info(event_reports)")}
    for column in ("sudden", "judgment"):      # added after the first release
        if column not in have:
            conn.execute(f"ALTER TABLE event_reports ADD COLUMN {column} TEXT")
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS event_report_articles (
            url TEXT PRIMARY KEY,
            event_id TEXT NOT NULL,
            title TEXT NOT NULL,
            type TEXT NOT NULL,
            score INTEGER NOT NULL,
            added_at TEXT NOT NULL
        )
        """
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_event_report_articles_event ON event_report_articles(event_id)")
    conn.commit()


# ── detection ─────────────────────────────────────────────────────────


@dataclass(slots=True)
class Candidate:
    url: str
    title: str
    source_name: str
    category: str
    summary: str
    when: datetime
    type: str
    types: list[str]
    score: int
    level: str
    terms: list[str] = field(default_factory=list)


def _aware(value) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value)
        except ValueError:
            return None
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


def _rules() -> dict:
    from .importance import load_rules

    return load_rules(RULES_PATH)


def _international() -> dict | None:
    try:
        from .international import load_international_config

        return load_international_config(ROOT / "config" / "international_media.yaml")
    except Exception:  # noqa: BLE001 - optional refinement only
        return None


def _match_terms(rule: dict, text: str) -> list[str]:
    """Search terms for background: the rule's subject + action pairs and scenes found in the text."""
    from .importance import _rule_match

    m = _rule_match(rule, text.lower()) or {}
    subjects, actions = m.get("matched_subjects") or [], m.get("matched_actions") or []
    terms = [f"{s} {a}" for s in subjects[:2] for a in actions[:2]]
    terms += [str(s) for s in (m.get("matched_scenes") or [])[:2]]
    return terms


SUDDEN_RULE_SCORE = 70


def sudden_types(title: str, cfg: dict) -> list[str]:
    """Types whose topic word and sudden marker both appear in the title (and no scheduled wording).

    The event reports' own detection path, alongside the importance rules: the
    real February 2025 cable cut ("中資貨輪疑拖斷台澎3號海纜") scored 0 there
    because the rule says 海底光纜/割斷 where reporters wrote 海纜/拖斷.
    Scheduled wording does not rule a title out when it also reports an
    unexpected outcome ("二審宣判 改判無罪"): user decision 2026-12-03.
    """
    sd = cfg.get("suddenness") or {}
    outcome = list(sd.get("outcome_markers") or [])
    if _found(title, sd.get("scheduled_markers")) and not _found(title, outcome):
        return []
    general = list(sd.get("breaking_markers") or []) + outcome
    out = []
    for tid, t in (cfg.get("types") or {}).items():
        if t.get("topics") and _found(title, t["topics"]) and _found(title, list(t.get("sudden_markers") or []) + general):
            out.append(tid)
    return out


def classify(article, cfg: dict, rules: dict, international: dict | None = None) -> Candidate | None:
    """A Candidate when the article is a configured event type, found by the importance rules at the
    minimum level or by the sudden-event rule (topic word + sudden marker in the title)."""
    from .importance import score_article

    if not getattr(article, "title", None) or not getattr(article, "url", None):
        return None
    result = score_article(article.title, article.source_name or "", article.category or "",
                           article.summary or "", rules, international_config=international)
    types = cfg.get("types") or {}
    wanted = LEVELS.get(cfg["settings"].get("min_level", "important"), 1)
    by_rules = [r for r in result.matched_rules if r in types] if LEVELS.get(result.level, 0) >= wanted else []
    by_sudden = sudden_types(article.title, cfg)
    matched = list(dict.fromkeys(by_sudden + by_rules))
    if not matched:
        return None
    level, score = (result.level, int(result.score)) if by_rules else ("important", SUDDEN_RULE_SCORE)
    by_id = {r.get("id"): r for r in rules.get("rules") or []}
    main = matched[0]
    when = _aware(article.published_at) or _aware(article.fetched_at) or datetime.now(timezone.utc)
    text = f"{article.title} {article.summary or ''}"
    terms = _match_terms(by_id.get(main, {}), text) if main in by_rules else []
    if not terms:   # found by the sudden rule: search the background by its topic words
        terms = _found(article.title, types[main].get("topics"))[:2]
    return Candidate(url=article.url, title=article.title, source_name=article.source_name or "",
                     category=article.category or "", summary=article.summary or "", when=when,
                     type=main, types=matched, score=score, level=level, terms=terms)


_PUNCT_RE = re.compile(r"[\s\W_]+", re.UNICODE)


def _pairs(title: str) -> set[str]:
    text = _PUNCT_RE.sub("", to_traditional(title or "").lower())
    return {text[i:i + 2] for i in range(len(text) - 1)}


SAME_TYPE = {"threshold": 0.25, "min_shared": 4}
OTHER_TYPE = {"threshold": 0.45, "min_shared": 4}
# Against everything an event's headlines have said so far: follow-ups name the
# event in new words ("中國船長涉毀海纜遭聲押 卓榮泰：…" after "涉扯斷台澎3號海底電纜
# …宏泰號船長遭聲押"), so a share of the new title's pairs is enough.
EVENT_VOCAB = {"threshold": 0.2, "min_shared": 4}


def similar(a: str, b: str, *, threshold: float = 0.45, min_shared: int = 4) -> bool:
    """Titles about the same event share a good part of their character pairs.

    Different outlets word the same event differently ("美國國務院宣布對台軍售"
    / "美方宣布新一輪對台軍售"), so within one event type a looser bar applies
    (SAME_TYPE); across types the stricter one (OTHER_TYPE).
    """
    pa, pb = _pairs(a), _pairs(b)
    if not pa or not pb:
        return False
    shared = len(pa & pb)
    return shared >= min_shared and shared / min(len(pa), len(pb)) >= threshold


def _event_id(c: Candidate) -> str:
    return f"evr_{c.when.astimezone(TAIPEI):%Y%m%d}_" + hashlib.sha256(c.url.encode()).hexdigest()[:8]


def assign(conn: sqlite3.Connection, candidates: list[Candidate], cfg: dict, now: datetime) -> dict:
    """Attach each new candidate to a recent event or open a new pending one."""
    ensure_tables(conn)
    group_since = (now - timedelta(hours=int(cfg["settings"].get("group_hours", 72)))).isoformat()
    seen = {r[0] for r in conn.execute("SELECT url FROM event_report_articles")}
    vocab: dict[str, tuple[str, set[str]]] = {}     # event -> (type, character pairs of all its titles)
    recent: list[tuple[str, str, str]] = []
    for eid, title, etype in conn.execute(
            """SELECT a.event_id, a.title, e.type FROM event_report_articles a JOIN event_reports e USING (event_id)
               WHERE e.last_seen >= ?""", (group_since,)):
        recent.append((eid, title, etype))
        vocab.setdefault(eid, (etype, set()))[1].update(_pairs(title))

    def same_event(c: Candidate) -> str | None:
        for eid, title, etype in recent:
            if similar(c.title, title, **(SAME_TYPE if etype in c.types else OTHER_TYPE)):
                return eid
        pairs = _pairs(c.title)
        for eid, (etype, words) in vocab.items():
            shared = len(pairs & words)
            if etype in c.types and pairs and shared >= EVENT_VOCAB["min_shared"] \
                    and shared / len(pairs) >= EVENT_VOCAB["threshold"]:
                return eid
        return None

    joined = opened = 0
    for c in sorted(candidates, key=lambda c: (c.when, c.url)):
        if c.url in seen:
            continue
        event = same_event(c)
        stamp = now.isoformat()
        if event is None:
            event = _event_id(c)
            conn.execute(
                """INSERT OR IGNORE INTO event_reports(event_id, type, title, level, score, status, first_seen,
                   last_seen, created_at) VALUES (?, ?, ?, ?, ?, 'pending', ?, ?, ?)""",
                (event, c.type, c.title, c.level, c.score, c.when.isoformat(), c.when.isoformat(), stamp))
            opened += 1
        else:
            row = conn.execute("SELECT level, score, last_seen FROM event_reports WHERE event_id = ?",
                               (event,)).fetchone()
            level = c.level if LEVELS[c.level] > LEVELS.get(row[0], 0) else row[0]
            conn.execute("UPDATE event_reports SET level = ?, score = MAX(score, ?), last_seen = MAX(last_seen, ?) "
                         "WHERE event_id = ?", (level, c.score, c.when.isoformat(), event))
            joined += 1
        conn.execute("INSERT OR IGNORE INTO event_report_articles(url, event_id, title, type, score, added_at) "
                     "VALUES (?, ?, ?, ?, ?, ?)", (c.url, event, c.title, c.type, c.score, stamp))
        etype = conn.execute("SELECT type FROM event_reports WHERE event_id = ?", (event,)).fetchone()[0]
        recent.append((event, c.title, etype))
        vocab.setdefault(event, (etype, set()))[1].update(_pairs(c.title))
        seen.add(c.url)
    conn.commit()
    return {"opened": opened, "joined": joined}


def recent_candidates(db, cfg: dict, now: datetime, *, rules: dict | None = None) -> list[Candidate]:
    since = now - timedelta(hours=int(cfg["settings"].get("window_hours", 48)))
    rules = rules or _rules()
    international = _international()
    out = []
    for article in db.get_articles_since(since, eligible_only=True):
        c = classify(article, cfg, rules, international)
        if c is not None:
            out.append(c)
    return out


# ── suddenness ────────────────────────────────────────────────────────


def _fold(text: str | None) -> str:
    return to_traditional(text or "").lower()


def _found(text: str | None, markers) -> list[str]:
    folded = _fold(text)
    return [str(m) for m in markers or () if _fold(str(m)) in folded]


def signals(article, cfg: dict, types) -> dict:
    """Hints for the judgment: sudden-event and unexpected-outcome words in the title and summary,
    scheduled/analysis words in the title."""
    sd = cfg.get("suddenness") or {}
    markers = list(sd.get("breaking_markers") or [])
    for tid in types:
        markers += (cfg.get("types") or {}).get(tid, {}).get("sudden_markers") or []
    text = f"{article.title} {article.summary or ''}"
    return {"sudden": list(dict.fromkeys(_found(text, markers))),
            "outcome": _found(text, sd.get("outcome_markers")),
            "scheduled": _found(article.title, sd.get("scheduled_markers"))}


def _when(a) -> datetime | None:
    return _aware(a.published_at) or _aware(a.fetched_at)


def _terms(members: list, etype: str, cfg: dict, rules: dict) -> list[str]:
    """Search terms for earlier reports: the rule's subject + action pairs, else the type's topic words."""
    by_id = {r.get("id"): r for r in rules.get("rules") or []}
    topics = ((cfg.get("types") or {}).get(etype) or {}).get("topics")
    terms: list[str] = []
    for a in members:
        for t in _match_terms(by_id.get(etype, {}), f"{a.title} {a.summary or ''}") or _found(a.title, topics)[:2]:
            if t not in terms:
                terms.append(t)
    return terms


def _members(db, conn: sqlite3.Connection, event_id: str, until: datetime | None = None) -> list:
    """The event's reports in time order; only those out by ``until`` when given."""
    urls = [r[0] for r in conn.execute("SELECT url FROM event_report_articles WHERE event_id = ?", (event_id,))]
    far = datetime.max.replace(tzinfo=timezone.utc)
    found = [a for a in _articles(db, urls) if until is None or (_when(a) or far) <= until]
    return sorted(found, key=lambda a: (_when(a) or far, a.url))


def evidence(db, event_id: str, cfg: dict, *, conn: sqlite3.Connection | None = None,
             members: list | None = None, until: datetime | None = None, rules: dict | None = None) -> dict:
    """What the suddenness judgment reads: the reports so far, earlier reports on the subject, word hints.

    Words and outlet counts are hints only (user, 2026-12-03): a sudden event's
    headline need not say 驚傳, and in Taiwan's crowded media small matters are
    widely reported too.
    """
    conn = conn or db.conn
    sd = cfg.get("suddenness") or {}
    etype, first_seen = conn.execute("SELECT type, first_seen FROM event_reports WHERE event_id = ?",
                                     (event_id,)).fetchone()
    rows = conn.execute("SELECT url, type FROM event_report_articles WHERE event_id = ?", (event_id,)).fetchall()
    members = members if members is not None else _members(db, conn, event_id, until)
    start = _aware(first_seen) or datetime.now(timezone.utc)
    types = [etype] + sorted({r[1] for r in rows} - {etype})
    words: dict[str, list[str]] = {"sudden": [], "outcome": [], "scheduled": []}
    for a in members:
        for key, found in signals(a, cfg, types).items():
            words[key] += [w for w in found if w not in words[key]]
    hours = float(sd.get("burst_hours", 6))
    outlets = sorted({a.source_name for a in members
                      if a.source_name and (_when(a) or start) <= start + timedelta(hours=hours)})
    earlier = related(db, _terms(members, etype, cfg, rules or _rules())[:4], before=start,
                      days=int(sd.get("prior_days", 14)), exclude={r[0] for r in rows},
                      limit=int(sd.get("max_earlier", 8)))
    return {"event_id": event_id, "type": etype, "types": types, "first_seen": start, "members": members,
            "sudden_words": words["sudden"], "outcome_words": words["outcome"],
            "scheduled_words": words["scheduled"], "outlets": outlets, "earlier": earlier}


def _stamp(a) -> str:
    w = _when(a)
    return w.astimezone(TAIPEI).strftime("%Y-%m-%d %H:%M") if w else ""


def judge_payload(ev: dict, cfg: dict) -> dict:
    types = cfg.get("types") or {}
    t = types.get(ev["type"]) or {}
    hours = (cfg.get("suddenness") or {}).get("burst_hours", 6)
    return {
        "event_type": {"name": t.get("name"), "focus": t.get("focus"), "nodes": t.get("nodes") or []},
        "other_types": [types[x].get("name") for x in ev["types"][1:] if x in types],
        "reports": [{"n": i + 1, "source_name": a.source_name, "time": _stamp(a), "title": a.title,
                     "summary": (a.summary or "")[:200]} for i, a in enumerate(ev["members"][:10])],
        "earlier_reports": [{"date": _stamp(a)[:10], "source_name": a.source_name, "title": a.title}
                            for a in ev["earlier"]],
        "signals": {"sudden_words": ev["sudden_words"], "unexpected_outcome_words": ev["outcome_words"],
                    "scheduled_words": ev["scheduled_words"],
                    "outlets_in_first_hours": {"hours": hours, "count": len(ev["outlets"])}},
    }


def _yes_no(value, *, unsure: str) -> str:
    v = str(value or "").strip().lower()
    if v in ("是", "yes", "true", "y", "1"):
        return "是"
    if v in ("否", "no", "false", "n", "0"):
        return "否"
    return unsure


def parse_judgment(result: dict) -> dict:
    return {"sudden": _yes_no(result.get("sudden"), unsure="待定"),
            "significant": _yes_no(result.get("significant"), unsure="待定"),
            "kind": rpt._tidy(result.get("kind")) or "未分類",
            "reason": rpt._tidy(result.get("reason"))[:120]}


def outcome(j: dict) -> str:
    """write | not_sudden | not_key | wait"""
    if j.get("sudden") == "否":
        return "not_sudden"
    if j.get("sudden") == "是" and j.get("significant") == "否":
        return "not_key"
    if j.get("sudden") == "是" and j.get("significant") == "是":
        return "write"
    return "wait"


def _reasons(j: dict, ev: dict, cfg: dict) -> list[str]:
    days = int((cfg.get("suddenness") or {}).get("prior_days", 14))
    head = f"{j['kind']}：{j['reason']}" if j["reason"] else j["kind"]
    lines = [{"write": "", "not_sudden": "非突發｜", "not_key": "不屬重點｜", "wait": "待定｜"}[outcome(j)] + head]
    if ev["earlier"]:
        last = ev["earlier"][-1]
        lines.append(f"首報前{days}天內同主題報導 {len(ev['earlier'])} 篇（最近：{last.source_name}《{last.title}》）")
    else:
        lines.append(f"首報前{days}天內沒有同主題報導")
    return lines


def judge_prompt() -> str:
    return JUDGE_PROMPT_PATH.read_text(encoding="utf-8")


def _judge_client():
    from .ai_client import make_client

    return make_client("event_suddenness", "fast")


def _loads(raw) -> dict | None:
    try:
        value = json.loads(raw) if raw else None
    except ValueError:
        return None
    return value if isinstance(value, dict) else None


def judge_event(db, event_id: str, cfg: dict, now: datetime, *, client=None, conn: sqlite3.Connection | None = None,
                until: datetime | None = None, rules: dict | None = None) -> dict:
    """Is the event sudden, and a key one?  Asked again only when new reports have joined it.

    Returns the judgment (``sudden`` / ``significant``: 是, 否 or 待定; ``kind``;
    ``reason``; ``reasons`` for display), or ``{"error": …}`` when no model answered.
    """
    conn = conn or db.conn
    members = _members(db, conn, event_id, until)
    row = conn.execute("SELECT judgment FROM event_reports WHERE event_id = ?", (event_id,)).fetchone()
    stored = _loads(row[0] if row else None)
    if stored and stored.get("n") == len(members):
        return stored
    ev = evidence(db, event_id, cfg, conn=conn, members=members, rules=rules)
    client = client if client is not None else _judge_client()
    if client is None:
        return {"error": "未配置模型"}
    result = client.analyze(judge_prompt(), json.dumps(judge_payload(ev, cfg), ensure_ascii=False))
    if result.get("status") != "success":
        return {"error": str(result.get("error") or "模型呼叫失敗")}
    j = parse_judgment(result)
    j.update(n=len(members), judged_at=now.isoformat(), model=getattr(client, "model", None))
    j["reasons"] = _reasons(j, ev, cfg)
    conn.execute("UPDATE event_reports SET judgment = ?, sudden = ? WHERE event_id = ?",
                 (json.dumps(j, ensure_ascii=False), json.dumps(j["reasons"], ensure_ascii=False), event_id))
    conn.commit()
    return j


# ── material for one report ──────────────────────────────────────────


def _articles(db, urls: list[str]) -> list:
    found = db.get_articles_by_urls(urls)
    return [found[u] for u in urls if u in found]


def _text(db, url: str, limit: int) -> str:
    row = db.get_article_text(url)
    text = (row or {}).get("text") or ""
    return text[:limit] + ("…" if len(text) > limit else "")


def _source(n: int, role: str, a, text: str) -> dict:
    when = _aware(a.published_at) or _aware(a.fetched_at)
    return {"n": n, "role": role, "source_name": a.source_name, "title": a.title, "url": a.url,
            "date": when.astimezone(TAIPEI).strftime("%Y-%m-%d") if when else "",
            "summary": (a.summary or "")[:400], "text": text}


def related(db, terms: list[str], *, before: datetime, days: int, exclude: set[str], limit: int) -> list:
    """Earlier reports on the same subject, oldest first (empty when search is unavailable)."""
    from . import search

    hits: dict[str, object] = {}
    since = (before - timedelta(days=days)).date()
    until = (before - timedelta(days=1)).astimezone(TAIPEI).date()
    for term in terms:
        try:
            for h in search.search(db.conn, term, since=since, until=until, limit=limit):
                if h.url not in exclude and h.url not in hits:
                    hits[h.url] = h
        except Exception as exc:  # noqa: BLE001 - background is optional
            logger.info("Event report background search skipped: %s", exc)
            break
    chosen = sorted(hits.values(), key=lambda h: h.published_at or "", reverse=True)[:limit]
    return _articles(db, [h.url for h in sorted(chosen, key=lambda h: h.published_at or "")])


def previous_reports(conn: sqlite3.Connection, event_id: str, title: str, *, days: int, now: datetime) -> list[dict]:
    since = (now - timedelta(days=days)).isoformat()
    rows = conn.execute(
        "SELECT event_id, title, generated_at, folder FROM event_reports "
        "WHERE event_id != ? AND status IN ('draft', 'approved') AND generated_at >= ? ORDER BY generated_at",
        (event_id, since)).fetchall()
    out = []
    for eid, ptitle, generated, folder in rows:
        if not similar(title, ptitle, threshold=0.3, min_shared=3):
            continue
        meta = _read_json(Path(folder) / "meta.json") if folder else {}
        out.append({"title": meta.get("report_title") or ptitle, "date": (generated or "")[:10],
                    "summary": meta.get("summary") or "", "change": meta.get("change") or ""})
    return out[-3:]


def _read_json(path: Path) -> dict:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def gather(db, event_id: str, cfg: dict, now: datetime, *, fetch: bool | None = None) -> dict:
    """Everything the writer needs: the event's reports, background reports, earlier event reports."""
    conn = db.conn
    s = cfg["settings"]
    row = conn.execute("SELECT type, title, first_seen FROM event_reports WHERE event_id = ?", (event_id,)).fetchone()
    etype, title, first_seen = row
    rows = conn.execute(
        "SELECT e.url, e.type FROM event_report_articles e "
        "LEFT JOIN article_texts t ON t.url = e.url "
        "LEFT JOIN articles a ON a.url = e.url "
        "WHERE e.event_id = ? "
        "ORDER BY CASE WHEN length(coalesce(t.text, '')) >= 100 THEN 1 ELSE 0 END DESC, "
        "e.score DESC, length(coalesce(a.summary, '')) DESC, e.added_at",
        (event_id,),
    ).fetchall()
    urls = [r[0] for r in rows][: int(s.get("max_members", 6))]
    # The most relevant reports, then in time order (first report first) for the narrative.
    members = sorted(_articles(db, urls), key=lambda a: (_aware(a.published_at) or _aware(a.fetched_at), a.url))
    fetch = s.get("fetch_text", True) and _flag("EVENT_REPORTS_FETCH_TEXT", True) if fetch is None else fetch
    if fetch and members:
        from . import article_text

        n = len(members)
        article_text.fetch_missing(db, members, max_fetch=n, inscope_max=n)
    background = related(db, _terms(members, etype, cfg, _rules())[:4], before=_aware(first_seen) or now, days=int(s.get("related_days", 180)),
                         exclude=set(urls), limit=int(s.get("max_related", 10)))
    limit = int(s.get("text_chars", 2500))
    sources = [_source(i + 1, "本次報導", a, _text(db, a.url, limit)) for i, a in enumerate(members)]
    sources += [_source(len(sources) + i + 1, "背景報導", a, _text(db, a.url, 600)) for i, a in enumerate(background)]
    types = cfg.get("types") or {}
    candidate_types = sorted({r[1] for r in rows if r[1] in types and r[1] != etype})
    return {"event_id": event_id, "type": etype, "title": title, "sources": sources,
            "candidate_types": candidate_types,
            "previous": previous_reports(conn, event_id, title, days=int(s.get("related_days", 180)), now=now)}


def _type_view(cfg: dict, tid: str) -> dict:
    t = (cfg.get("types") or {}).get(tid) or {}
    return {
        "id": tid,
        "code": t.get("code"),
        "name": t.get("name"),
        "focus": t.get("focus"),
        "points": t.get("points") or [],
        "timing": t.get("timing"),
        "nodes": t.get("nodes") or [],
        "tw_agency": t.get("tw_agency") or {},
    }


def payload(material: dict, cfg: dict) -> dict:
    keep = ("n", "role", "source_name", "date", "title", "summary", "text")
    return {
        "event_type": _type_view(cfg, material["type"]),
        "candidate_types": [_type_view(cfg, t) for t in material["candidate_types"]],
        "common_guidance": cfg.get("common_guidance"),
        "multi_type_rule": cfg.get("multi_type_rule"),
        "sources": [{k: s[k] for k in keep} for s in material["sources"]],
        "previous_reports": material["previous"],
        "sudden": material.get("sudden") or [],
    }


# ── writing and checks ───────────────────────────────────────────────


@dataclass(slots=True)
class Report:
    event_id: str
    type: str
    title: str = ""
    summary: str = ""
    parts: dict = field(default_factory=dict)
    timeline: list = field(default_factory=list)
    notes: dict = field(default_factory=dict)       # part -> check notes
    error: str | None = None
    model: str | None = None
    tw_agency: str = ""
    headings: dict = field(default_factory=dict)

    @property
    def n_flagged(self) -> int:
        return sum(1 for v in self.notes.values() if v)


def system_prompt(cfg: dict) -> str:
    target = cfg["settings"].get("target_chars", 1200)
    return PROMPT_PATH.read_text(encoding="utf-8").format(target_chars=target)


def _type_numbers(cfg: dict, tid: str) -> set[str]:
    t = (cfg.get("types") or {}).get(tid) or {}
    text = " ".join([t.get("focus") or "", t.get("timing") or ""] + [p.get("text", "") for p in t.get("points") or []]
                    + list(t.get("nodes") or []))
    return rpt._numbers(text)


def _source_numbers(src: dict) -> set[str]:
    found = rpt._numbers(" ".join(str(src.get(k) or "") for k in ("title", "summary", "text")))
    if src.get("date"):
        y, m, d = src["date"].split("-")
        found |= {y, m, d, str(int(m)), str(int(d))}
    return found


def check(rep: Report, sources: list[dict], cfg: dict) -> None:
    """⚠ notes per part: missing or unknown citations, unverified numbers, internal labels."""
    by_n = {s["n"]: s for s in sources}
    base = _type_numbers(cfg, rep.type)
    all_src_nums = base.union(*(_source_numbers(s) for s in sources)) if sources else set(base)
    for key, _label in (("title", "标题"), ("summary", "摘要")):
        text = getattr(rep, key)
        issues = []
        if rpt._jargon(text):
            issues.append("内部术语：" + "、".join(rpt._jargon(text)))
        bad = rpt._unverified(text, all_src_nums)
        if bad:
            issues.append("数字未见于材料：" + "、".join(bad))
        rep.notes[key] = issues
    for key, _label in PARTS:
        text = rep.parts.get(key, "")
        cited = [int(x) for x in rpt.CITE_RE.findall(text)]
        issues = []
        if not text.strip():
            issues.append("缺少本部分")
        elif key in MUST_CITE and not cited:
            issues.append("没有引用材料")
        missing = sorted({n for n in cited if n not in by_n})
        if missing:
            issues.append("引用了不存在的材料：" + "、".join(f"〔{n}〕" for n in missing))
        if cited:
            allowed = base.union(*(_source_numbers(by_n[n]) for n in cited if n in by_n))
        else:
            allowed = set(all_src_nums)
        heading_text = (rep.headings or {}).get(key, "")
        bad = rpt._unverified(f"{heading_text} {text}", allowed)
        if bad:
            issues.append("数字未见于材料：" + "、".join(bad))
        jargon = rpt._jargon(f"{heading_text} {text}")
        if jargon:
            issues.append("内部术语：" + "、".join(jargon))
        rep.notes[key] = issues
    issues = []
    for item in rep.timeline:
        refs = [r for r in item.get("refs") or [] if isinstance(r, int)]
        if item.get("kind") not in TIMELINE_KINDS:
            issues.append(f"时间记录类别不明：{item.get('kind')}")
        if any(r not in by_n for r in refs):
            issues.append(f"时间记录引用了不存在的材料：{item.get('date')}")
        allowed = base.union(*(_source_numbers(by_n[r]) for r in refs if r in by_n))
        if item.get("kind") not in ("预定", "預定", "待公告"):
            bad = rpt._unverified(f"{item.get('date', '')} {item.get('text', '')}", allowed)
            if bad:
                issues.append(f"时间记录「{item.get('date')}」的数字未见于所引材料：" + "、".join(bad))
    rep.notes["timeline"] = issues


def write(client, material: dict, cfg: dict) -> Report:
    rep = Report(event_id=material["event_id"], type=material["type"])
    if not material["sources"]:
        rep.error = "沒有可用的報導"
        return rep
    if client is None:
        rep.error = "未配置模型"
        return rep
    rep.model = getattr(client, "model", None)
    result = client.analyze(system_prompt(cfg), json.dumps(payload(material, cfg), ensure_ascii=False))
    if result.get("status") != "success":
        rep.error = str(result.get("error") or "模型呼叫失敗")
        return rep
    allowed_types = {material["type"], *material["candidate_types"]}
    chosen = str(result.get("type") or "")
    rep.type = chosen if chosen in allowed_types else material["type"]
    rep.title = _tidy_sc(result.get("title")).rstrip("。")
    rep.summary = _tidy_sc(result.get("summary"))
    default_agency = str((((cfg.get("types") or {}).get(rep.type) or {}).get("tw_agency") or {}).get("primary") or "")
    rep.tw_agency = _tidy_sc(result.get("tw_agency")) or default_agency
    assess_h = _tidy_sc(result.get("assessment_heading")).rstrip("。")
    if not assess_h:
        assess_h = f"赖清德政府（{rep.tw_agency}）评估考量" if rep.tw_agency else "赖清德政府评估考量"
    elif "赖清德政府" not in assess_h:
        prefix = f"赖清德政府（{rep.tw_agency}）评估考量：" if rep.tw_agency else "赖清德政府评估考量："
        assess_h = prefix + assess_h
    rep.headings = {
        "overview": _tidy_sc(result.get("overview_heading")).rstrip("。") or "事件基本情况",
        "mainland_impact": _tidy_sc(result.get("impact_heading")).rstrip("。") or "事件影响与危害",
        "lai_gov_assessment": assess_h,
    }
    rep.parts = {key: _tidy_sc(result.get(key)) for key, _ in PARTS}
    timeline = result.get("timeline") if isinstance(result.get("timeline"), list) else []
    rep.timeline = [{"date": _tidy_sc(t.get("date")), "kind": _tidy_sc(t.get("kind")), "text": _tidy_sc(t.get("text")),
                     "refs": [r for r in (t.get("refs") or []) if isinstance(r, int)]}
                    for t in timeline if isinstance(t, dict) and t.get("text")]
    check(rep, material["sources"], cfg)
    return rep


def body_chars(rep: Report) -> int:
    text = rpt._plain(" ".join([rep.summary or ""] + [rep.parts.get(k, "") for k, _ in PARTS]))
    return len(re.findall(r"[㐀-鿿]", text))


def render(rep: Report, material: dict, cfg: dict, now: datetime) -> str:
    by_n = {s["n"]: s for s in material["sources"]}
    order: list[int] = []

    def renumber(text: str) -> str:
        def sub(m):
            n = int(m.group(1))
            if n not in by_n:
                return f"〔?{n}〕"
            if n not in order:
                order.append(n)
            return f"〔{order.index(n) + 1}〕"
        return rpt.CITE_RE.sub(sub, text)

    t = (cfg.get("types") or {}).get(rep.type) or {}
    s = cfg["settings"]
    members = [x for x in material["sources"] if x["role"] == "本次報導"]
    first = min((x["date"] for x in members if x["date"]), default="")
    status = "草稿（未经分析员核准，不会发送）"
    L = [f"# 突发事件专报：{rep.title or material['title']}", "",
         f"> 状态：{status}｜类型：{t.get('code', '')} {t.get('name', rep.type)}｜首见：{first}｜"
         f"本次报道 {len(members)} 篇｜生成：{now.astimezone(TAIPEI):%Y-%m-%d %H:%M}"]
    if material.get("sudden"):
        L += [f"> 突发判定：{'；'.join(material['sudden'])}"]
    L.append("")
    if rep.error:
        L += [f"（未能写成：{rep.error}。触发报道：{material['title']}）", ""]
        return "\n".join(L)
    for key in ("title", "summary"):
        if rep.notes.get(key):
            L += [f"{CHECK}（{'标题' if key == 'title' else '摘要'}）：" + "；".join(rep.notes[key])]
    if rep.summary:
        L += [_tidy_sc(rep.summary), ""]
    for i, (key, default_label) in enumerate(PARTS):
        heading = (rep.headings or {}).get(key) or default_label
        L += [f"## {rpt.CHINESE_NUMERALS[i]}、{heading}", "", _tidy_sc(rep.parts.get(key, ""))]
        if rep.notes.get(key):
            L += ["", f"{CHECK}：" + "；".join(rep.notes[key])]
        L.append("")
    if rep.notes.get("timeline"):
        L += [f"{CHECK}（时间记录）：" + "；".join(rep.notes["timeline"]), ""]
    n = body_chars(rep)
    if n < int(s.get("min_chars", 1200)) or n > int(s.get("max_chars", 2600)):
        L += [f"（字数提示：正文约 {n} 字，目标 {s.get('target_chars', 1850)} 字。）", ""]
    return "\n".join(L).rstrip() + "\n"


def _safe_docx_name(title: str, now: datetime) -> str:
    cleaned = re.sub(r'[\\/:*?"<>|\r\n\t]+', "", (title or "").strip()).replace(" ", "")
    short = cleaned[:24] if cleaned else "report"
    return f"突发事件专报_{now.astimezone(TAIPEI):%Y%m%d}_{short}.docx"


def save(conn: sqlite3.Connection, rep: Report, material: dict, markdown: str, now: datetime, *, cfg: dict | None = None) -> Path:
    from .event_report_docx import build_event_report_docx

    folder = reports_root() / material["event_id"][4:12] / material["event_id"]
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "generated.md").write_text(markdown, encoding="utf-8")
    (folder / "draft.md").write_text(markdown, encoding="utf-8")
    (folder / "sources.json").write_text(json.dumps(material["sources"], ensure_ascii=False, indent=2), encoding="utf-8")
    docx_name = _safe_docx_name(rep.title, now)
    build_event_report_docx(rep, material, cfg or load_config(), now, folder / docx_name, parts_spec=PARTS)
    overview_text = rep.parts.get("overview", "")
    meta = {
        "event_id": material["event_id"],
        "type": rep.type,
        "tw_agency": rep.tw_agency,
        "headings": rep.headings,
        "timeline": rep.timeline,
        "trigger_title": material["title"],
        "report_title": rep.title,
        "summary": rep.summary,
        "overview": overview_text,
        "change": overview_text,
        "docx_file": docx_name,
        "status": "draft",
        "generated_at": now.isoformat(),
        "model": rep.model,
        "flagged": rep.n_flagged,
        "chars": body_chars(rep),
        "sudden": material.get("sudden") or [],
        "urls": [s["url"] for s in material["sources"] if s["role"] in ("本次报道", "本次報導")],
    }
    (folder / "meta.json").write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
    conn.execute("UPDATE event_reports SET status = 'draft', type = ?, generated_at = ?, folder = ?, error = NULL "
                 "WHERE event_id = ?", (rep.type, now.isoformat(), str(folder), material["event_id"]))
    conn.commit()
    return folder


def generate(db, event_id: str, cfg: dict, now: datetime, *, client=None, fetch: bool | None = None,
             sudden: list[str] | None = None) -> dict:
    from .ai_client import make_client

    conn = db.conn
    material = gather(db, event_id, cfg, now, fetch=fetch)
    material["sudden"] = sudden or []
    client = client if client is not None else make_client("event_report", "strong")
    rep = write(client, material, cfg)
    if rep.error:
        conn.execute("UPDATE event_reports SET attempts = attempts + 1, error = ? WHERE event_id = ?",
                     (rep.error, event_id))
        conn.commit()
        return {"event_id": event_id, "status": "error", "error": rep.error}
    folder = save(conn, rep, material, render(rep, material, cfg, now), now, cfg=cfg)
    return {"event_id": event_id, "status": "draft", "folder": str(folder), "flagged": rep.n_flagged}


# ── the regular-run pass ─────────────────────────────────────────────


def written_today(conn: sqlite3.Connection, now: datetime) -> int:
    day = now.astimezone(TAIPEI).date()
    start = datetime(day.year, day.month, day.day, tzinfo=TAIPEI).astimezone(timezone.utc).isoformat()
    return conn.execute("SELECT COUNT(*) FROM event_reports WHERE generated_at >= ?", (start,)).fetchone()[0]


def run(db, *, now: datetime | None = None, client=None, judge=None, cfg: dict | None = None,
        fetch: bool | None = None) -> dict:
    now = now or datetime.now(timezone.utc)
    cfg = cfg or load_config()
    s = cfg["settings"]
    conn = db.conn
    ensure_tables(conn)
    out = assign(conn, recent_candidates(db, cfg, now), cfg, now)
    expire = (now - timedelta(hours=int(s.get("expire_hours", 24)))).isoformat()
    expired = conn.execute("UPDATE event_reports SET status = 'expired' WHERE status = 'pending' AND first_seen < ?",
                           (expire,)).rowcount
    conn.commit()
    settle = (now - timedelta(minutes=int(s.get("settle_minutes", 0)))).isoformat()
    due = conn.execute(
        "SELECT event_id FROM event_reports WHERE status = 'pending' AND first_seen <= ? AND attempts < 3 "
        "ORDER BY CASE level WHEN 'critical' THEN 0 ELSE 1 END, score DESC, first_seen", (settle,)).fetchall()
    room = max(0, int(s.get("daily_max", 5)) - written_today(conn, now))
    written, waiting, decided = [], 0, {"not_sudden": 0, "not_key": 0}
    rules = _rules()
    for (event_id,) in due:
        if len(written) >= room:
            break
        j = judge_event(db, event_id, cfg, now, client=judge, rules=rules)
        if j.get("error"):
            conn.execute("UPDATE event_reports SET attempts = attempts + 1, error = ? WHERE event_id = ?",
                         (f"突發判定失敗：{j['error']}", event_id))
            conn.commit()
            if j["error"] == "budget_exceeded":
                break
            continue
        verdict = outcome(j)
        if verdict in decided:
            conn.execute("UPDATE event_reports SET status = ? WHERE event_id = ?", (verdict, event_id))
            conn.commit()
            decided[verdict] += 1
            continue
        if verdict == "wait":       # asked again when more reports join, until the event expires
            waiting += 1
            continue
        result = generate(db, event_id, cfg, now, client=client, fetch=fetch, sudden=j["reasons"])
        written.append(result)
        if result.get("error") == "budget_exceeded":
            break
    out.update(expired=expired, due=len(due), **decided, waiting=waiting, written=written)
    return out


def run_safe(db, **kw) -> dict:
    if db is None or not _flag("EVENT_REPORTS_ENABLED"):
        return {}
    try:
        return run(db, **kw)
    except Exception as exc:  # noqa: BLE001 - must never block news delivery
        logger.warning("Event reports failed safely: %s", exc)
        return {"status": "error", "error": str(exc)}


# ── approval and delivery ────────────────────────────────────────────


def _folder_of(conn: sqlite3.Connection, event_id: str) -> Path:
    ensure_tables(conn)
    row = conn.execute("SELECT folder FROM event_reports WHERE event_id = ?", (event_id,)).fetchone()
    if not row or not row[0]:
        raise FileNotFoundError(f"no written report for {event_id}")
    return Path(row[0])


def decide(conn: sqlite3.Connection, event_id: str, decision: str, reviewer: str, note: str = "",
           *, now: datetime | None = None) -> dict:
    if decision not in ("approved", "rejected"):
        raise ValueError("decision must be approved or rejected")
    folder = _folder_of(conn, event_id)
    meta = _read_json(folder / "meta.json")
    final = (folder / "draft.md").read_text(encoding="utf-8")
    if decision == "approved" and (CHECK in final or _LEGACY_CHECK in final):
        raise RuntimeError("draft still contains ⚠ automatic-check notes; fix or delete those passages first")
    if decision == "approved":
        final = final.replace("草稿（未经分析员核准，不会发送）", f"已核准（{reviewer}）")
        final = final.replace("草稿（未經分析員核准，不會發送）", f"已核准（{reviewer}）")
        (folder / "approved.md").write_text(final, encoding="utf-8")
    generated = (folder / "generated.md").read_text(encoding="utf-8")
    import difflib

    changed = 1 - difflib.SequenceMatcher(None, generated, final).ratio()
    meta.update(status=decision, decided_by=reviewer, note=note or None, edit_ratio=round(changed, 3),
                decided_at=(now or datetime.now(timezone.utc)).isoformat())
    (folder / "meta.json").write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
    conn.execute("UPDATE event_reports SET status = ? WHERE event_id = ?", (decision, event_id))
    conn.commit()
    return meta


def approved_reports(conn: sqlite3.Connection) -> list[tuple[str, str]]:
    """(event_id, approved text) for each approved report, oldest first."""
    ensure_tables(conn)
    out = []
    for event_id, folder in conn.execute(
            "SELECT event_id, folder FROM event_reports WHERE status = 'approved' ORDER BY generated_at"):
        path = Path(folder or "") / "approved.md"
        if path.exists():
            out.append((event_id, path.read_text(encoding="utf-8")))
    return out


# ── replay for the analyst ───────────────────────────────────────────

VERDICT_LABELS = {"write": "寫報告", "not_sudden": "非突發", "not_key": "不屬重點", "wait": "待定", "error": "判定失敗"}


def review(db, cfg: dict, now: datetime, *, hours: int, limit: int = 80, judge=None) -> list[dict]:
    """Replay the last ``hours`` as the regular run would have seen them.

    Candidates are grouped step by step in time order, and each event is judged
    with the reports out ``settle_minutes`` after its first one (again 6 hours
    and ``expire_hours`` after it while undecided, as new reports would have
    joined).  Uses a throwaway in-memory event table:
    nothing is written to the news database's event tables.  At most ``limit``
    events, the most recent ones.
    """
    s = cfg["settings"]
    found = sorted(recent_candidates(db, {**cfg, "settings": {**s, "window_hours": hours}}, now),
                   key=lambda c: (c.when, c.url))
    mem = sqlite3.connect(":memory:")
    ensure_tables(mem)
    step, i = timedelta(hours=2), 0
    t = found[0].when if found else now
    while i < len(found):
        t += step
        batch = []
        while i < len(found) and found[i].when <= t:
            batch.append(found[i])
            i += 1
        if batch:
            assign(mem, batch, cfg, t)
    rules = _rules()
    settle = timedelta(minutes=int(s.get("settle_minutes", 0)))
    late = timedelta(hours=int(s.get("expire_hours", 24)))
    out = []
    for event_id, etype, title, first_seen in mem.execute(
            "SELECT event_id, type, title, first_seen FROM event_reports ORDER BY first_seen DESC LIMIT ?",
            (limit,)).fetchall():
        start = _aware(first_seen)
        j: dict = {}
        for at in (start + settle, start + timedelta(hours=6), start + late):
            j = judge_event(db, event_id, cfg, at, client=judge, conn=mem, until=at, rules=rules)
            if j.get("error") or outcome(j) != "wait":
                break
        n = mem.execute("SELECT COUNT(*) FROM event_report_articles WHERE event_id = ?", (event_id,)).fetchone()[0]
        out.append({"event_id": event_id, "type": etype, "title": title, "first_seen": start, "articles": n,
                    "verdict": "error" if j.get("error") else outcome(j), "judgment": j})
        if j.get("error") == "budget_exceeded":
            break
    mem.close()
    return sorted(out, key=lambda r: r["first_seen"])


def verdict_text(j: dict) -> str:
    if j.get("error"):
        return f"突發判定：失敗（{j['error']}）"
    return "突發判定：" + ("通過｜" if outcome(j) == "write" else "") + "；".join(j.get("reasons") or [])


def _event_for_url(db, cfg: dict, url: str, now: datetime) -> str | None:
    """Put one article's event in the event table (any level) and return its id."""
    article = db.get_articles_by_urls([url]).get(url)
    if article is None:
        print(f"!! article not found: {url}")
        return None
    c = classify(article, {**cfg, "settings": {**cfg["settings"], "min_level": "normal"}}, _rules(),
                 _international())
    if c is None:
        print("!! this article matches none of the configured event types")
        return None
    assign(db.conn, [c], cfg, now)
    return db.conn.execute("SELECT event_id FROM event_report_articles WHERE url = ?", (url,)).fetchone()[0]


# ── CLI ───────────────────────────────────────────────────────────────


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m app.event_reports")
    sub = parser.add_subparsers(dest="cmd", required=True)
    sc = sub.add_parser("scan", help="list the recent articles that would trigger a report; writes nothing")
    sc.add_argument("--hours", type=int, help="look back this many hours instead of the configured window")
    rv = sub.add_parser("review", help="replay a past period: which events would have got a report, and why "
                                       "(asks the fast model; writes no events)")
    rv.add_argument("--hours", type=int, default=168)
    rv.add_argument("--limit", type=int, default=80, help="judge at most this many events, the most recent")
    sub.add_parser("run", help="one detection and writing pass (as in the regular run)")
    jd = sub.add_parser("judge", help="judge the event of one article (sudden? key?) without writing")
    jd.add_argument("--url", required=True)
    g = sub.add_parser("generate", help="write a report now for the event of one article")
    g.add_argument("--url", required=True)
    g.add_argument("--force", action="store_true", help="write even if the event is not judged sudden and key")
    sub.add_parser("list", help="events and their status")
    for name in ("approve", "reject"):
        p = sub.add_parser(name)
        p.add_argument("--id", required=True)
        p.add_argument("--reviewer", required=True)
        p.add_argument("--note", default="")
    for p in sub.choices.values():
        p.add_argument("--db")
    args = parser.parse_args(argv)
    try:
        sys.stdout.reconfigure(encoding="utf-8")  # type: ignore[attr-defined]
    except (AttributeError, ValueError):
        pass
    from .database import Database
    from .settings import get_settings

    cfg = load_config()
    now = datetime.now(timezone.utc)
    with Database(args.db or get_settings().news_db_path) as db:
        conn = db.conn
        ensure_tables(conn)
        if args.cmd == "scan":
            if args.hours:
                cfg = {**cfg, "settings": {**cfg["settings"], "window_hours": args.hours}}
            found = recent_candidates(db, cfg, now)
            articles = db.get_articles_by_urls([c.url for c in found])
            for c in sorted(found, key=lambda c: c.when):
                t = cfg["types"][c.type]
                sig = signals(articles[c.url], cfg, c.types)
                mark = ("突發字眼：" + "、".join(sig["sudden"][:3])) if sig["sudden"] else "無突發字眼"
                if sig["outcome"]:
                    mark += "；意外結果字眼：" + "、".join(sig["outcome"][:3])
                if sig["scheduled"]:
                    mark += "；預排/分析字眼：" + "、".join(sig["scheduled"][:3])
                print(f"{c.when.astimezone(TAIPEI):%m-%d %H:%M}  {t['code']} {t['name']}  {c.level}/{c.score}  "
                      f"{c.source_name}《{c.title}》  [{mark}]")
            print(f"{len(found)} article(s) in the last {cfg['settings'].get('window_hours')}h: "
                  f"{cfg['settings'].get('min_level')} or above, or a sudden title, in configured types. "
                  "Words are hints only; `review` or `judge` asks the model whether an event is sudden and key.")
        elif args.cmd == "review":
            results = review(db, cfg, now, hours=args.hours, limit=args.limit)
            for r in results:
                t = cfg["types"].get(r["type"]) or {}
                print(f"{r['first_seen'].astimezone(TAIPEI):%m-%d %H:%M}  {t.get('code', '?')} {t.get('name', r['type'])}  "
                      f"{r['articles']}篇  【{VERDICT_LABELS[r['verdict']]}】{r['title']}")
                print("    " + verdict_text(r["judgment"]).removeprefix("突發判定："))
            counts = {label: sum(1 for r in results if r["verdict"] == key) for key, label in VERDICT_LABELS.items()}
            print(f"{len(results)} event(s) in the last {args.hours}h: "
                  + "，".join(f"{label} {n}" for label, n in counts.items() if n))
        elif args.cmd == "run":
            print(json.dumps(run(db, now=now, cfg=cfg), ensure_ascii=False, indent=2))
        elif args.cmd in ("judge", "generate"):
            event_id = _event_for_url(db, cfg, args.url, now)
            if event_id is None:
                return 1
            j = judge_event(db, event_id, cfg, now)
            print(f"{event_id}  " + verdict_text(j))
            ok = not j.get("error") and outcome(j) == "write"
            if args.cmd == "judge":
                return 0
            if not ok and not args.force:
                print("!! not written: the event is not judged sudden and key (use --force to write anyway)")
                return 1
            print(json.dumps(generate(db, event_id, cfg, now, sudden=j["reasons"] if ok else ["分析員指定（--force）"]),
                             ensure_ascii=False, indent=2))
        elif args.cmd == "list":
            rows = conn.execute("SELECT event_id, status, type, level, score, title, folder, sudden FROM event_reports "
                                "ORDER BY first_seen DESC LIMIT 50").fetchall()
            for eid, status, etype, level, score, title, folder, sudden in rows:
                code = (cfg["types"].get(etype) or {}).get("code", "?")
                n = conn.execute("SELECT COUNT(*) FROM event_report_articles WHERE event_id = ?", (eid,)).fetchone()[0]
                print(f"{eid}  {status:<10} {code} {level}/{score}  {n}篇  {title}")
                if sudden:
                    print("    " + "；".join(json.loads(sudden)))
                if folder:
                    print(f"    {folder}")
            if not rows:
                print("No events yet.")
        else:
            meta = decide(conn, args.id, "approved" if args.cmd == "approve" else "rejected", args.reviewer, args.note)
            print(f"{args.id}: {meta['status']} (edited {meta['edit_ratio']:.0%})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

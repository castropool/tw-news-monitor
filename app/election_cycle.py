"""Time-switched election cycle section for Word digests (zero LLM).

Before ``switch_date`` (default 2027-04-01, Taipei date):
    shows the "立委补选" section grouped by 全局动向 + county/city.
On/after ``switch_date``:
    automatically switches to "2028总统、立委选举" grouped by
    总统大选 / 立委选举 / 选战综合.

Override manually via ``ELECTION_CYCLE_PHASE=by_election|general_2028|off``.
"""

from __future__ import annotations

import logging
import os
import re
from datetime import date, datetime
from pathlib import Path

import yaml

from .election2026.hanzi_utils import to_traditional
from .models import Article
from .time_utils import TAIPEI

logger = logging.getLogger(__name__)

DEFAULT_CONFIG_PATH = Path(__file__).resolve().parent.parent / "config" / "election_cycle.yaml"
DEFAULT_SWITCH_DATE = "2027-04-01"
DISABLED_CONFIG: dict = {"enabled": False}

_SUMMARY_TRAILER_RE = re.compile(
    r"(?:延伸閱讀|延伸阅读|更多新聞|更多新闻|相關新聞|相关新闻|相關報導|相关报导|看更多)\s*[:：].*",
    re.S,
)


def clean_cycle_summary(summary: str | None) -> str:
    """Strip trailing '延伸閱讀：...' / related-link blocks from summaries."""
    if not summary:
        return ""
    return _SUMMARY_TRAILER_RE.sub("", summary).strip()


def load_election_cycle_config(path: Path | None = None) -> dict:
    """Load config/election_cycle.yaml; fail safely to disabled on error."""
    target = path or DEFAULT_CONFIG_PATH
    try:
        if not target.exists():
            return dict(DISABLED_CONFIG)
        data = yaml.safe_load(target.read_text(encoding="utf-8"))
        if not isinstance(data, dict) or not data.get("enabled", False):
            return dict(DISABLED_CONFIG)
        return data
    except Exception as exc:  # noqa: BLE001
        logger.warning("Failed to load election_cycle config %s: %s", target, exc)
        return dict(DISABLED_CONFIG)


def _taipei_date(as_of: date | datetime | None) -> date:
    if as_of is None:
        return datetime.now(TAIPEI).date()
    if isinstance(as_of, datetime):
        if as_of.tzinfo is None:
            return as_of.date()
        return as_of.astimezone(TAIPEI).date()
    return as_of


def resolve_active_phase(
    cfg: dict | None,
    as_of: date | datetime | None = None,
) -> tuple[str | None, dict | None]:
    """Return ``(phase_key, phase_cfg)`` or ``(None, None)`` when disabled."""
    if not cfg or not cfg.get("enabled", False):
        return None, None
    phases = cfg.get("phases") or {}
    if not isinstance(phases, dict) or not phases:
        return None, None

    override = os.getenv("ELECTION_CYCLE_PHASE", "").strip().lower()
    if override in ("off", "none", "false", "0"):
        return None, None
    if override and override in phases and isinstance(phases[override], dict):
        return override, phases[override]

    switch_raw = str(cfg.get("switch_date") or DEFAULT_SWITCH_DATE).strip()
    try:
        switch_dt = date.fromisoformat(switch_raw)
    except ValueError:
        logger.warning("Invalid election_cycle switch_date %r; defaulting to %s", switch_raw, DEFAULT_SWITCH_DATE)
        switch_dt = date.fromisoformat(DEFAULT_SWITCH_DATE)

    key = "by_election" if _taipei_date(as_of) < switch_dt else "general_2028"
    phase = phases.get(key)
    if not isinstance(phase, dict):
        return None, None
    return key, phase


def _norm_terms(terms) -> list[str]:
    return [to_traditional(str(t)) for t in (terms or []) if str(t).strip()]


def _matched_regions(text: str, regions_cfg: dict) -> set[str]:
    """Return canonical (or merged-display) region names found in ``text``."""
    aliases = regions_cfg.get("aliases") or {}
    merge_groups = regions_cfg.get("merge_groups") or {}
    reverse_merge: dict[str, str] = {}
    for merged_name, members in merge_groups.items():
        for member in members or []:
            reverse_merge[to_traditional(str(member))] = str(merged_name)

    found: set[str] = set()
    for canon, alias_list in aliases.items():
        canon_t = to_traditional(str(canon))
        candidates = [canon_t] + [to_traditional(str(a)) for a in (alias_list or [])]
        if any(tok and tok in text for tok in candidates):
            found.add(reverse_merge.get(canon_t, canon_t))
    return found


def _classify_by_election(t_title: str, t_summary: str, phase_cfg: dict) -> str | None:
    combined = f"{t_title} {t_summary}"
    strong_terms = _norm_terms(phase_cfg.get("strong_terms"))
    is_strong = any(term in combined for term in strong_terms)

    if not is_strong:
        hard_neg = _norm_terms(phase_cfg.get("hard_negative_terms"))
        if any(term in combined for term in hard_neg):
            return None
        leg_terms = _norm_terms(phase_cfg.get("combo_legislative_terms"))
        by_terms = _norm_terms(phase_cfg.get("combo_byelection_terms"))
        if not (any(term in combined for term in leg_terms) and any(term in combined for term in by_terms)):
            return None

    national_terms = _norm_terms(phase_cfg.get("national_terms"))
    if any(term in combined for term in national_terms):
        return "全局动向"

    regions_cfg = phase_cfg.get("regions") or {}
    hits = _matched_regions(t_title, regions_cfg)
    if not hits and t_summary:
        hits = _matched_regions(t_summary, regions_cfg)
    if len(hits) == 1:
        return next(iter(hits))
    return "全局动向"


def _classify_general_2028(article: Article, t_title: str, t_summary: str, phase_cfg: dict) -> str | None:
    combined = f"{t_title} {t_summary}"
    tw_anchors = _norm_terms(phase_cfg.get("taiwan_anchor_terms"))
    has_tw_anchor = any(term in combined for term in tw_anchors)

    if article.category == "international" and not has_tw_anchor:
        return None

    foreign_neg = _norm_terms(phase_cfg.get("foreign_negative_terms"))
    if any(term in combined for term in foreign_neg) and not has_tw_anchor:
        return None

    year_anchor = str(phase_cfg.get("year_anchor") or "2028")
    retro_neg = _norm_terms(phase_cfg.get("retrospective_negative_terms"))
    if any(term in combined for term in retro_neg) and year_anchor not in combined:
        return None

    strong_terms = _norm_terms(phase_cfg.get("strong_terms"))
    tw_ctx = _norm_terms(phase_cfg.get("taiwan_context_terms"))
    matched = any(term in combined for term in strong_terms) or (
        year_anchor in combined
        and any(term in combined for term in tw_ctx)
        and has_tw_anchor
    )
    if not matched:
        return None

    pres_terms = _norm_terms(phase_cfg.get("presidential_terms"))
    leg_terms = _norm_terms(phase_cfg.get("legislative_terms"))
    is_pres = any(term in combined for term in pres_terms)
    is_leg = any(term in combined for term in leg_terms)
    if is_pres and not is_leg:
        return "总统大选"
    if is_leg and not is_pres:
        return "立委选举"
    return "选战综合"


def classify_cycle_article(article: Article, phase_key: str, phase_cfg: dict) -> str | None:
    """Return subgroup name when ``article`` belongs to the active phase, else None."""
    t_title = to_traditional(article.title or "")
    t_summary = to_traditional(clean_cycle_summary(article.summary))
    if phase_key == "by_election":
        return _classify_by_election(t_title, t_summary, phase_cfg)
    if phase_key == "general_2028":
        return _classify_general_2028(article, t_title, t_summary, phase_cfg)
    return None


def group_cycle_articles(
    articles: list[Article],
    phase_key: str,
    phase_cfg: dict,
) -> tuple[list[tuple[str, list[Article]]], set[str]]:
    """Group matching articles in configured display order; return ``(groups, urls)``."""
    buckets: dict[str, list[Article]] = {}
    matched_urls: set[str] = set()
    for article in articles:
        group = classify_cycle_article(article, phase_key, phase_cfg)
        if group is None:
            continue
        buckets.setdefault(group, []).append(article)
        matched_urls.add(article.url)

    if not buckets:
        return [], set()

    if phase_key == "by_election":
        order = list((phase_cfg.get("regions") or {}).get("display_order") or [])
    else:
        order = list(phase_cfg.get("sub_groups") or ["总统大选", "立委选举", "选战综合"])

    groups: list[tuple[str, list[Article]]] = []
    seen: set[str] = set()
    for name in order:
        if name in buckets:
            groups.append((name, buckets[name]))
            seen.add(name)
    for name, items in buckets.items():
        if name not in seen:
            groups.append((name, items))
    return groups, matched_urls

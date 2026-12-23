"""Configuration: ``config/fast_alerts.yaml`` plus environment switches."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
CONFIG_PATH = ROOT / "config" / "fast_alerts.yaml"
SOURCES_PATH = ROOT / "config" / "sources.yaml"


def _env(name: str) -> str:
    return os.getenv(name, "").strip()


def flag(name: str) -> bool:
    return _env(name).lower() in ("1", "true", "yes", "on")


def load_config(path: Path | None = None) -> dict:
    return yaml.safe_load((path or CONFIG_PATH).read_text(encoding="utf-8")) or {}


def load_sources(cfg: dict, sources_path: Path | None = None) -> list[dict]:
    """The lane's sources: ids picked from ``config/sources.yaml``, then the lane's own."""
    all_sources = yaml.safe_load((sources_path or SOURCES_PATH).read_text(encoding="utf-8")) or {}
    by_id = {s["id"]: s for s in all_sources.get("sources") or []}
    out = []
    for sid in cfg.get("media_source_ids") or []:
        if sid not in by_id:
            raise ValueError(f"fast_alerts.yaml names an unknown source: {sid}")
        out.append({**by_id[sid], "max_pages": 1, "lane": "media"})
    out += [{**s, "lane": "media"} for s in cfg.get("extra_media_sources") or []]
    out += [{**s, "lane": "official"} for s in cfg.get("official_sources") or []]
    out = [s for s in out if s.get("enabled") is not False]
    ids = [s["id"] for s in out]
    if len(ids) != len(set(ids)):
        raise ValueError("fast_alerts.yaml has duplicate source ids")
    return out


@dataclass(frozen=True, slots=True)
class Channels:
    app_id: str
    app_secret: str
    group_chat: str
    analyst_chat: str
    live: bool
    paused: bool


def channels() -> Channels:
    """Same bot and group as the event service (deploy/tw-news-event-feishu), so one env file serves both."""
    return Channels(
        app_id=_env("EVENT_FEISHU_APP_ID") or _env("FEISHU_APP_ID"),
        app_secret=_env("EVENT_FEISHU_APP_SECRET") or _env("FEISHU_APP_SECRET"),
        group_chat=_env("EVENT_FEISHU_ALERT_CHAT_ID") or _env("FEISHU_CHAT_ID"),
        analyst_chat=_env("FAST_ALERTS_ANALYST_CHAT_ID"),
        live=_env("FAST_ALERTS_MODE").lower() == "live",
        paused=flag("FAST_ALERTS_DISABLE_SEND"),
    )


def db_path() -> Path:
    value = _env("FAST_ALERTS_DB_PATH")
    return Path(value) if value else ROOT / "data" / "fast_alerts.db"

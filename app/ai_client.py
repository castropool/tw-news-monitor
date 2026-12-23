"""Model clients by tier, all through the budgeted, logged DeepSeekClient.

- ``fast``: routine high-volume work (summaries, translation, extraction).
  Model: ``AI_MODEL_FAST``, else ``SUMMARIZER_MODEL``, else ``DEEPSEEK_MODEL``.
- ``strong``: low-volume reasoning (weekly assessment drafting).
  Model: ``AI_MODEL_STRONG``; default ``deepseek-v4-pro``, written with the
  ``deepseek/`` prefix only when the fast model uses one (the endpoint's
  naming style).

Endpoint and key are shared with the summarizer (``SUMMARIZER_BASE_URL`` /
``SUMMARIZER_API_KEY``, falling back to ``DEEPSEEK_*``), so both tiers go
through the same local gateway by default.
"""

from __future__ import annotations

import os

from .deepseek_analysis import DeepSeekClient

DEFAULT_STRONG_MODEL = "deepseek/deepseek-v4-pro"
GEMINI_OPENAI_BASE_URL = "https://generativelanguage.googleapis.com/v1beta/openai"
TIERS = ("fast", "strong")

DEFAULT_TASK_EFFORT = {
    "summary": "disabled",
    "translation": "disabled",
    "extraction": "low",
    "event_suddenness": "low",
    "event_report": "high",
    "weekly_combined": "high",
    "weekly_assessment": "high",
    "assistant": "high",
}


def effort_for(task: str, tier: str = "fast") -> str | None:
    """Choose thinking/reasoning effort per task for best cost/quality balance."""
    task_key = (task or "").strip().lower()
    env_override = os.getenv(f"AI_EFFORT_{task_key.upper()}", "").strip()
    if env_override:
        return env_override.lower()
    default_override = os.getenv("AI_EFFORT_DEFAULT", "").strip()
    if default_override:
        return default_override.lower()
    if task_key in DEFAULT_TASK_EFFORT:
        return DEFAULT_TASK_EFFORT[task_key]
    if task_key.startswith("weekly_"):
        return "high"
    return "high" if tier == "strong" else "low"


def _int_env(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, str(default)).strip())
    except (TypeError, ValueError):
        return default


def _is_gemini_model(model: str) -> bool:
    return (model or "").strip().lower().startswith(("gemini", "models/gemini"))


def configured(tier: str = "fast") -> bool:
    if tier == "strong":
        strong_model = model_for("strong")
        if os.getenv("AI_STRONG_API_KEY", "").strip():
            return True
        if _is_gemini_model(strong_model) and os.getenv("GEMINI_API_KEY", "").strip():
            return True
    return bool((os.getenv("SUMMARIZER_API_KEY", "") or os.getenv("DEEPSEEK_API_KEY", "")).strip())


def model_for(tier: str) -> str:
    if tier not in TIERS:
        raise ValueError(f"unknown AI tier {tier!r}; expected one of {TIERS}")
    fast = (
        os.getenv("AI_MODEL_FAST", "").strip()
        or os.getenv("SUMMARIZER_MODEL", "").strip()
        or os.getenv("DEEPSEEK_MODEL", "").strip()
        or "deepseek-chat"
    )
    if tier == "strong":
        explicit = os.getenv("AI_MODEL_STRONG", "").strip()
        if explicit:
            return explicit
        # Follow the endpoint's naming, as shown by the working fast model:
        # the local Command Code gateway takes "deepseek/deepseek-v4-pro",
        # DeepSeek-style endpoints take the bare "deepseek-v4-pro".
        return DEFAULT_STRONG_MODEL if "/" in fast else DEFAULT_STRONG_MODEL.split("/", 1)[1]
    return fast


def make_client(task: str, tier: str = "fast") -> DeepSeekClient | None:
    """A client labelled ``task`` for the ledger; None when no endpoint is set."""
    if not configured(tier):
        return None
    model = model_for(tier)
    timeout = (
        max(_int_env("AI_STRONG_TIMEOUT_SECONDS", 420), _int_env("SUMMARIZER_TIMEOUT_SECONDS", 180))
        if tier == "strong"
        else _int_env("SUMMARIZER_TIMEOUT_SECONDS", 180)
    )
    if tier == "strong":
        strong_key = (
            os.getenv("AI_STRONG_API_KEY", "").strip()
            or (os.getenv("GEMINI_API_KEY", "").strip() if _is_gemini_model(model) else "")
        )
        if strong_key:
            strong_base = (
                os.getenv("AI_STRONG_BASE_URL", "").strip()
                or (
                    GEMINI_OPENAI_BASE_URL
                    if _is_gemini_model(model)
                    else os.getenv("SUMMARIZER_BASE_URL", os.getenv("DEEPSEEK_BASE_URL", "https://api.deepseek.com"))
                )
            )
            return DeepSeekClient(
                api_key=strong_key,
                base_url=strong_base,
                model=model,
                timeout=timeout,
                max_retries=_int_env("SUMMARIZER_MAX_RETRIES", 2),
                task=task,
                reasoning_effort=effort_for(task, tier),
            )
    api_key = os.getenv("SUMMARIZER_API_KEY", "") or os.getenv("DEEPSEEK_API_KEY", "")
    return DeepSeekClient(
        api_key=api_key.strip(),
        base_url=os.getenv("SUMMARIZER_BASE_URL", os.getenv("DEEPSEEK_BASE_URL", "https://api.deepseek.com")),
        model=model,
        timeout=timeout,
        max_retries=_int_env("SUMMARIZER_MAX_RETRIES", 2),
        task=task,
        reasoning_effort=effort_for(task, tier),
    )

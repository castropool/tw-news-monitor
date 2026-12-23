"""AI usage ledger and the monthly spending ceiling."""

from datetime import datetime, timezone

import pytest

import app.deepseek_analysis as deepseek_module
from app import ai_usage, summarizer
from app.deepseek_analysis import DeepSeekClient
from app.models import Article


class Resp:
    def __init__(self, content='{"ok": true}', usage=None):
        self.status_code = 200
        self._data = {"choices": [{"message": {"content": content}}], "usage": usage or {}}
        self.text = ""

    def raise_for_status(self):
        pass

    def json(self):
        return self._data


@pytest.fixture
def posts(monkeypatch):
    import httpx

    sent = []

    def fake_post(url, **kwargs):
        sent.append(kwargs["json"])
        return Resp(usage={"prompt_tokens": 1000, "completion_tokens": 500})

    monkeypatch.setattr(httpx, "post", fake_post)
    monkeypatch.setattr(deepseek_module.time, "sleep", lambda s: None)
    return sent


def test_token_estimate_counts_han_characters_fully():
    assert ai_usage.estimate_tokens("國防部") == 3
    assert ai_usage.estimate_tokens("abcdef") == 2
    assert ai_usage.estimate_tokens("") == 0


def test_cost_uses_peak_rate_and_dearest_rate_for_unknown_models():
    flash = ai_usage.estimate_cost("deepseek/deepseek-v4-flash", 1_000_000, 1_000_000)
    assert flash == pytest.approx(0.44 + 1.32)
    unknown = ai_usage.estimate_cost("some-new-model", 1_000_000, 1_000_000)
    assert unknown == pytest.approx(1.32 + 3.96)


def test_each_call_is_logged_with_task_model_and_reported_tokens(posts):
    client = DeepSeekClient(api_key="k", base_url="http://127.0.0.1:8765/v1",
                            model="deepseek/deepseek-v4-flash", task="summary")
    assert client.analyze("sys", "user")["status"] == "success"
    rows = ai_usage.month_report()
    assert len(rows) == 1
    task, model, status, calls, tin, tout, cost = rows[0]
    assert (task, model, status, calls, tin, tout) == (
        "summary", "deepseek/deepseek-v4-flash", "success", 1, 1000, 500)
    assert cost == pytest.approx(ai_usage.estimate_cost(model, 1000, 500))


def test_zero_usage_from_gateway_is_estimated_from_text(monkeypatch):
    import httpx

    monkeypatch.setattr(httpx, "post", lambda url, **kw: Resp(content='{"摘要": "國防部"}'))
    client = DeepSeekClient(api_key="k", model="deepseek/deepseek-v4-flash")
    client.analyze("系統", "使用者輸入")
    (_, _, _, _, tin, tout, cost), = ai_usage.month_report()
    assert tin == ai_usage.estimate_tokens("系統使用者輸入") and tout > 0 and cost > 0


def test_failed_calls_cost_nothing_unless_tokens_reported(monkeypatch):
    import httpx

    def down(url, **kw):
        raise httpx.ConnectError("gateway down")

    monkeypatch.setattr(httpx, "post", down)
    monkeypatch.setattr(deepseek_module.time, "sleep", lambda s: None)
    client = DeepSeekClient(api_key="k", max_retries=0)
    assert client.analyze("sys", "長" * 5000)["status"] == "error"
    assert ai_usage.month_spend() == 0.0
    assert ai_usage.month_report()[0][2] == "error"


def test_calls_are_refused_once_the_ceiling_is_reached(posts, monkeypatch):
    monkeypatch.setenv("AI_MONTHLY_BUDGET_USD", "15")
    ai_usage.record_call(task="summary", provider="p", model="deepseek/deepseek-v4-pro",
                         status="success", input_tokens=2_000_000, output_tokens=3_200_000)
    assert ai_usage.month_spend() >= 15
    result = DeepSeekClient(api_key="k", task="summary").analyze("sys", "user")
    assert result == {"status": "error", "error": "budget_exceeded"}
    assert posts == []  # nothing was sent
    statuses = {row[2] for row in ai_usage.month_report()}
    assert "blocked" in statuses


def test_spend_resets_with_the_calendar_month(posts, monkeypatch):
    ai_usage.record_call(task="t", provider="p", model="deepseek/deepseek-v4-pro", status="success",
                         input_tokens=20_000_000, output_tokens=0,
                         now=datetime(2026, 10, 31, 23, 0, tzinfo=timezone.utc))
    assert ai_usage.month_spend("2026-10") > 15
    ai_usage.check_budget(now=datetime(2026, 11, 1, 0, 30, tzinfo=timezone.utc))  # no raise


def test_unreadable_ledger_never_blocks_calls(posts, monkeypatch, tmp_path):
    monkeypatch.setenv("AI_USAGE_DB_PATH", str(tmp_path))  # a directory, not a DB file
    assert DeepSeekClient(api_key="k").analyze("sys", "user")["status"] == "success"


def test_summaries_fall_back_when_budget_is_spent(monkeypatch):
    monkeypatch.setenv("SUMMARIZER_MODE", "llm")
    monkeypatch.setenv("SUMMARIZER_API_KEY", "cmd-local")
    monkeypatch.setenv("AI_MONTHLY_BUDGET_USD", "0")
    article = Article(
        source_id="t", source_name="中央社", category="politics", title="國防部記者會",
        url="https://x/1", published_at=datetime(2026, 11, 14, 7), fetched_at=datetime(2026, 11, 14, 7),
        position=1,
    )
    summarizer.enrich_articles_with_summaries([article])
    assert article.summary_source != "llm"


def test_summarizer_and_translation_label_their_tasks(monkeypatch):
    monkeypatch.setenv("SUMMARIZER_API_KEY", "cmd-local")
    assert summarizer._load_deepseek_client().task == "summary"
    assert summarizer._load_deepseek_client(task="translation").task == "translation"


def test_report_cli(posts, capsys):
    DeepSeekClient(api_key="k", model="deepseek/deepseek-v4-flash", task="summary").analyze("s", "u")
    assert ai_usage.main([]) == 0
    out = capsys.readouterr().out
    assert "of $15.00 ceiling" in out and "summary" in out


def test_identical_requests_are_served_from_cache_at_zero_cost(posts):
    client = DeepSeekClient(api_key="k", model="deepseek/deepseek-v4-flash", task="summary")
    first = client.analyze("sys", "same prompt")
    second = client.analyze("sys", "same prompt")
    assert len(posts) == 1
    assert first["ok"] is True and second["ok"] is True and second.get("cached") is True
    statuses = {row[2]: row for row in ai_usage.month_report()}
    assert statuses["cache_hit"][6] == 0
    client.analyze("sys", "different prompt")
    assert len(posts) == 2


def test_cache_can_be_disabled_and_expires(posts, monkeypatch):
    monkeypatch.setenv("AI_CACHE_ENABLED", "0")
    client = DeepSeekClient(api_key="k", model="m")
    client.analyze("s", "u")
    client.analyze("s", "u")
    assert len(posts) == 2
    monkeypatch.setenv("AI_CACHE_ENABLED", "1")
    key = ai_usage.cache_key("m", "s", "u")
    ai_usage.cache_put(key, "m", '{"x": 1}', now=datetime(2026, 1, 1, tzinfo=timezone.utc))
    assert ai_usage.cache_get(key) is None  # older than 30 days


def test_model_tiers(monkeypatch):
    from app import ai_client

    monkeypatch.setenv("SUMMARIZER_API_KEY", "cmd-local")
    monkeypatch.setenv("SUMMARIZER_MODEL", "deepseek/deepseek-v4-flash")
    monkeypatch.delenv("AI_MODEL_STRONG", raising=False)
    assert ai_client.make_client("summary").model == "deepseek/deepseek-v4-flash"
    assert ai_client.make_client("assessment", "strong").model == "deepseek/deepseek-v4-pro"
    monkeypatch.setenv("AI_MODEL_FAST", "deepseek/x-fast")
    assert ai_client.make_client("extraction").model == "deepseek/x-fast"
    with pytest.raises(ValueError):
        ai_client.model_for("medium")
    monkeypatch.delenv("SUMMARIZER_API_KEY")
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    assert ai_client.make_client("summary") is None


def test_strong_model_follows_the_endpoint_naming(monkeypatch):
    from app import ai_client

    monkeypatch.delenv("AI_MODEL_STRONG", raising=False)
    monkeypatch.delenv("AI_MODEL_FAST", raising=False)
    monkeypatch.setenv("SUMMARIZER_MODEL", "deepseek-flash")  # live server: bare names
    assert ai_client.model_for("strong") == "deepseek-v4-pro"
    monkeypatch.setenv("SUMMARIZER_MODEL", "deepseek/deepseek-v4-flash")  # local gateway
    assert ai_client.model_for("strong") == "deepseek/deepseek-v4-pro"
    monkeypatch.setenv("AI_MODEL_STRONG", "custom-model")
    assert ai_client.model_for("strong") == "custom-model"


def test_strong_tier_gets_a_longer_timeout(monkeypatch):
    from app import ai_client

    monkeypatch.setenv("SUMMARIZER_API_KEY", "k")
    monkeypatch.setenv("SUMMARIZER_TIMEOUT_SECONDS", "60")
    monkeypatch.delenv("AI_STRONG_TIMEOUT_SECONDS", raising=False)
    assert ai_client.make_client("summary").timeout == 60
    assert ai_client.make_client("assistant", "strong").timeout == 420


def test_reply_with_unreadable_json_is_still_charged(monkeypatch):
    """Audit finding: a billed reply whose JSON failed to parse was logged at $0."""
    import httpx

    monkeypatch.setattr(httpx, "post", lambda url, **kw: Resp(content="這不是 JSON", usage={
        "prompt_tokens": 1000, "completion_tokens": 400}))
    client = DeepSeekClient(api_key="k", model="deepseek/deepseek-v4-flash", max_retries=0)
    assert client.analyze("sys", "user")["error"] == "json_parse"
    (_, _, status, _, tin, tout, cost), = ai_usage.month_report()
    assert (status, tin, tout) == ("error", 1000, 400) and cost > 0


def test_unreadable_reply_from_gateway_without_usage_is_estimated(monkeypatch):
    import httpx

    monkeypatch.setattr(httpx, "post", lambda url, **kw: Resp(content="半截回答"))
    DeepSeekClient(api_key="k", model="deepseek/deepseek-v4-flash", max_retries=0).analyze("系統", "輸入")
    assert ai_usage.month_spend() > 0


def test_each_billed_retry_is_counted(monkeypatch):
    import httpx

    replies = iter([Resp(content='["list, not object"]', usage={"prompt_tokens": 500, "completion_tokens": 50}),
                    Resp(content='{"ok": true}', usage={"prompt_tokens": 500, "completion_tokens": 50})])
    monkeypatch.setattr(httpx, "post", lambda url, **kw: next(replies))
    monkeypatch.setattr(deepseek_module.time, "sleep", lambda s: None)
    assert DeepSeekClient(api_key="k", model="m", max_retries=1).analyze("s", "u")["status"] == "success"
    (_, _, _, _, tin, tout, _), = ai_usage.month_report()
    assert (tin, tout) == (1000, 100)


def test_a_call_that_would_cross_the_ceiling_is_refused(posts, monkeypatch):
    """Audit finding: one call could take spend past the ceiling."""
    monkeypatch.setenv("AI_MONTHLY_BUDGET_USD", "1")
    ai_usage.record_call(task="t", provider="p", model="deepseek/deepseek-v4-pro", status="success",
                         input_tokens=0, output_tokens=250_000)  # $0.99 at peak rate
    assert ai_usage.month_spend() < 1
    big_prompt = "長" * 50_000  # ~ $0.07 more at the pro rate
    result = DeepSeekClient(api_key="k", model="deepseek/deepseek-v4-pro").analyze("sys", big_prompt)
    assert result["error"] == "budget_exceeded" and posts == []
    assert DeepSeekClient(api_key="k", model="deepseek/deepseek-v4-flash").analyze("s", "短")["status"] == "success"


def test_gemini_helium_pricing_keeps_unknown_rate_unchanged():
    assert ai_usage.estimate_cost("gemini-helium", 1_000_000, 1_000_000) == pytest.approx(1.50 + 7.50)
    assert ai_usage.estimate_cost("models/gemini-4-neon", 1_000_000, 1_000_000) == pytest.approx(3.00 + 15.00)
    assert ai_usage.estimate_cost("some-unknown-model", 1_000_000, 1_000_000) == pytest.approx(1.32 + 3.96)


def test_per_provider_budget_isolation_between_deepseek_and_gemini(monkeypatch):
    monkeypatch.setenv("AI_MONTHLY_BUDGET_USD", "30")
    monkeypatch.setenv("GEMINI_MONTHLY_BUDGET_USD", "10")
    # $16.42 already spent on DeepSeek must NOT block Gemini
    ai_usage.record_call(
        task="summary", provider="api.deepseek.com", model="deepseek-v4-flash",
        status="success", input_tokens=10_000_000, output_tokens=9_106_060,
    )
    assert ai_usage.month_spend(provider="api.deepseek.com") == pytest.approx(16.42, abs=0.01)
    ai_usage.check_budget(pending_cost=0.5, provider="generativelanguage.googleapis.com")
    # Spending > $10 on Gemini blocks Gemini, but DeepSeek (< $30) stays allowed
    ai_usage.record_call(
        task="weekly_combined", provider="generativelanguage.googleapis.com", model="gemini-helium",
        status="success", input_tokens=1_000_000, output_tokens=1_150_000,
    )
    with pytest.raises(ai_usage.BudgetExceeded):
        ai_usage.check_budget(pending_cost=0.01, provider="generativelanguage.googleapis.com")
    ai_usage.check_budget(pending_cost=1.0, provider="api.deepseek.com")


def test_dual_provider_routing_and_gemini_payload(posts, monkeypatch):
    from app import ai_client

    monkeypatch.delenv("SUMMARIZER_API_KEY", raising=False)
    monkeypatch.delenv("SUMMARIZER_BASE_URL", raising=False)
    monkeypatch.delenv("SUMMARIZER_MODEL", raising=False)
    monkeypatch.delenv("AI_STRONG_API_KEY", raising=False)
    monkeypatch.delenv("AI_STRONG_BASE_URL", raising=False)
    monkeypatch.setenv("DEEPSEEK_API_KEY", "ds-key")
    monkeypatch.setenv("DEEPSEEK_MODEL", "deepseek-v4-flash")
    monkeypatch.setenv("AI_MODEL_FAST", "deepseek-v4-flash")
    monkeypatch.setenv("GEMINI_API_KEY", "gm-key")
    monkeypatch.setenv("AI_MODEL_STRONG", "gemini-helium")
    monkeypatch.setenv("AI_MONTHLY_BUDGET_USD", "30")
    monkeypatch.setenv("GEMINI_MONTHLY_BUDGET_USD", "10")

    fast = ai_client.make_client("summary", "fast")
    strong = ai_client.make_client("weekly_combined", "strong")
    ev = ai_client.make_client("event_report", "strong")

    assert fast is not None and fast.provider == "api.deepseek.com" and fast.model == "deepseek-v4-flash"
    assert strong is not None and strong.provider == "generativelanguage.googleapis.com" and strong.model == "gemini-helium"
    assert ev is not None and ev.provider == "generativelanguage.googleapis.com" and ev.model == "gemini-helium"

    assert fast.analyze("sys", "user")["status"] == "success"
    assert strong.analyze("sys", "user")["status"] == "success"

    ds_body, gm_body = posts[0], posts[1]
    assert ds_body.get("thinking") == {"type": "disabled"}
    assert "thinking" not in gm_body
    assert gm_body.get("reasoning_effort") == "high"


def test_gemini_thinking_tokens_included_in_billed_output(monkeypatch):
    import httpx

    monkeypatch.setattr(
        httpx,
        "post",
        lambda url, **kw: Resp(
            content='{"ok": true}',
            usage={"prompt_tokens": 62, "completion_tokens": 12, "total_tokens": 215},
        ),
    )
    client = DeepSeekClient(
        api_key="gm-key",
        base_url="https://generativelanguage.googleapis.com/v1beta/openai",
        model="gemini-helium",
        task="weekly_combined",
        reasoning_effort="high",
    )
    res = client.analyze("sys", "user")
    assert res["status"] == "success"
    assert res["input_tokens"] == 62
    assert res["output_tokens"] == 153
    task, model, status, calls, tin, tout, cost = ai_usage.month_report()[0]
    assert (task, model, status, calls, tin, tout) == ("weekly_combined", "gemini-helium", "success", 1, 62, 153)
    assert cost == pytest.approx(ai_usage.estimate_cost("gemini-helium", 62, 153))

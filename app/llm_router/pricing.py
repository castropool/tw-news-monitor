"""Command Code 模型定价与成本估算（订阅 credits，单位 $/1M tokens）。

数据来源：commandcode.ai/models 页（2026-08 抓取，off-peak/peak 两档）。
- DeepSeek V4 Pro：off-peak 0.66/1.98（in/out），peak 1.32/3.96，cache-read 0.044
- DeepSeek V4 Flash：off-peak 0.22/0.66，peak 0.44/1.32，cache-read ~0.007~0.33
"""

from __future__ import annotations

from dataclasses import dataclass

# 默认按 off-peak 估算（每天 17 小时为 off-peak）
MODEL_PRICING: dict[str, dict] = {
    "deepseek/deepseek-v4-pro": {
        "input_per_m": 0.66,
        "output_per_m": 1.98,
        "input_peak_per_m": 1.32,
        "output_peak_per_m": 3.96,
        "cache_read_per_m": 0.044,
    },
    "deepseek/deepseek-v4-flash": {
        "input_per_m": 0.22,
        "output_per_m": 0.66,
        "input_peak_per_m": 0.44,
        "output_peak_per_m": 1.32,
        "cache_read_per_m": 0.007,
    },
}


# Google AI Studio (Gemini) 标准付费价（$/1M tokens，思考 tokens 按输出计费）。
# 独立存放，保持 MODEL_PRICING 中的 _DEFAREST 上界不变。
GEMINI_MODEL_PRICING: dict[str, dict] = {
    "gemini/gemini-helium": {
        "input_per_m": 1.50,
        "output_per_m": 7.50,
        "input_peak_per_m": 1.50,
        "output_peak_per_m": 7.50,
        "cache_read_per_m": 0.075,
    },
    "gemini/gemini-4-hydrogen": {
        "input_per_m": 1.50,
        "output_per_m": 7.50,
        "input_peak_per_m": 1.50,
        "output_peak_per_m": 7.50,
        "cache_read_per_m": 0.075,
    },
    "gemini/gemini-4-neon": {
        "input_per_m": 3.00,
        "output_per_m": 15.00,
        "input_peak_per_m": 3.00,
        "output_peak_per_m": 15.00,
        "cache_read_per_m": 0.15,
    },
    "gemini/gemini-2.5-flash-lite": {
        "input_per_m": 0.10,
        "output_per_m": 0.40,
        "input_peak_per_m": 0.10,
        "output_peak_per_m": 0.40,
        "cache_read_per_m": 0.01,
    },
    "gemini/gemini-2.5-flash": {
        "input_per_m": 0.30,
        "output_per_m": 2.50,
        "input_peak_per_m": 0.30,
        "output_peak_per_m": 2.50,
        "cache_read_per_m": 0.03,
    },
    "gemini/gemini-3-flash-preview": {
        "input_per_m": 0.50,
        "output_per_m": 3.00,
        "input_peak_per_m": 0.50,
        "output_peak_per_m": 3.00,
        "cache_read_per_m": 0.05,
    },
}


@dataclass
class CostBreakdown:
    model: str
    input_tokens: int = 0
    output_tokens: int = 0
    input_cost: float = 0.0
    output_cost: float = 0.0
    total_cost: float = 0.0
    calls: int = 0
    peak: bool = False

    def to_dict(self) -> dict:
        return {
            "model": self.model,
            "calls": self.calls,
            "input_tokens": self.input_tokens,
            "output_tokens": self.output_tokens,
            "input_cost_usd": round(self.input_cost, 6),
            "output_cost_usd": round(self.output_cost, 6),
            "total_cost_usd": round(self.total_cost, 6),
            "peak": self.peak,
        }


def estimate_cost(
    model: str,
    input_tokens: int,
    output_tokens: int,
    *,
    peak: bool = False,
) -> float:
    """按给定模型与用量估算 credits 成本（美元）。"""
    pricing = MODEL_PRICING.get(model)
    if not pricing:
        return 0.0
    if peak:
        input_rate = pricing["input_peak_per_m"]
        output_rate = pricing["output_peak_per_m"]
    else:
        input_rate = pricing["input_per_m"]
        output_rate = pricing["output_per_m"]
    return (input_tokens / 1_000_000) * input_rate + (output_tokens / 1_000_000) * output_rate


def normalize_model_id(model: str) -> str:
    """接受短名（flash/pro/helium/neon）或完整 id（deepseek/... / gemini/...）。"""
    model = model.strip()
    if model.startswith("models/"):
        model = model[len("models/"):]
    if "/" in model:
        return model
    aliases = {
        "pro": "deepseek/deepseek-v4-pro",
        "flash": "deepseek/deepseek-v4-flash",
        "deepseek-pro": "deepseek/deepseek-v4-pro",
        "deepseek-flash": "deepseek/deepseek-v4-flash",
        "deepseek-v4-pro": "deepseek/deepseek-v4-pro",
        "deepseek-v4-flash": "deepseek/deepseek-v4-flash",
        "v4-pro": "deepseek/deepseek-v4-pro",
        "v4-flash": "deepseek/deepseek-v4-flash",
        "helium": "gemini/gemini-helium",
        "neon": "gemini/gemini-4-neon",
        "gemini-helium": "gemini/gemini-helium",
        "gemini-4-helium": "gemini/gemini-helium",
        "gemini-4-hydrogen": "gemini/gemini-4-hydrogen",
        "gemini-4-neon": "gemini/gemini-4-neon",
        "gemini-2.5-flash-lite": "gemini/gemini-2.5-flash-lite",
        "gemini-2.5-flash": "gemini/gemini-2.5-flash",
        "gemini-3-flash-preview": "gemini/gemini-3-flash-preview",
    }
    return aliases.get(model, model)


def get_model_pricing(model: str) -> dict | None:
    """查找模型定价表（先 DeepSeek/Command Code，再 Gemini）。"""
    key = normalize_model_id(model or "")
    return MODEL_PRICING.get(key) or GEMINI_MODEL_PRICING.get(key)

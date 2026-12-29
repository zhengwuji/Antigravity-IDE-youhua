"""Model pricing table (USD per 1M tokens), session savings estimator, and token ratio calibration."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

# Conservative reference pricing in USD per 1M tokens. Users can override via pricing.json.
DEFAULT_MODEL_PRICING: dict[str, dict[str, float]] = {
    "gemini-2.5-pro": {"input": 1.25, "cache_read": 0.3125, "cache_write": 1.25, "output": 10.00},
    "gemini-2.5-flash": {"input": 0.30, "cache_read": 0.075, "cache_write": 0.30, "output": 2.50},
    "gemini-2.5-flash-lite": {"input": 0.10, "cache_read": 0.025, "cache_write": 0.10, "output": 0.40},
    "claude-opus": {"input": 15.00, "cache_read": 1.50, "cache_write": 18.75, "output": 75.00},
    "claude-sonnet": {"input": 3.00, "cache_read": 0.30, "cache_write": 3.75, "output": 15.00},
    "gpt-5": {"input": 1.25, "cache_read": 0.125, "cache_write": 1.25, "output": 10.00},
    "gpt-4o": {"input": 2.50, "cache_read": 1.25, "cache_write": 2.50, "output": 10.00},
    "default": {"input": 1.25, "cache_read": 0.25, "cache_write": 1.25, "output": 5.00},
}

_MODEL_ALIAS_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"opus", re.I), "claude-opus"),
    (re.compile(r"sonnet|claude", re.I), "claude-sonnet"),
    (re.compile(r"flash[-_ ]?lite", re.I), "gemini-2.5-flash-lite"),
    (re.compile(r"flash", re.I), "gemini-2.5-flash"),
    (re.compile(r"gemini|neon|carbon|helium|hydrogen|orchestrator|pro", re.I), "gemini-2.5-pro"),
    (re.compile(r"gpt[-_ ]?5|o3|o4", re.I), "gpt-5"),
    (re.compile(r"gpt[-_ ]?4", re.I), "gpt-4o"),
]


def load_pricing_table(custom_path: str | Path | None = None) -> dict[str, dict[str, float]]:
    """Merge default pricing with an optional user `pricing.json` override file."""
    table = {k: dict(v) for k, v in DEFAULT_MODEL_PRICING.items()}
    if custom_path is None:
        return table
    p = Path(custom_path)
    if not p.exists():
        return table
    try:
        raw = json.loads(p.read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            for k, v in raw.items():
                if not isinstance(v, dict):
                    continue
                base = dict(table.get(k, table["default"]))
                for fld in ("input", "cache_read", "cache_write", "output"):
                    if fld in v:
                        try:
                            val = float(v[fld])
                            if val >= 0:
                                base[fld] = val
                        except (TypeError, ValueError):
                            pass
                table[str(k).lower()] = base
    except (OSError, json.JSONDecodeError):
        pass
    return table


def resolve_model_pricing(
    model_name: str | None,
    *,
    pricing_table: dict[str, dict[str, float]] | None = None,
) -> dict[str, Any]:
    """Match a model name to its pricing entry and disclose whether it is an exact/alias/fallback match."""
    tbl = pricing_table or DEFAULT_MODEL_PRICING
    raw = str(model_name or "").strip().lower()
    if raw and raw in tbl:
        return {"model_key": raw, "estimated": False, "rates": dict(tbl[raw])}
    for key in sorted(tbl.keys(), key=len, reverse=True):
        if key != "default" and raw and key in raw:
            return {"model_key": key, "estimated": False, "rates": dict(tbl[key])}
    for pat, key in _MODEL_ALIAS_PATTERNS:
        if raw and pat.search(raw) and key in tbl:
            return {"model_key": key, "estimated": True, "rates": dict(tbl[key])}
    return {"model_key": "default", "estimated": True, "rates": dict(tbl.get("default", DEFAULT_MODEL_PRICING["default"]))}


def parse_billable_usage_step(
    step: dict[str, Any],
    *,
    fallback_model: str = "",
) -> dict[str, Any] | None:
    """Single authoritative parser for ONE transcript step (streaming-friendly).

    Returns a normalized billable usage event for `PLANNER_RESPONSE` steps with any non-zero
    token count (including output-only and cache-write steps), or `None` otherwise.
    Model fallback order inside a step: `step.model` -> `fallback_model` -> `""` (mapped to
    `"default"` with `estimated_pricing=True` inside `compute_events_cost`).
    """
    if not isinstance(step, dict):
        return None
    if str(step.get("type") or "") != "PLANNER_RESPONSE":
        return None
    inp = max(0, int(step.get("input_tokens") or step.get("inputTokens") or 0))
    cac = max(0, int(step.get("cache_read_tokens") or step.get("cacheReadTokens") or 0))
    cwr = max(0, int(step.get("cache_write_tokens") or step.get("cacheWriteTokens") or 0))
    out = max(0, int(step.get("output_tokens") or step.get("outputTokens") or 0))
    if inp == 0 and cac == 0 and cwr == 0 and out == 0:
        return None
    raw_model = str(step.get("model") or "").strip()
    fb_model = str(fallback_model or "").strip()
    model = raw_model if (raw_model and raw_model.lower() != "auto") else (fb_model if fb_model.lower() != "auto" else "")
    return {
        "model": model,
        "input_tokens": inp,
        "cached_tokens": cac,
        "cache_write_tokens": cwr,
        "output_tokens": out,
    }


def extract_billable_usage_events(
    steps: list[dict[str, Any]],
    *,
    fallback_model: str = "",
) -> tuple[list[dict[str, Any]], int]:
    """Single authoritative batch parser built on `parse_billable_usage_step`."""
    events: list[dict[str, Any]] = []
    checkpoint_excluded = 0
    for st in steps or []:
        if not isinstance(st, dict):
            continue
        if str(st.get("type") or "") == "CHECKPOINT":
            checkpoint_excluded += 1
            continue
        ev = parse_billable_usage_step(st, fallback_model=fallback_model)
        if ev is not None:
            events.append(ev)
    return events, checkpoint_excluded


def compute_events_cost(
    events: list[dict[str, Any]],
    *,
    model_override: str | None = None,
    fallback_model: str | None = None,
    guard_saved_tokens: int = 0,
    pricing_table: dict[str, dict[str, float]] | None = None,
    checkpoint_steps_excluded: int = 0,
) -> dict[str, Any]:
    """Compute exact per-step USD spend & cache savings, summing raw floats before final rounding.

    Unified model fallback order:
      1. `model_override` (explicit caller/CLI override)
      2. step-level `event["model"]` (when non-empty and not `"auto"`)
      3. `fallback_model` (registered session model when available and not `"auto"`)
      4. `"default"` (explicitly marked `estimated_pricing=True`)
    """
    m = 1_000_000.0
    total_inp = 0
    total_cac = 0
    total_cwr = 0
    total_out = 0
    actual_sum = 0.0
    cache_saved_sum = 0.0
    by_model: dict[str, dict[str, Any]] = {}
    any_estimated = False
    weighted_input_rate_num = 0.0
    weighted_input_rate_den = 0

    override = str(model_override or "").strip() or None
    fb_mod = str(fallback_model or "").strip()
    if fb_mod.lower() == "auto":
        fb_mod = ""
    for ev in events or []:
        inp = max(0, int(ev.get("input_tokens") or 0))
        cac = max(0, int(ev.get("cached_tokens") or 0))
        cwr = max(0, int(ev.get("cache_write_tokens") or 0))
        out = max(0, int(ev.get("output_tokens") or 0))
        ev_mod = str(ev.get("model") or "").strip()
        if ev_mod.lower() == "auto":
            ev_mod = ""
        step_model = override or ev_mod or fb_mod
        resolved = resolve_model_pricing(step_model, pricing_table=pricing_table)
        r = resolved["rates"]
        mk = resolved["model_key"]
        if resolved["estimated"]:
            any_estimated = True

        ev_actual = (inp / m) * r["input"] + (cac / m) * r["cache_read"] + (cwr / m) * r["cache_write"] + (out / m) * r["output"]
        ev_cache_saved = max(0.0, (cac / m) * (r["input"] - r["cache_read"]))

        total_inp += inp
        total_cac += cac
        total_cwr += cwr
        total_out += out
        actual_sum += ev_actual
        cache_saved_sum += ev_cache_saved
        step_in_weight = inp + cac + out
        weighted_input_rate_num += r["input"] * step_in_weight
        weighted_input_rate_den += step_in_weight

        bucket = by_model.setdefault(mk, {
            "model_key": mk,
            "estimated_pricing": bool(resolved["estimated"]),
            "rates_per_1m": dict(r),
            "steps": 0,
            "input": 0,
            "cached": 0,
            "cache_write": 0,
            "output": 0,
            "actual_usd": 0.0,
            "cache_saved_usd": 0.0,
        })
        bucket["steps"] += 1
        bucket["input"] += inp
        bucket["cached"] += cac
        bucket["cache_write"] += cwr
        bucket["output"] += out
        bucket["actual_usd"] += ev_actual
        bucket["cache_saved_usd"] += ev_cache_saved

    # Round per-model breakdown values cleanly
    by_model_out: dict[str, dict[str, Any]] = {}
    for mk, b in sorted(by_model.items()):
        by_model_out[mk] = {
            **b,
            "actual_usd": round(b["actual_usd"], 6),
            "cache_saved_usd": round(b["cache_saved_usd"], 6),
        }

    saved_tok = max(0, int(guard_saved_tokens or 0))
    if len(by_model_out) == 1:
        sole_key = next(iter(by_model_out.keys()))
        model_key = sole_key
        rates_out = dict(by_model_out[sole_key]["rates_per_1m"])
        eff_input_rate = rates_out["input"]
    elif len(by_model_out) > 1:
        model_key = "mixed"
        rates_out = {}
        eff_input_rate = (weighted_input_rate_num / weighted_input_rate_den) if weighted_input_rate_den > 0 else DEFAULT_MODEL_PRICING["default"]["input"]
    else:
        resolved = resolve_model_pricing(override, pricing_table=pricing_table)
        model_key = resolved["model_key"]
        any_estimated = bool(resolved["estimated"])
        rates_out = dict(resolved["rates"])
        eff_input_rate = rates_out["input"]

    compress_saved_sum = (saved_tok / m) * eff_input_rate
    return {
        "model_key": model_key,
        "estimated_pricing": any_estimated,
        "rates_per_1m": rates_out,
        "tokens": {
            "input": total_inp,
            "cached": total_cac,
            "cache_write": total_cwr,
            "output": total_out,
            "total": total_inp + total_cac + total_cwr + total_out,
            "guard_saved": saved_tok,
        },
        "by_model": by_model_out,
        "checkpoint_steps_excluded": int(checkpoint_steps_excluded or 0),
        "basis": "telemetry × configured rates; savings are hypothetical, not billed amounts",
        "actual_usd": round(actual_sum, 6),
        "cache_saved_usd": round(cache_saved_sum, 6),
        "compress_saved_usd": round(compress_saved_sum, 6),
        "total_saved_usd": round(cache_saved_sum + compress_saved_sum, 6),
        "without_opt_usd": round(actual_sum + cache_saved_sum + compress_saved_sum, 6),
    }


def estimate_usage_cost(
    *,
    input_tokens: int = 0,
    cached_tokens: int = 0,
    output_tokens: int = 0,
    cache_write_tokens: int = 0,
    guard_saved_tokens: int = 0,
    model_name: str | None = None,
    pricing_table: dict[str, dict[str, float]] | None = None,
) -> dict[str, Any]:
    """Compute actual spend, cache savings, and guard/compression savings in USD."""
    resolved = resolve_model_pricing(model_name, pricing_table=pricing_table)
    r = resolved["rates"]
    inp = max(0, int(input_tokens or 0))
    cac = max(0, int(cached_tokens or 0))
    out = max(0, int(output_tokens or 0))
    cwr = max(0, int(cache_write_tokens or 0))
    saved_tok = max(0, int(guard_saved_tokens or 0))

    m = 1_000_000.0
    cost_input = (inp / m) * r["input"]
    cost_cache_read = (cac / m) * r["cache_read"]
    cost_cache_write = (cwr / m) * r["cache_write"]
    cost_output = (out / m) * r["output"]
    total_actual = cost_input + cost_cache_read + cost_cache_write + cost_output

    # Savings from cache hits compared to paying full input price
    cache_saved_usd = max(0.0, (cac / m) * (r["input"] - r["cache_read"]))
    # Estimated savings from avoided input tokens (guard/CLI/skeleton/LSM)
    compress_saved_usd = (saved_tok / m) * r["input"]

    return {
        "model_key": resolved["model_key"],
        "estimated_pricing": bool(resolved["estimated"]),
        "rates_per_1m": r,
        "tokens": {
            "input": inp,
            "cached": cac,
            "cache_write": cwr,
            "output": out,
            "guard_saved": saved_tok,
        },
        "basis": "estimated tokens × configured rates; savings are hypothetical, not billed amounts",
        "actual_usd": round(total_actual, 6),
        "cache_saved_usd": round(cache_saved_usd, 6),
        "compress_saved_usd": round(compress_saved_usd, 6),
        "total_saved_usd": round(cache_saved_usd + compress_saved_usd, 6),
        "without_opt_usd": round(total_actual + cache_saved_usd + compress_saved_usd, 6),
    }


def calibrate_token_ratio(
    samples: list[tuple[int, int]] | list[dict[str, int]],
    *,
    min_samples: int = 3,
    min_scale: float = 0.6,
    max_scale: float = 1.8,
) -> dict[str, Any]:
    """Compute a clamped multiplicative scale factor from `(estimated_tokens, actual_tokens)` pairs.

    Uses the median ratio to resist outliers from tool screenshots or system prompt bursts.
    """
    ratios: list[float] = []
    for item in samples or []:
        if isinstance(item, dict):
            est = float(item.get("estimated") or 0)
            act = float(item.get("actual") or 0)
        elif isinstance(item, (tuple, list)) and len(item) >= 2:
            est = float(item[0] or 0)
            act = float(item[1] or 0)
        else:
            continue
        if est >= 50 and act >= 50:
            ratios.append(act / est)

    if len(ratios) < max(1, int(min_samples)):
        return {
            "calibrated": False,
            "scale": 1.0,
            "sample_count": len(ratios),
            "raw_median": 1.0,
        }
    ratios.sort()
    mid = len(ratios) // 2
    med = ratios[mid] if len(ratios) % 2 == 1 else (ratios[mid - 1] + ratios[mid]) / 2.0
    clamped = max(float(min_scale), min(float(max_scale), round(med, 4)))
    return {
        "calibrated": True,
        "scale": clamped,
        "sample_count": len(ratios),
        "raw_median": round(med, 4),
    }


def format_cost_report_markdown(report: dict[str, Any], version: str = "4.4.1") -> str:
    """Format a compact CLI/Markdown cost & savings report."""
    tok = report.get("tokens") or {}
    inp = int(tok.get("input") or 0)
    cac = int(tok.get("cached") or 0)
    out = int(tok.get("output") or 0)
    ckpt_excl = int(report.get("checkpoint_steps_excluded") or 0)
    lines = [
        f"=== Billion Context Studio v{version} Cost & Savings Estimate (USD) ===",
        f"Pricing Profile : {report.get('model_key')} ({'estimated/alias' if report.get('estimated_pricing') else 'exact'})",
        f"Tokens          : input={inp:,} | cached={cac:,} | output={out:,} | total={inp + cac + out:,}",
        f"Checkpoints Excl: {ckpt_excl} (excluded from regular turn billing)",
        f"Basis: {report.get('basis', 'estimated')}",
        f"Estimated Spend : ${report.get('actual_usd', 0.0):.6f}",
        f"Cache Saved     : ${report.get('cache_saved_usd', 0.0):.6f}",
        f"Compress Saved  : ${report.get('compress_saved_usd', 0.0):.6f}",
        f"Total Saved     : ${report.get('total_saved_usd', 0.0):.6f} (vs ${report.get('without_opt_usd', 0.0):.6f} unoptimized)",
    ]
    by_m = report.get("by_model") or {}
    if len(by_m) > 1:
        lines.append("By Model:")
        for mk, b in sorted(by_m.items()):
            lines.append(
                f"  - {mk}: steps={b.get('steps', 0)} in={b.get('input', 0):,} cac={b.get('cached', 0):,} "
                f"out={b.get('output', 0):,} actual=${b.get('actual_usd', 0.0):.6f}"
            )
    return "\n".join(lines)

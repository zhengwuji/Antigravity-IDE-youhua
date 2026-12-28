"""Optional hybrid LLM semantic distillation for T2->T3 Epoch promotion.

Disabled by default (zero LLM cost). When explicitly enabled via settings/env, calls an
OpenAI-compatible Chat Completions endpoint (e.g. local Ollama or user-supplied API)
with strict timeout, response validation, and guaranteed fallback to zero-LLM extraction.
"""

from __future__ import annotations

import json
import os
import urllib.error
import urllib.request
from typing import Any, Callable

TransportFn = Callable[[str, dict[str, str], dict[str, Any], float], dict[str, Any]]


def _default_config(settings: dict[str, Any] | None = None) -> dict[str, Any]:
    s = settings or {}
    enabled = bool(s.get("llm_distill_enabled")) or os.environ.get("ACP_LLM_DISTILL_ENABLED") == "1"
    endpoint = str(
        s.get("llm_distill_endpoint")
        or os.environ.get("ACP_LLM_DISTILL_ENDPOINT")
        or "http://127.0.0.1:11434/v1/chat/completions"
    ).strip()
    model = str(s.get("llm_distill_model") or os.environ.get("ACP_LLM_DISTILL_MODEL") or "qwen2.5:7b").strip()
    api_key = str(os.environ.get("ACP_LLM_DISTILL_API_KEY") or "").strip()
    timeout = float(s.get("llm_distill_timeout_sec") or os.environ.get("ACP_LLM_DISTILL_TIMEOUT_SEC") or 8.0)
    timeout = max(1.0, min(30.0, timeout))
    return {
        "enabled": enabled,
        "endpoint": endpoint,
        "model": model,
        "api_key": api_key,
        "timeout": timeout,
    }


def _http_post_json(url: str, headers: dict[str, str], payload: dict[str, Any], timeout: float) -> dict[str, Any]:
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(url, data=data, headers=headers, method="POST")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read().decode("utf-8", errors="replace")
    parsed = json.loads(raw)
    if not isinstance(parsed, dict):
        raise ValueError("LLM response JSON is not an object")
    return parsed


def _build_prompt(blocks: list[dict[str, Any]], max_chars: int = 1200) -> str:
    parts: list[str] = []
    for b in blocks:
        parts.append(
            f"[{b.get('block_id', '')}|{b.get('range_ref', '')}] {b.get('title', '')}\n"
            f"Summary: {str(b.get('summary') or '')[:450]}\n"
            f"Decisions: {', '.join(str(x) for x in (b.get('decisions') or [])[:5])}"
        )
    joined = "\n---\n".join(parts)
    return (
        "Compress the following completed engineering milestones into ONE factual concise summary "
        f"(<= {max_chars} chars). Preserve exact file names, decisions, unresolved failures, and numbers. "
        "Do NOT invent facts. Return plain text only.\n\n" + joined
    )


def maybe_distill_epoch_llm(
    blocks: list[dict[str, Any]],
    *,
    fallback_summary: str,
    settings: dict[str, Any] | None = None,
    max_chars: int = 1200,
    transport: TransportFn | None = None,
) -> dict[str, Any]:
    """Attempt semantic T2->T3 distillation when enabled; always return a safe summary + metadata."""
    cfg = _default_config(settings)
    if not cfg["enabled"]:
        return {
            "used_llm": False,
            "summary": fallback_summary,
            "reason": "disabled",
            "model": "",
        }
    if not blocks or not cfg["endpoint"]:
        return {
            "used_llm": False,
            "summary": fallback_summary,
            "reason": "empty_input_or_endpoint",
            "model": cfg["model"],
        }
    if not (cfg["endpoint"].startswith("http://") or cfg["endpoint"].startswith("https://")):
        return {
            "used_llm": False,
            "summary": fallback_summary,
            "reason": "invalid_endpoint_scheme",
            "model": cfg["model"],
        }

    headers = {"Content-Type": "application/json"}
    if cfg["api_key"]:
        headers["Authorization"] = f"Bearer {cfg['api_key']}"
    payload = {
        "model": cfg["model"],
        "temperature": 0.1,
        "max_tokens": max(128, min(1024, max_chars // 2)),
        "messages": [
            {"role": "system", "content": "You are a precise technical memory compressor."},
            {"role": "user", "content": _build_prompt(blocks, max_chars=max_chars)},
        ],
    }
    sender = transport or _http_post_json
    try:
        resp = sender(cfg["endpoint"], headers, payload, cfg["timeout"])
        choices = resp.get("choices") or []
        content = ""
        if choices and isinstance(choices[0], dict):
            msg = choices[0].get("message") or {}
            content = str(msg.get("content") or "").strip()
        # Basic anti-truncation & anti-empty validation
        if len(content) < 20:
            return {
                "used_llm": False,
                "summary": fallback_summary,
                "reason": "llm_empty_or_too_short",
                "model": cfg["model"],
            }
        trimmed = content[:max_chars].strip()
        return {
            "used_llm": True,
            "summary": trimmed,
            "reason": "ok",
            "model": cfg["model"],
        }
    except (urllib.error.URLError, TimeoutError, ValueError, json.JSONDecodeError, OSError) as exc:
        return {
            "used_llm": False,
            "summary": fallback_summary,
            "reason": f"fallback:{type(exc).__name__}",
            "model": cfg["model"],
        }

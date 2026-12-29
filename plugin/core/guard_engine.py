"""Fused KV-Cache, Quota Guard, Stall Watchdog, Session Rescue & Fast-Batch Engine (v3.0).

Clean-room Python 3.12 stdlib implementation fusing the core capabilities of
`zou172866/Antigravity-agy-dart` with `billion-context` ACP:
  1. Model-aware KV-Cache Warmth, Empirical TTL Countdown, 15-Turn Hit Trends,
     6-Category Cache-Bust Attribution, and Optional Auto-Keepalive (`agentapi`).
  2. 4-Tier File Read Quota Guard (45KB code / 128KB patch / 16KB noisy logs, 2-strike
     pass-through, compact symbol outliner, and unchanged file duplicate-read dedup).
  3. Secret Redaction, Sensitive-File Blocking (.env / private keys), and SSRF-safe URL fetch.
  4. Transparent CLI Output Trimming & Smart JSON Crusher (<= 8.8 KB UTF-8 safe cap).
  5. Stall/Crash Watchdog Leases, Loop Watch (edit-fail oscillation), & 1-Click Rescue Brief.
  6. Fast Batch Tools (`batch_search`, `read_slices`, `run_checks`) & FTS5 Vault
     (`ctx_index`, `ctx_execute`, `ctx_purge`).
"""

from __future__ import annotations

import concurrent.futures
import difflib
import fnmatch
import gzip
import hashlib
import ipaddress
import json
import os
import re
import shutil
import socket
import sqlite3
import subprocess
import sys
import time
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

MAX_INLINE_UTF8_BYTES = 8800  # Antigravity spills >10KB MCP/CLI outputs to temp files

DEFAULT_SETTINGS: dict[str, Any] = {
    "read_preset": "extreme-12k",       # host-45k | fast-32k | balanced-16k | extreme-12k | strict-8k | off
    "cli_noise_filter": True,           # Trim noisy test/git/build/script outputs to <=2.4KB (extreme) / <=6KB & archive full log
    "dedup_reads": True,                # Warn/dedup repeated full or ranged reads of unchanged files
    "diff_read": True,                  # Small complete diffs only. Retry to force a full read.
    "protect_secrets": True,            # Block .env/private keys & redact API tokens
    "zero_prefix_alerts": True,         # Emit UI-only PreInvocation alerts (systemMessage="") to protect KV-cache
    "model_compress_nudge": True,       # Nudge model on RECOMMEND/URGENT unfolded ACP ranges
    "keepalive_mode": "auto",           # off | auto | 4m | 9m | 15m | 55m
    "keepalive_max_pings": 1,           # Max automatic keepalive pings per idle window (1..10)
    "keepalive_orchestrator_target": "planner",  # planner (follow 4n/frontier) | shortest (follow shortest TTL)
    "auto_compress": True,              # Auto real-time tool-gate compression + zero-LLM T1->T2->T3 LSM folding
    "auto_compact": True,               # Auto seal LSM + checkpoint on idle threshold breach for lossless /compact
    "auto_compact_dispatch": True,      # Safe UIA direct-focus idle /compact dispatch (never sends Ctrl+L; preserves chat sidebar state)
    "extreme_auto_compress": True,      # Extreme closed-loop mode: adaptive budget (or custom) + 18-lang skeleton guard (12KB + burst) + 2.4KB CLI cap + pre-compact seal + auto Pins
    "auto_compact_threshold_pct": 80,   # Trigger % for pre-compact seal & alert (75 | 80 | 82 | 88)
    "auto_compact_idle_sec": 10,        # Idle wait seconds before dispatching auto `/compact` (8..120; auto-tightens to 8s at >=88%)
    "auto_handoff": True,
    "auto_new_session": True,
    "auto_extract_pins": True,          # Zero-LLM auto-extraction of explicit user constraints/invariants into persistent Pins
    "target_context_budget": 0,         # 0 = model physical window, or 100000 (100K small-window mode) / 200000 / 512000
    "collapse_auto_shrink": True,       # Auto-warn & early-seal LSM checkpoint when mid-turn KV collapse / error storm strikes
    "force_skeleton_paths": [],         # User-pinned paths/prefixes forced to 18-lang skeleton on first read
    "auto_lessons": True,               # Zero-LLM "fail -> fix -> exit 0" lesson capture into FTS5 vault
    "image_highwater_warn": True,       # Non-blocking UI warning when reading images above 150k tokens
}

READ_PRESET_LIMITS: dict[str, dict[str, int]] = {
    "host-45k": {"code": 46080, "patch": 131072, "noisy": 16384},
    "fast-32k": {"code": 32768, "patch": 98304, "noisy": 12288},
    "balanced-16k": {"code": 16384, "patch": 65536, "noisy": 8192},
    "extreme-12k": {"code": 12288, "patch": 49152, "noisy": 6144},
    "strict-8k": {"code": 8192, "patch": 32768, "noisy": 4096},
    "off": {"code": 100_000_000, "patch": 100_000_000, "noisy": 100_000_000},
}

TTL_TIERS_SEC: tuple[int, ...] = (300, 480, 900, 1800, 3600)

MODEL_CACHE_PROFILES: list[dict[str, Any]] = [
    {
        "id": "gemini-neon-60m",
        "pattern": re.compile(r"(?:\bneon\b|gemini[-_/\s]?4[-_/\s]?neon)", re.I),
        "window_tokens": 512_000,
        "ttl_sec": 3600,
        "discount": 0.90,
        "input_price_1m": 2.00,
        "write_mult": 1.0,
    },
    {
        "id": "gemini-flash-8m",
        "pattern": re.compile(r"flash", re.I),
        "window_tokens": 512_000,
        "ttl_sec": 480,
        "discount": 0.90,
        "input_price_1m": 0.30,
        "write_mult": 1.0,
    },
    {
        "id": "gemini-4-512k",
        "pattern": re.compile(r"(?:gemini[-_/\s]?4|carbon|argon|hydrogen)", re.I),
        "window_tokens": 512_000,
        "ttl_sec": 300,
        "discount": 0.90,
        "input_price_1m": 2.00,
        "write_mult": 1.0,
    },
    {
        "id": "claude-200k",
        "pattern": re.compile(r"claude", re.I),
        "window_tokens": 200_000,
        "ttl_sec": 300,
        "discount": 0.90,
        "input_price_1m": 3.00,
        "write_mult": 1.25,
    },
    {
        "id": "gpt-5",
        "pattern": re.compile(r"gpt[-_]?5|codex", re.I),
        "window_tokens": 256_000,
        "ttl_sec": 300,
        "discount": 0.90,
        "input_price_1m": 1.25,
        "write_mult": 1.0,
    },
    {
        "id": "deepseek-128k",
        "pattern": re.compile(r"deepseek|dsh", re.I),
        "window_tokens": 128_000,
        "ttl_sec": 300,
        "discount": 0.90,
        "input_price_1m": 0.28,
        "write_mult": 1.0,
    },
]


def normalize_model_ttl_key(model_name: str | None) -> str:
    """Normalize model ID into a family key so effort/tiered variants share learned KV-cache TTL.

    Examples:
      - `gemini-4-neon-xhigh` -> `gemini-4-neon`
      - `gemini-4-hydrogen-tiered-high` -> `gemini-4-hydrogen`
      - `claude-opus-5-5-medium` -> `claude-opus-5-5`
    """
    m = (model_name or "").strip().lower()
    if not m or m == "auto":
        return "auto"
    m = re.sub(
        r"(?:[-_](?:tiered|xhigh|xh|high|medium|med|low|minimal|thinking|fast|max|preview|latest))+$",
        "",
        m,
    )
    return m or "auto"


def classify_model_role(model_name: str | None) -> tuple[str, int]:
    """Classify a model's Orchestrator role (`planner` / `executor` / `general`) and frontier rank."""
    m = (model_name or "").strip().lower()
    if not m or m == "auto":
        return "general", 40
    if "neon" in m:
        return "planner", 95
    if any(k in m for k in ("opus", "sonnet", "claude")):
        if "haiku" in m:
            return "executor", 25
        return "planner", 88
    if any(k in m for k in ("carbon", "argon", "gpt-5", "codex", "gemini-2.5-pro", "gemini-3-pro")):
        return "planner", 82
    if any(k in m for k in ("o1", "o3", "o4")):
        return "planner", 78
    if "hydrogen" in m:
        return "executor", 30
    if any(k in m for k in ("flash", "lite", "mini", "nano", "haiku")):
        return "executor", 20
    return "general", 50


def is_subagent_transcript(steps: list[dict[str, Any]]) -> bool:
    """Return True if transcript belongs to a headless subagent/worker rather than an interactive user chat."""
    if not steps:
        return False
    has_user = any(str(s.get("type") or "") == "USER_INPUT" for s in steps)
    if has_user:
        return False
    # Subagents start with SYSTEM_MESSAGE carrying `[Message] timestamp=... sender=<parent_cid>`
    for s in steps[:5]:
        if str(s.get("type") or "") == "SYSTEM_MESSAGE":
            c = str(s.get("content") or "")
            if ("[Message] timestamp=" in c and "sender=" in c) or "subagent" in c.lower():
                return True
    return False


def calibrate_adaptive_ttl(
    base_ttl_sec: int,
    observed_warm_gaps: list[float],
    observed_cold_gaps: list[float],
    stored: dict[str, Any] | None = None,
) -> tuple[int, str, float, float]:
    """Two-sided per-model empirical TTL calibration (5m / 8m / 15m / 30m / 60m ladder).

    Warm cache hits raise the lower bound; pure idle cold busts (>=300s and >max_warm) tighten
    the upper bound. Contradictory/sub-5m cold misses (from prefix mutations or restarts) are ignored.
    Returns `(effective_ttl_sec, ttl_source, combined_max_warm, combined_min_cold)`.
    """
    prev_warm = float((stored or {}).get("max_warm_gap_sec") or 0.0)
    prev_cold_raw = float((stored or {}).get("min_cold_gap_sec") or 0.0)
    max_warm = max([prev_warm] + [float(g) for g in observed_warm_gaps]) if (observed_warm_gaps or prev_warm > 0) else 0.0

    # A true KV-cache TTL expiry is NEVER < 300s (5m minimum tier) and NEVER <= observed max_warm!
    min_valid_cold = max(300.0, max_warm * 1.05) if max_warm > 0 else 300.0
    cold_vals = [
        float(g)
        for g in ([prev_cold_raw] if prev_cold_raw >= min_valid_cold else []) + [float(x) for x in observed_cold_gaps]
        if g >= min_valid_cold
    ]
    min_cold = min(cold_vals) if cold_vals else 0.0

    eff = max(300, int(base_ttl_sec))
    source = "model_default"

    if max_warm > eff * 1.05:
        promoted = next((t for t in TTL_TIERS_SEC if t >= max_warm), None)
        eff = promoted if promoted is not None else min(7200, int(round(max_warm * 1.08)))
        source = "empirical_learned"

    if min_cold > 0 and min_cold < eff * 0.92 and (max_warm == 0.0 or min_cold > max_warm * 1.05):
        floor_safe = max(300.0, max_warm * 1.05) if max_warm > 0 else 300.0
        tightened = max(floor_safe, min_cold * 0.88)
        snapped = [t for t in TTL_TIERS_SEC if floor_safe <= t <= min_cold * 0.92]
        eff = int(snapped[-1]) if snapped else int(round(tightened))
        source = "empirical_tightened"
    elif stored and int(stored.get("warm_samples") or 0) + int(stored.get("cold_samples") or 0) > 0:
        stored_ttl = int(stored.get("learned_ttl_sec") or eff)
        # Never inherit a previously poisoned stored_ttl that contradicts base_ttl without valid cold proof
        if stored_ttl != base_ttl_sec and source == "model_default":
            if stored_ttl > base_ttl_sec or min_cold >= min_valid_cold:
                eff = max(300, min(7200, stored_ttl))
                source = "empirical_learned"

    return eff, source, max_warm, min_cold

SECRET_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"\bsk-[A-Za-z0-9_\-]{20,}\b"), "sk-[REDACTED]"),
    (re.compile(r"\bAIza[0-9A-Za-z_\-]{30,}\b"), "AIza[REDACTED]"),
    (re.compile(r"\bgh[pousr]_[A-Za-z0-9]{24,}\b"), "gh_[REDACTED]"),
    (re.compile(r"\bAKIA[0-9A-Z]{16}\b"), "AKIA[REDACTED]"),
    (re.compile(r"(?i)(Bearer\s+)[A-Za-z0-9\-._~+/]{24,}=*"), r"\1[REDACTED]"),
    (re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH |PRIVATE )?KEY-----[\s\S]*?-----END [^\n]+-----"), "[PRIVATE_KEY_REDACTED]"),
]

SENSITIVE_FILENAME_RE = re.compile(
    r"(?:^|/)(?:\.env(?:\.[A-Za-z0-9_.-]+)?|id_rsa|id_ed25519|.*\.pem|.*\.key|credentials\.json|\.npmrc|\.pypirc)$",
    re.I,
)
SAFE_ENV_TEMPLATE_RE = re.compile(r"\.env\.(?:example|sample|template|dist|schema)$", re.I)


def truncate_utf8_safe(text: str, max_bytes: int = MAX_INLINE_UTF8_BYTES, suffix: str = "\n... [8.8KB UTF-8 Guard Truncated]") -> str:
    """Truncate string cleanly to <= max_bytes UTF-8 without splitting multi-byte CJK/Emoji."""
    raw = text.encode("utf-8")
    if len(raw) <= max_bytes:
        return text
    sfx_bytes = suffix.encode("utf-8")
    budget = max(64, max_bytes - len(sfx_bytes))
    clipped = raw[:budget].decode("utf-8", errors="ignore")
    return clipped + suffix


def redact_secrets(text: str) -> str:
    if not text:
        return text
    out = text
    for pat, repl in SECRET_PATTERNS:
        out = pat.sub(repl, out)
    return out


def is_sensitive_file(file_path: str) -> bool:
    norm = file_path.replace("\\", "/").strip()
    if SAFE_ENV_TEMPLATE_RE.search(norm):
        return False
    return bool(SENSITIVE_FILENAME_RE.search(norm))


def resolve_model_cache_profile(model_name: str | None) -> dict[str, Any]:
    m = model_name or ""
    for prof in MODEL_CACHE_PROFILES:
        if prof["pattern"].search(m):
            return prof
    return {
        "id": "default-512k",
        "window_tokens": 512_000,
        "ttl_sec": 300,
        "discount": 0.90,
        "input_price_1m": 2.00,
        "write_mult": 1.0,
    }


def _parse_iso_epoch(raw: str | None) -> float | None:
    if not raw or not isinstance(raw, str):
        return None
    try:
        s = raw.strip()
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        return datetime.fromisoformat(s).timestamp()
    except ValueError:
        return None


def detect_host_daemon_versions(app_data_dir: Path | None = None) -> dict[str, Any]:
    """Read local Antigravity `daemon/hub_*.json` metadata to detect desktop `lsVersion`."""
    try:
        from core.acp_store import default_app_data_dir

        base_dir = Path(app_data_dir) if app_data_dir else default_app_data_dir()
    except Exception:
        base_dir = Path.home() / ".gemini" / "antigravity"
    daemon_dir = base_dir / "daemon"
    versions: list[str] = []
    hubs: list[dict[str, Any]] = []
    if daemon_dir.is_dir():
        for hub_file in sorted(daemon_dir.glob("hub_*.json"))[:16]:
            try:
                data = json.loads(hub_file.read_text(encoding="utf-8", errors="replace"))
            except Exception:
                continue
            if not isinstance(data, dict):
                continue
            ver = str(data.get("lsVersion") or data.get("version") or "").strip()
            if ver:
                versions.append(ver)
            hubs.append(
                {
                    "file": hub_file.name,
                    "ls_version": ver or None,
                    "pid": data.get("pid"),
                    "http_port": data.get("httpPort"),
                    "subclient_type": data.get("subclientType"),
                }
            )
    uniq_versions = sorted(set(versions))
    return {
        "daemon_dir": str(daemon_dir).replace("\\", "/"),
        "hub_count": len(hubs),
        "ls_versions": uniq_versions,
        "primary_ls_version": uniq_versions[-1] if uniq_versions else None,
        "hubs": hubs[:6],
    }


# ------------------------------------------------------------------
# Compact Code & Patch Outliner (Multi-language AST/Regex)
# ------------------------------------------------------------------

OUTLINE_PATTERNS: list[re.Pattern[str]] = [
    re.compile(r"^\s*(?:async\s+)?def\s+([A-Za-z_]\w*)\s*\(([^)]*)\)"),
    re.compile(r"^\s*class\s+([A-Za-z_]\w*)(?:\([^)]*\))?:"),
    re.compile(r"^\s*(?:export\s+)?(?:default\s+)?(?:async\s+)?function\s+([A-Za-z_$][\w$]*)\s*\("),
    re.compile(r"^\s*(?:export\s+)?(?:abstract\s+)?(?:class|interface|type|enum)\s+([A-Za-z_$][\w$]*)"),
    re.compile(r"^\s*(?:pub\s+)?(?:async\s+)?fn\s+([A-Za-z_]\w*)\s*[<(]"),
    re.compile(r"^\s*(?:pub\s+)?(?:struct|enum|trait|impl)\s+([A-Za-z_][\w<>]*)"),
    re.compile(r"^\s*func\s+(?:\([^)]+\)\s*)?([A-Za-z_]\w*)\s*\("),
    re.compile(r"^\s*#{1,4}\s+.+$"),
    re.compile(r"^(?:diff --git|---\s+a/|\+\+\+\s+b/|@@\s+-\d+)"),
]


from core.smart_compressor import (  # noqa: E402
    build_pagerank_repo_map,
    compress_code_skeleton,
    compress_semantic_cli,
    content_sha256,
    is_binary_media_file,
    smart_crush_json as _smart_crush_json_v2,
)


def extract_code_outline(file_path: str | Path, max_lines: int = 65) -> dict[str, Any]:
    return compress_code_skeleton(file_path, max_lines=max_lines)


def _build_read_guard_skeleton(file_path: str | Path, max_chars: int = 2400) -> tuple[str, int]:
    """Build a compact 18-language signatures-only skeleton via `agy_outliners` for Read Guard.

    Falls back gracefully to `extract_code_outline` for diffs, plain-text logs, or symbol-less files.
    Returns `(preview_text, total_lines)`.
    """
    p = Path(file_path)
    try:
        from core.agy_outliners import (
            build_skeleton_section,
            extract_symbols_from_lines,
            pack_outline_to_budget,
            pack_skeleton_to_budget,
        )
        from core.agy_utils import read_text_file

        read_res = read_text_file(p)
        content = str(read_res.get("content") or "") if isinstance(read_res, dict) else str(read_res)
        if content.startswith("\ufeff"):
            content = content[1:]
        lines = content.replace("\r\n", "\n").split("\n")
        total_lines = len(lines)
        symbols = extract_symbols_from_lines(p, lines)
        if symbols:
            sec = build_skeleton_section(p.name, p, lines, symbols)
            if sec.get("kind") == "skeleton":
                packed, _ = pack_skeleton_to_budget(sec["header"], sec["blocks"], max_chars, max_chars)
                if packed.strip():
                    return packed, total_lines
            elif sec.get("kind") == "outline":
                packed, _ = pack_outline_to_budget(sec["header"], sec["symbols"], max_chars, max_chars)
                if packed.strip():
                    return packed, total_lines
    except Exception:
        pass
    info = extract_code_outline(p, max_lines=45)
    preview = "\n".join(info["outline"][:35]) or "(no top-level symbols detected)"
    return preview, int(info.get("total_lines") or 0)


# ------------------------------------------------------------------
# Smart CLI Noise Trimmer & Reversible JSON Crusher
# ------------------------------------------------------------------

ANSI_ESCAPE_RE = re.compile(r"\x1B\[[0-?]*[ -/]*[@-~]")
PROGRESS_NOISE_RE = re.compile(
    r"(?:\b\d{1,3}(?:\.\d+)?%\s*[|█▓▒░=#\-]{2,}|"
    r"^\s*(?:Downloading|Installing|Fetched|Resolving|Unpacking|Compiling)\b.*(?:\.\.\.|ms|kB|MB)\s*$)",
    re.I,
)
ERROR_ANCHOR_RE = re.compile(
    r"(?:\b(?:FAIL|FAILED|ERROR|Exception|Traceback|AssertionError|SyntaxError|TypeError|ValueError|panic:|fatal:)\b"
    r"|^\s*File \".*\", line \d+)",
    re.I,
)

SAFE_FILTERABLE_CMD_RE = re.compile(
    r"^\s*(?:@'|@\"|\$)?.*?\b(?:"
    r"pytest|python3?\s+(?:-[a-zA-Z]|\S+\.py)|node\s+(?:-[a-zA-Z]|\S+\.[mc]?js)|"
    r"npm\s+(?:test|run\s+(?:test|build|lint|typecheck|check)|ls|list|outdated|audit)|"
    r"pnpm\s+(?:test|build|lint|ls|list)|yarn\s+(?:test|build|lint|list)|"
    r"vitest|jest|cargo\s+(?:test|check|build|clippy)|go\s+(?:test|build|vet)|"
    r"dotnet\s+(?:test|build)|mvn\s+(?:test|compile|package)|gradle\w*\s+(?:test|build|check)|"
    r"git\s+(?:diff|log|status|show|blame|grep)|"
    r"tsc\b|ruff\b|flake8\b|eslint\b|mypy\b|pylint\b|make\b|cmake\b|"
    r"rg\b|grep\b|findstr\b|Select-String\b|Get-ChildItem\b|Get-Content\b|"
    r"docker\s+(?:logs|ps|inspect|images)|kubectl\s+(?:get|describe|logs)|"
    r"pip\s+(?:list|freeze|check)|gh\s+(?:pr|issue|run)\s+(?:list|view|diff|checks)"
    r")",
    re.I | re.S,
)
BLOCKED_CLI_FILTER_RE = re.compile(
    r"(?:cli_filter\.py|\bbili\.(?:py|cmd)\b|\b(?:vim|nvim|nano|less|more|top|htop|ssh|scp|sftp|telnet|watch|tmux|screen)\b|"
    r"\btail\s+-f\b|\b(?:npm|pnpm|yarn)\s+(?:start|run\s+dev|dev)\b|\b(?:vite|next\s+dev|uvicorn|gunicorn|flask\s+run|streamlit\s+run)\b|"
    r"\bhttp\.server\b|\bStart-Process\b|\bRead-Host\b|\bnohup\b|\bPause\b|\bsudo\b|"
    r"\bdocker\s+(?:exec|run)\s+[^\n]*-[a-z]*i[a-z]*t|\bpython3?\s+-i\b)",
    re.I,
)


def is_safe_filterable_command(cmd: str) -> bool:
    """Decide whether a foreground command is safe to wrap with Base64-encoded `cli_filter.py`.

    Supports PowerShell pipelines (`|`), compound commands (`;`), `$vars`, quotes, and multi-line
    scripts via Base64 `-EncodedCommand` execution while strictly skipping interactive, daemon,
    watcher, and self-recursive commands.
    """
    stripped = (cmd or "").strip()
    if not stripped or len(stripped) > 3200:
        return False
    if BLOCKED_CLI_FILTER_RE.search(stripped):
        return False
    # Skip bare interactive REPL invocations (`python`, `node`) with no script/flag
    if re.fullmatch(r"(?:python3?|py|node)", stripped, re.I):
        return False
    return bool(SAFE_FILTERABLE_CMD_RE.search(stripped))


def smart_crush_json(raw_text: str, max_bytes: int = MAX_INLINE_UTF8_BYTES) -> tuple[str, bool]:
    """Reversibly summarize huge JSON arrays/objects with null-stripping & error preservation."""
    return _smart_crush_json_v2(raw_text, max_bytes=max_bytes)


def compress_cli_output(
    raw_text: str,
    exit_code: int = 0,
    max_bytes: int = MAX_INLINE_UTF8_BYTES,
    cmd: str = "",
) -> tuple[str, int]:
    """Command-semantic CLI compressor (git diff/status, pytest/unittest, linters, JSON, logs) <= 8.8 KB.

    Returns `(filtered_text, saved_bytes)`.
    """
    trimmed, saved, _strategy = compress_semantic_cli(
        raw_text,
        cmd=cmd,
        exit_code=exit_code,
        max_bytes=max_bytes,
        redact_fn=redact_secrets,
    )
    return trimmed, saved


# ------------------------------------------------------------------
# SSRF-Guarded URL Fetcher for `ctx_index`
# ------------------------------------------------------------------

def validate_public_url(url: str) -> str:
    parsed = urllib.parse.urlparse(url.strip())
    if parsed.scheme not in ("http", "https"):
        raise ValueError("Only http:// and https:// URLs are permitted.")
    host = parsed.hostname
    if not host:
        raise ValueError("Missing hostname in URL.")
    if host.lower() in ("localhost", "metadata.google.internal"):
        raise ValueError(f"Blocked loopback/metadata host: {host}")
    infos = socket.getaddrinfo(host, parsed.port or (443 if parsed.scheme == "https" else 80))
    for info in infos:
        ip_str = info[4][0]
        ip_obj = ipaddress.ip_address(ip_str)
        if (
            ip_obj.is_private
            or ip_obj.is_loopback
            or ip_obj.is_link_local
            or ip_obj.is_multicast
            or ip_obj.is_reserved
        ):
            raise ValueError(f"Blocked non-public IP address ({ip_str}) for SSRF protection.")
    return url.strip()


# ------------------------------------------------------------------
# KV-Cache Analyzer & Loop Watch
# ------------------------------------------------------------------

def analyze_kv_cache_and_loops(
    steps: list[dict[str, Any]],
    model_name: str | None,
    now_ts: float | None = None,
    stored_ttl: dict[str, Any] | None = None,
    stored_ttl_map: dict[str, dict[str, Any]] | None = None,
    orchestrator_target: str = "planner",
) -> dict[str, Any]:
    """Compute real KV-Cache warmth, per-model adaptive TTL countdown, Orchestrator multi-model
    detection (e.g. Planner 4n + Executor 4h), 15-turn trend, bust causes, & loop watch."""
    now = now_ts if now_ts is not None else time.time()
    ttl_map: dict[str, dict[str, Any]] = dict(stored_ttl_map or {})
    req_key = normalize_model_ttl_key(model_name)
    if stored_ttl and req_key != "auto" and req_key not in ttl_map:
        ttl_map[req_key] = stored_ttl

    turns: list[dict[str, Any]] = []
    bust_reasons: list[dict[str, Any]] = []
    per_model: dict[str, dict[str, Any]] = {}

    comp_buckets = {
        "file_reads": 0,
        "terminal": 0,
        "edits_and_tools": 0,
        "user_and_system": 0,
        "model_output": 0,
    }

    prev_prompt_tok = 0
    prev_model = ""
    prev_ts: float | None = None
    prev_measured_step_idx: int | None = None
    saw_compact = False
    had_error_since_last = False
    had_real_sys_msg_since_last = False
    had_settings_change_since_last = False
    error_events_total = 0
    error_timestamps: list[float] = []
    consecutive_error_streak = 0
    max_error_streak = 0
    recent_errors: list[dict[str, Any]] = []
    collapse_events: list[dict[str, Any]] = []
    wasted_uncached_tokens = 0
    # Current post-CHECKPOINT / post-`/compact` epoch counters so alerts & early-shrink
    # never replay stale pre-compact history right after compaction.
    epoch_collapse_events: list[dict[str, Any]] = []
    epoch_wasted_uncached_tokens = 0
    epoch_error_events_total = 0
    epoch_error_timestamps: list[float] = []
    epoch_max_error_streak = 0

    # Loop watch: detect *active* consecutive command failures paired with repeated edits
    # in a bounded recent window (reset on CHECKPOINT, /compact, or any passing command exit 0).
    cmd_exit_re = re.compile(r"^Command exited with code (-?\d+)\b", re.M)
    loop_turn_id = 0
    consecutive_failures: list[tuple[int, int]] = []  # (seq_idx, turn_id)
    edit_events: list[tuple[int, int, str]] = []  # (seq_idx, turn_id, path)
    last_cmd_exit_code: int | None = None
    seq_idx = -1

    def _mark_boundary_on_all_models() -> None:
        for st in per_model.values():
            st["had_boundary_since_last"] = True

    for s in steps:
        seq_idx += 1
        stype = str(s.get("type") or "")
        content = str(s.get("content") or "")
        est = max(4, int(len(content) / 3.6))

        if stype == "CHECKPOINT":
            # Compaction resets active window composition, epoch counters, and loop-watch history
            saw_compact = True
            consecutive_failures.clear()
            edit_events.clear()
            last_cmd_exit_code = None
            prev_prompt_tok = 0
            prev_measured_step_idx = None
            had_error_since_last = False
            had_real_sys_msg_since_last = False
            had_settings_change_since_last = False
            consecutive_error_streak = 0
            epoch_collapse_events.clear()
            epoch_wasted_uncached_tokens = 0
            epoch_error_events_total = 0
            epoch_error_timestamps.clear()
            epoch_max_error_streak = 0
            _mark_boundary_on_all_models()
            for st in per_model.values():
                st["turns_in_epoch"] = 0
                st["max_prompt_in_epoch"] = 0
            comp_buckets = {
                "file_reads": 0,
                "terminal": 0,
                "edits_and_tools": 0,
                "user_and_system": est,
                "model_output": 0,
            }
            continue

        if stype == "USER_INPUT":
            if "/compact" in content:
                saw_compact = True
                consecutive_failures.clear()
                edit_events.clear()
                last_cmd_exit_code = None
                consecutive_error_streak = 0
                epoch_collapse_events.clear()
                epoch_wasted_uncached_tokens = 0
                epoch_error_events_total = 0
                epoch_error_timestamps.clear()
                epoch_max_error_streak = 0
                _mark_boundary_on_all_models()
            else:
                loop_turn_id += 1
            if "<USER_SETTINGS_CHANGE>" in content:
                _mark_boundary_on_all_models()
                had_settings_change_since_last = True

        if stype == "SYSTEM_MESSAGE":
            if content.strip():
                had_real_sys_msg_since_last = True
            if any(
                marker in content
                for marker in ("server restart", "<acp-session", "<acp-memory-rehydration", "SessionStart")
            ):
                _mark_boundary_on_all_models()

        if stype == "ERROR_MESSAGE":
            error_events_total += 1
            epoch_error_events_total += 1
            consecutive_error_streak += 1
            max_error_streak = max(max_error_streak, consecutive_error_streak)
            epoch_max_error_streak = max(epoch_max_error_streak, consecutive_error_streak)
            had_error_since_last = True
            err_ts = _parse_iso_epoch(s.get("created_at"))
            if err_ts is not None:
                error_timestamps.append(err_ts)
                epoch_error_timestamps.append(err_ts)
            err_msg = str(s.get("error") or s.get("message") or content or "").strip()
            recent_errors.append(
                {
                    "step_index": s.get("step_index"),
                    "created_at": s.get("created_at"),
                    "message": err_msg[:160],
                }
            )
            if len(recent_errors) > 10:
                recent_errors = recent_errors[-10:]
            continue

        tcs = s.get("tool_calls") or []
        if isinstance(tcs, list):
            for tc in tcs:
                if not isinstance(tc, dict):
                    continue
                tn = str(tc.get("name") or "")
                args = tc.get("args") or {}
                if tn in ("read_file", "view_file"):
                    comp_buckets["file_reads"] += 250
                elif tn == "run_command":
                    comp_buckets["terminal"] += 250
                elif tn in ("edit_file", "write_file") and isinstance(args, dict):
                    p = str(args.get("Path") or args.get("TargetFile") or "").strip().strip('"').replace("\\", "/")
                    if p:
                        edit_events.append((seq_idx, loop_turn_id, p))
                    comp_buckets["edits_and_tools"] += 180
                elif tn.endswith("apply_edits") and isinstance(args, dict):
                    ed_list = args.get("edits")
                    if isinstance(ed_list, list):
                        for ed in ed_list:
                            if isinstance(ed, dict):
                                ep = str(ed.get("path") or "").strip().strip('"').replace("\\", "/")
                                if ep:
                                    edit_events.append((seq_idx, loop_turn_id, ep))
                    comp_buckets["edits_and_tools"] += 180
                else:
                    comp_buckets["edits_and_tools"] += 120

        if stype == "GENERIC":
            if "Showing lines " in content:
                comp_buckets["file_reads"] += est
            else:
                cmd_hdr = content.split("\nCommand output:", 1)[0][:512]
                m_exit = cmd_exit_re.search(cmd_hdr)
                if m_exit:
                    comp_buckets["terminal"] += est
                    exit_code = int(m_exit.group(1))
                    last_cmd_exit_code = exit_code
                    if exit_code == 0:
                        consecutive_failures.clear()
                    else:
                        consecutive_failures.append((seq_idx, loop_turn_id))
                elif "Command exited with code " in content[:200]:
                    comp_buckets["terminal"] += est
                else:
                    comp_buckets["edits_and_tools"] += est
        elif stype in ("USER_INPUT", "SYSTEM_MESSAGE"):
            comp_buckets["user_and_system"] += est

        in_tok = int(s.get("input_tokens") or 0)
        cache_tok = int(s.get("cache_read_tokens") or 0)
        out_tok = int(s.get("output_tokens") or 0)
        total_in = in_tok + cache_tok
        if total_in <= 0:
            continue

        consecutive_error_streak = 0
        comp_buckets["model_output"] += max(out_tok, est)
        ts = _parse_iso_epoch(s.get("created_at"))
        cur_model = str(s.get("model") or model_name or "")
        cur_key = normalize_model_ttl_key(cur_model)
        cur_prof = resolve_model_cache_profile(cur_model)
        cur_role, cur_rank = classify_model_role(cur_model)
        hit_ratio = round(cache_tok / max(1, total_in), 4)

        mst = per_model.get(cur_key)
        if mst is None:
            mst = {
                "model_key": cur_key,
                "last_model_raw": cur_model,
                "profile": cur_prof,
                "role": cur_role,
                "rank": cur_rank,
                "prev_ts": None,
                "last_ts": None,
                "prev_prompt_tok": 0,
                "last_prompt_tok": 0,
                "last_hit_ratio": 0.0,
                "turns_total": 0,
                "turns_in_epoch": 0,
                "max_prompt_in_epoch": 0,
                "total_cached": 0,
                "observed_warm_gaps": [],
                "observed_cold_gaps": [],
                "had_boundary_since_last": False,
            }
            per_model[cur_key] = mst

        mst["last_model_raw"] = cur_model
        # Measure gap against THIS SAME model family's own previous call (even across Orchestrator handoffs!)
        same_family_gap = (ts - mst["prev_ts"]) if (ts is not None and mst["prev_ts"] is not None) else None
        if same_family_gap is not None and hit_ratio >= 0.70 and 10 <= same_family_gap <= 7200:
            mst["observed_warm_gaps"].append(same_family_gap)

        # True cold-expiry observation for THIS model family:
        # Must be >=300s idle, true cold wipe (<12% hit), and free of restarts/compaction/settings mutations!
        if (
            mst["prev_prompt_tok"] >= 8000
            and hit_ratio < 0.12
            and not mst["had_boundary_since_last"]
            and not saw_compact
            and same_family_gap is not None
            and 300 <= same_family_gap <= 7200
        ):
            mst["observed_cold_gaps"].append(same_family_gap)

        # Bust attribution for UI diagnostics
        prev_key = normalize_model_ttl_key(prev_model) if prev_model else ""
        if prev_prompt_tok >= 8000 and hit_ratio < 0.35:
            gap_s = (ts - prev_ts) if (ts is not None and prev_ts is not None) else 0.0
            if saw_compact:
                cause = "slash_compact"
                label = "/compact 压缩重置前缀"
                saw_compact = False
            elif prev_key and cur_key and prev_key != cur_key:
                cause = "model_switch"
                label = f"模型切换 ({prev_model} → {cur_model})"
            elif gap_s >= 300 and hit_ratio < 0.12 and not mst["had_boundary_since_last"] and not had_real_sys_msg_since_last:
                cause = "ttl_expired"
                label = f"空闲超过缓存 TTL ({int(gap_s)}s)"
            elif (
                prev_key
                and cur_key
                and prev_key == cur_key
                and not saw_compact
                and not had_settings_change_since_last
                and not had_real_sys_msg_since_last
                and 0.0 <= gap_s <= 180.0
                and (cache_tok == 0 or hit_ratio < 0.05)
            ):
                cause = "mid_turn_cache_collapse"
                err_tag = "+错误重试" if had_error_since_last else ""
                label = f"同模型中途 KV 缓存掉零 ({int(round(gap_s))}s, {hit_ratio * 100:.0f}% 命中{err_tag})"
                wasted_tok = min(in_tok, prev_prompt_tok)
                wasted_uncached_tokens += wasted_tok
                epoch_wasted_uncached_tokens += wasted_tok
                ev_col = {
                    "step_index": s.get("step_index"),
                    "prev_step_index": prev_measured_step_idx,
                    "model": cur_model,
                    "gap_sec": round(gap_s, 1),
                    "uncached_tokens": in_tok,
                    "prev_prompt_tokens": prev_prompt_tok,
                    "wasted_tokens": wasted_tok,
                    "had_error_before": had_error_since_last,
                    "pure_no_sys_no_err": not had_error_since_last and not had_real_sys_msg_since_last,
                    "created_at": s.get("created_at"),
                }
                collapse_events.append(ev_col)
                epoch_collapse_events.append(ev_col)
            else:
                cause = "prefix_mutation"
                label = "工具/系统前缀变动导致重预填"
            bust_reasons.append(
                {
                    "step_index": s.get("step_index"),
                    "cause": cause,
                    "label": label,
                    "hit_percent": f"{hit_ratio * 100:.1f}%",
                    "prev_key": prev_key,
                    "cur_key": cur_key,
                }
            )
        elif saw_compact:
            saw_compact = False

        mst["prev_prompt_tok"] = total_in
        mst["last_prompt_tok"] = total_in
        mst["last_hit_ratio"] = hit_ratio
        mst["turns_total"] += 1
        mst["turns_in_epoch"] += 1
        mst["max_prompt_in_epoch"] = max(mst["max_prompt_in_epoch"], total_in)
        mst["total_cached"] += cache_tok
        mst["had_boundary_since_last"] = False
        had_error_since_last = False
        had_real_sys_msg_since_last = False
        had_settings_change_since_last = False
        prev_measured_step_idx = s.get("step_index")
        if ts is not None:
            mst["prev_ts"] = ts
            mst["last_ts"] = ts

        turns.append(
            {
                "step_index": s.get("step_index"),
                "model": cur_model,
                "model_key": cur_key,
                "input_tokens": in_tok,
                "cache_read_tokens": cache_tok,
                "total_prompt_tokens": total_in,
                "hit_ratio": hit_ratio,
                "hit_percent": round(hit_ratio * 100, 1),
            }
        )
        prev_prompt_tok = total_in
        prev_model = cur_model
        if ts is not None:
            prev_ts = ts

    # Calibrate EVERY observed model family independently so 4n (60m) and 4h (5m) NEVER cross-contaminate!
    def _eval_model_state(mk: str, mst: dict[str, Any]) -> dict[str, Any]:
        prof_m = mst["profile"]
        base_m = int(prof_m["ttl_sec"])
        st_row = ttl_map.get(mk)
        eff_ttl, ttl_src, max_w, min_c = calibrate_adaptive_ttl(
            base_m, mst["observed_warm_gaps"], mst["observed_cold_gaps"], stored=st_row
        )
        cool_win = max(75, min(240, int(eff_ttl * 0.08)))
        if mst["last_ts"] is not None and mst["last_prompt_tok"] >= 2000:
            el = max(0.0, now - mst["last_ts"])
            rem = max(0, int(round(eff_ttl - el)))
            if rem <= 0:
                wm = "COLD"
            elif rem <= cool_win:
                wm = "COOLING"
            elif mst["last_hit_ratio"] >= 0.75:
                wm = "HOT"
            else:
                wm = "WARM"
        else:
            rem = 0
            wm = "COLD"
        mm_i, ss_i = divmod(rem, 60)
        e_min = round(eff_ttl / 60.0, 1)
        return {
            "model_key": mk,
            "model_raw": mst["last_model_raw"],
            "role": mst["role"],
            "rank": mst["rank"],
            "profile": prof_m,
            "base_ttl_sec": base_m,
            "effective_ttl_sec": eff_ttl,
            "effective_ttl_label": f"{int(e_min)} 分钟" if e_min.is_integer() else f"{e_min:.1f} 分钟",
            "ttl_source": ttl_src,
            "observed_warm_count": len(mst["observed_warm_gaps"]),
            "observed_cold_count": len(mst["observed_cold_gaps"]),
            "max_warm_gap_sec": round(max_w, 1),
            "min_cold_gap_sec": round(min_c, 1),
            "ttl_remaining_sec": rem,
            "ttl_display": f"{mm_i:02d}:{ss_i:02d}" if rem > 0 else "已冷却",
            "warmth": wm,
            "last_ts": mst["last_ts"],
            "last_prompt_tok": mst["last_prompt_tok"],
            "turns_in_epoch": mst["turns_in_epoch"],
            "turns_total": mst["turns_total"],
            "max_prompt_in_epoch": mst["max_prompt_in_epoch"],
            "total_cached": mst["total_cached"],
        }

    evaluated_models: dict[str, dict[str, Any]] = {
        mk: _eval_model_state(mk, mst) for mk, mst in per_model.items() if mk != "auto"
    }

    # Detect Orchestrator / multi-model mode (Planner e.g. 4n + Executor e.g. 4h in the active epoch)
    epoch_models = [ev for ev in evaluated_models.values() if ev["turns_in_epoch"] > 0]
    if not epoch_models:
        epoch_models = list(evaluated_models.values())
    planners = [ev for ev in epoch_models if ev["role"] == "planner"]
    executors = [ev for ev in epoch_models if ev["role"] == "executor"]
    is_orchestrator = bool(
        (len(epoch_models) >= 2 and planners and executors)
        or "orchestrator" in (model_name or "").lower()
    )

    planner_ev: dict[str, Any] | None = None
    executor_ev: dict[str, Any] | None = None
    if is_orchestrator and epoch_models:
        planners_sorted = sorted(
            planners or epoch_models,
            key=lambda ev: (ev["rank"], ev["effective_ttl_sec"], ev["max_prompt_in_epoch"]),
            reverse=True,
        )
        planner_ev = planners_sorted[0]
        others = [ev for ev in epoch_models if ev["model_key"] != planner_ev["model_key"]]
        if others:
            executors_sorted = sorted(others, key=lambda ev: (ev["rank"], ev["effective_ttl_sec"]))
            executor_ev = executors_sorted[0]
        # Filter out benign Orchestrator planner <-> executor handoff "model_switch" noise from bust_events
        orch_pair = {planner_ev["model_key"], executor_ev["model_key"]} if executor_ev else {planner_ev["model_key"]}
        bust_reasons = [
            b for b in bust_reasons
            if not (b.get("cause") == "model_switch" and {b.get("prev_key"), b.get("cur_key")} <= orch_pair)
        ]

    # Select Primary KV-Cache & Auto-Keepalive Target:
    # In Orchestrator mode (e.g. 4n planner + 4h executor), default to `planner` (4n, 60m)
    # so keepalive does NOT fire every 4m according to the short-TTL 4h executor!
    primary_ev: dict[str, Any] | None = None
    ka_target_mode = orchestrator_target if orchestrator_target in ("planner", "shortest") else "planner"
    if is_orchestrator and planner_ev is not None:
        if ka_target_mode == "shortest":
            live_cands = [ev for ev in epoch_models if ev["warmth"] != "COLD"] or epoch_models
            primary_ev = min(live_cands, key=lambda ev: (ev["effective_ttl_sec"], ev["ttl_remaining_sec"]))
        else:
            primary_ev = planner_ev
    elif req_key in evaluated_models:
        primary_ev = evaluated_models[req_key]
    elif evaluated_models:
        # Pick the most recent active model in the epoch
        primary_ev = max(epoch_models, key=lambda ev: (ev["last_ts"] or 0.0, ev["turns_in_epoch"]))

    if primary_ev is not None:
        prof = primary_ev["profile"]
        target_model_key = primary_ev["model_key"]
        base_ttl_sec = primary_ev["base_ttl_sec"]
        effective_ttl_sec = primary_ev["effective_ttl_sec"]
        eff_ttl_label = primary_ev["effective_ttl_label"]
        ttl_source = primary_ev["ttl_source"]
        observed_warm_cnt = primary_ev["observed_warm_count"]
        observed_cold_cnt = primary_ev["observed_cold_count"]
        combined_max_warm = primary_ev["max_warm_gap_sec"]
        combined_min_cold = primary_ev["min_cold_gap_sec"]
        rem_sec = primary_ev["ttl_remaining_sec"]
        ttl_display = primary_ev["ttl_display"]
        warmth = primary_ev["warmth"]
    else:
        prof = resolve_model_cache_profile(model_name)
        target_model_key = req_key
        base_ttl_sec = int(prof["ttl_sec"])
        effective_ttl_sec, ttl_source, combined_max_warm, combined_min_cold = calibrate_adaptive_ttl(
            base_ttl_sec, [], [], stored=ttl_map.get(req_key)
        )
        e_min = round(effective_ttl_sec / 60.0, 1)
        eff_ttl_label = f"{int(e_min)} 分钟" if e_min.is_integer() else f"{e_min:.1f} 分钟"
        observed_warm_cnt = 0
        observed_cold_cnt = 0
        rem_sec = 0
        ttl_display = "已冷却"
        warmth = "COLD"

    # Compute total USD saved summing per-model pricing cleanly
    total_cached_tokens = sum(t["cache_read_tokens"] for t in turns)
    if evaluated_models:
        est_usd_saved = round(
            sum(
                (ev["total_cached"] / 1_000_000.0)
                * float(ev["profile"]["input_price_1m"])
                * float(ev["profile"]["discount"])
                for ev in evaluated_models.values()
            ),
            4,
        )
    else:
        est_usd_saved = round(
            (total_cached_tokens / 1_000_000.0) * float(prof["input_price_1m"]) * float(prof["discount"]),
            4,
        )

    recent_cutoff_seq = max(0, seq_idx - 40)
    recent_cutoff_turn = max(0, loop_turn_id - 1)
    active_failures = [f for f in consecutive_failures if f[0] >= recent_cutoff_seq and f[1] >= recent_cutoff_turn]
    recent_edit_counts: dict[str, int] = {}
    for es, et, ep in edit_events:
        if es >= recent_cutoff_seq and et >= recent_cutoff_turn:
            recent_edit_counts[ep] = recent_edit_counts.get(ep, 0) + 1
    hot_edit_files = [p for p, c in recent_edit_counts.items() if c >= 4]
    loop_detected = (
        len(active_failures) >= 3
        and len(hot_edit_files) >= 1
        and last_cmd_exit_code not in (None, 0)
    )

    # Strip internal keys from bust_events
    clean_busts = [
        {k: v for k, v in b.items() if k in ("step_index", "cause", "label", "hit_percent")}
        for b in bust_reasons[-5:]
    ]

    per_model_summary = [
        {
            "model_key": ev["model_key"],
            "model_raw": ev["model_raw"],
            "role": ev["role"],
            "effective_ttl_sec": ev["effective_ttl_sec"],
            "effective_ttl_label": ev["effective_ttl_label"],
            "ttl_source": ev["ttl_source"],
            "ttl_remaining_sec": ev["ttl_remaining_sec"],
            "ttl_display": ev["ttl_display"],
            "warmth": ev["warmth"],
            "turns_in_epoch": ev["turns_in_epoch"],
            "observed_warm_count": ev["observed_warm_count"],
            "observed_cold_count": ev["observed_cold_count"],
            "max_warm_gap_sec": ev["max_warm_gap_sec"],
            "min_cold_gap_sec": ev["min_cold_gap_sec"],
        }
        for ev in sorted(epoch_models, key=lambda x: (-x["rank"], -x["turns_in_epoch"]))
    ]

    orchestrator_info = {
        "is_orchestrator": is_orchestrator,
        "target_policy": ka_target_mode,
        "keepalive_model_key": target_model_key,
        "keepalive_model_raw": primary_ev["model_raw"] if primary_ev else (model_name or "auto"),
        "planner_model_key": planner_ev["model_key"] if planner_ev else None,
        "planner_model_raw": planner_ev["model_raw"] if planner_ev else None,
        "planner_ttl_label": planner_ev["effective_ttl_label"] if planner_ev else None,
        "executor_model_key": executor_ev["model_key"] if executor_ev else None,
        "executor_model_raw": executor_ev["model_raw"] if executor_ev else None,
        "executor_ttl_label": executor_ev["effective_ttl_label"] if executor_ev else None,
        "per_model_ttls": per_model_summary,
    }

    ref_err_ts = max(error_timestamps + ([prev_ts] if prev_ts is not None else [])) if (error_timestamps or prev_ts is not None) else now
    error_events_3h = sum(1 for t_err in error_timestamps if (ref_err_ts - t_err) <= 10800.0)
    epoch_error_events_3h = sum(1 for t_err in epoch_error_timestamps if (ref_err_ts - t_err) <= 10800.0)
    pure_collapse_cnt = sum(1 for c in collapse_events if c.get("pure_no_sys_no_err"))
    error_storm = bool(consecutive_error_streak >= 3 or max_error_streak >= 3 or error_events_3h >= 15)
    epoch_error_storm = bool(consecutive_error_streak >= 3 or epoch_max_error_streak >= 3 or epoch_error_events_3h >= 15)
    wasted_usd_est = round(
        (wasted_uncached_tokens / 1_000_000.0) * float(prof["input_price_1m"]) * float(prof["discount"]),
        4,
    )
    epoch_wasted_usd_est = round(
        (epoch_wasted_uncached_tokens / 1_000_000.0) * float(prof["input_price_1m"]) * float(prof["discount"]),
        4,
    )
    collapse_watch = {
        "mid_turn_collapse_count": len(collapse_events),
        "epoch_collapse_count": len(epoch_collapse_events),
        "pure_collapse_count": pure_collapse_cnt,
        "wasted_uncached_tokens": wasted_uncached_tokens,
        "epoch_wasted_uncached_tokens": epoch_wasted_uncached_tokens,
        "wasted_uncached_usd_est": wasted_usd_est,
        "epoch_wasted_uncached_usd_est": epoch_wasted_usd_est,
        "error_events_total": error_events_total,
        "epoch_error_events_total": epoch_error_events_total,
        "error_events_3h": error_events_3h,
        "consecutive_error_streak": consecutive_error_streak,
        "max_error_streak": max_error_streak,
        "error_retry_storm": error_storm,
        "epoch_error_retry_storm": epoch_error_storm,
        "collapse_detected": bool(len(epoch_collapse_events) >= 1 or epoch_error_storm),
        "severe_collapse_mode": bool(len(epoch_collapse_events) >= 2 or epoch_error_storm),
        "recent_collapses": epoch_collapse_events[-5:],
        "lifetime_recent_collapses": collapse_events[-5:],
        "recent_errors": recent_errors[-5:],
    }

    return {
        "profile_id": prof["id"],
        "model_ttl_key": target_model_key,
        "base_ttl_sec": base_ttl_sec,
        "effective_ttl_sec": effective_ttl_sec,
        "effective_ttl_label": eff_ttl_label,
        "ttl_source": ttl_source,
        "observed_warm_count": observed_warm_cnt,
        "observed_cold_count": observed_cold_cnt,
        "max_warm_gap_sec": round(combined_max_warm, 1),
        "min_cold_gap_sec": round(combined_min_cold, 1),
        "ttl_remaining_sec": rem_sec,
        "ttl_display": ttl_display,
        "warmth": warmth,
        "orchestrator": orchestrator_info,
        "total_cached_read_tokens": total_cached_tokens,
        "estimated_cache_usd_saved": est_usd_saved,
        "recent_15_turns": turns[-15:],
        "bust_events": clean_busts,
        "composition_tokens": comp_buckets,
        "loop_watch": {
            "oscillation_detected": loop_detected,
            "recent_command_failures": len(active_failures),
            "repeated_edit_files": hot_edit_files[:3],
        },
        "collapse_watch": collapse_watch,
    }


# ------------------------------------------------------------------
# Persistent Guard, Vault & Watchdog Manager (Attached to ACPStore DB)
# ------------------------------------------------------------------

class GuardEngine:
    """Extends ACPStore's SQLite database with agy-dart quota guards, FTS5 vault, & watchdog."""

    def __init__(self, store: Any) -> None:
        self.store = store
        self._init_tables()

    def _init_tables(self) -> None:
        with self.store._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS continuity_state (
                    key TEXT PRIMARY KEY, value_json TEXT NOT NULL, updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS plugin_settings (
                    key TEXT PRIMARY KEY,
                    value_json TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS file_reads (
                    conversation_id TEXT NOT NULL,
                    file_path TEXT NOT NULL,
                    mtime_ns INTEGER NOT NULL,
                    size_bytes INTEGER NOT NULL,
                    strike_count INTEGER DEFAULT 1,
                    last_read_at REAL NOT NULL,
                    content_sha256 TEXT DEFAULT '',
                    PRIMARY KEY (conversation_id, file_path)
                );

                CREATE TABLE IF NOT EXISTS cli_dedup_cache (
                    conversation_id TEXT NOT NULL,
                    content_hash TEXT NOT NULL,
                    cmd_preview TEXT DEFAULT '',
                    source_id TEXT DEFAULT '',
                    raw_bytes INTEGER DEFAULT 0,
                    exit_code INTEGER DEFAULT 0,
                    last_seen_at REAL NOT NULL,
                    PRIMARY KEY (conversation_id, content_hash)
                );

                CREATE TABLE IF NOT EXISTS guard_savings (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    conversation_id TEXT NOT NULL,
                    kind TEXT NOT NULL,
                    saved_bytes INTEGER NOT NULL,
                    saved_tokens INTEGER NOT NULL,
                    detail TEXT,
                    created_at TEXT NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_guard_savings_conv
                    ON guard_savings(conversation_id, kind);

                CREATE TABLE IF NOT EXISTS model_cache_ttl (
                    model_key TEXT PRIMARY KEY,
                    learned_ttl_sec INTEGER NOT NULL,
                    max_warm_gap_sec REAL DEFAULT 0,
                    min_cold_gap_sec REAL DEFAULT 0,
                    warm_samples INTEGER DEFAULT 0,
                    cold_samples INTEGER DEFAULT 0,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS watchdog_leases (
                    conversation_id TEXT PRIMARY KEY,
                    workspace_key TEXT DEFAULT '',
                    phase TEXT NOT NULL,
                    detail TEXT DEFAULT '',
                    modified_files TEXT DEFAULT '[]',
                    last_test_status TEXT DEFAULT '',
                    keepalive_mode TEXT DEFAULT 'inherit',
                    keepalive_count INTEGER DEFAULT 0,
                    last_keepalive_ts REAL DEFAULT 0,
                    updated_wall_ts REAL NOT NULL
                );

                CREATE TABLE IF NOT EXISTS vault_sources (
                    source_id TEXT PRIMARY KEY,
                    conversation_id TEXT DEFAULT '',
                    workspace_key TEXT DEFAULT '',
                    label TEXT NOT NULL,
                    origin TEXT NOT NULL,
                    content_hash TEXT NOT NULL,
                    total_bytes INTEGER DEFAULT 0,
                    chunk_count INTEGER DEFAULT 0,
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS vault_chunks (
                    chunk_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    source_id TEXT NOT NULL,
                    heading TEXT DEFAULT '',
                    body TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS file_snapshots (
                    conversation_id TEXT NOT NULL,
                    file_path TEXT NOT NULL,
                    mtime_ns INTEGER NOT NULL,
                    content_gzip BLOB NOT NULL,
                    updated_at REAL NOT NULL,
                    PRIMARY KEY (conversation_id, file_path)
                );

                CREATE TABLE IF NOT EXISTS watchdog_heartbeats (
                    worker_id TEXT PRIMARY KEY,
                    last_beat_ts REAL NOT NULL,
                    agentapi_available INTEGER DEFAULT 0,
                    stalled_count INTEGER DEFAULT 0,
                    detail TEXT DEFAULT ''
                );

                CREATE TABLE IF NOT EXISTS edit_wal (
                    wal_id TEXT PRIMARY KEY,
                    conversation_id TEXT DEFAULT '',
                    workspace_root TEXT NOT NULL,
                    files_json TEXT NOT NULL,
                    payload_gzip BLOB NOT NULL,
                    rolled_back INTEGER DEFAULT 0,
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS auto_lessons (
                    lesson_id TEXT PRIMARY KEY,
                    workspace_key TEXT DEFAULT '',
                    signature TEXT NOT NULL,
                    symptom TEXT NOT NULL,
                    fix_hint TEXT NOT NULL,
                    file_hint TEXT DEFAULT '',
                    hit_count INTEGER DEFAULT 1,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                """
            )
            # Safe additive column migrations for existing databases
            existing_cols = {
                str(r["name"])
                for r in conn.execute("PRAGMA table_info(watchdog_leases)").fetchall()
            }
            if "last_auto_compact_ts" not in existing_cols:
                conn.execute("ALTER TABLE watchdog_leases ADD COLUMN last_auto_compact_ts REAL DEFAULT 0")
            if "auto_compact_count" not in existing_cols:
                conn.execute("ALTER TABLE watchdog_leases ADD COLUMN auto_compact_count INTEGER DEFAULT 0")

            fr_cols = {
                str(r["name"])
                for r in conn.execute("PRAGMA table_info(file_reads)").fetchall()
            }
            if "content_sha256" not in fr_cols:
                conn.execute("ALTER TABLE file_reads ADD COLUMN content_sha256 TEXT DEFAULT ''")

            wal_cols = {
                str(r["name"])
                for r in conn.execute("PRAGMA table_info(edit_wal)").fetchall()
            }
            if "status" not in wal_cols:
                conn.execute("ALTER TABLE edit_wal ADD COLUMN status TEXT DEFAULT 'legacy'")
            if "items_json" not in wal_cols:
                conn.execute("ALTER TABLE edit_wal ADD COLUMN items_json TEXT DEFAULT ''")

            try:
                conn.execute(
                    """
                    CREATE VIRTUAL TABLE IF NOT EXISTS vault_fts USING fts5(
                        source_id UNINDEXED,
                        label,
                        heading,
                        body
                    )
                    """
                )
            except sqlite3.OperationalError:
                pass

            self._heal_model_cache_ttl_rows(conn)

    @staticmethod
    def _heal_model_cache_ttl_rows(conn: sqlite3.Connection) -> None:
        """Normalize legacy/split model keys (e.g. `-xhigh`, `-tiered`) and purge impossible
        `<300s` or `min_cold <= max_warm` cold-gap poisonings from earlier versions."""
        try:
            rows = conn.execute("SELECT * FROM model_cache_ttl").fetchall()
        except sqlite3.OperationalError:
            return
        if not rows:
            return
        merged: dict[str, dict[str, Any]] = {}
        needs_rewrite = False
        for r in rows:
            raw_key = str(r["model_key"] or "")
            norm_key = normalize_model_ttl_key(raw_key)
            if norm_key == "auto":
                needs_rewrite = True
                continue
            if norm_key != raw_key:
                needs_rewrite = True
            cur_warm = float(r["max_warm_gap_sec"] or 0.0)
            cur_cold = float(r["min_cold_gap_sec"] or 0.0)
            cur_w_cnt = int(r["warm_samples"] or 0)
            cur_c_cnt = int(r["cold_samples"] or 0)
            cur_ttl = int(r["learned_ttl_sec"] or 300)
            updated_at = str(r["updated_at"] or "")
            if norm_key not in merged:
                merged[norm_key] = {
                    "max_warm": cur_warm,
                    "min_cold": cur_cold,
                    "warm_samples": cur_w_cnt,
                    "cold_samples": cur_c_cnt,
                    "learned_ttl": cur_ttl,
                    "updated_at": updated_at,
                }
            else:
                needs_rewrite = True
                m = merged[norm_key]
                m["max_warm"] = max(m["max_warm"], cur_warm)
                cands_c = [x for x in (m["min_cold"], cur_cold) if x >= 300.0]
                m["min_cold"] = min(cands_c) if cands_c else 0.0
                m["warm_samples"] += cur_w_cnt
                m["cold_samples"] += cur_c_cnt
                m["updated_at"] = max(m["updated_at"], updated_at)

        for norm_key, m in merged.items():
            base_ttl = int(resolve_model_cache_profile(norm_key)["ttl_sec"])
            min_valid_cold = max(300.0, m["max_warm"] * 1.05) if m["max_warm"] > 0 else 300.0
            clean_cold = m["min_cold"] if m["min_cold"] >= min_valid_cold else 0.0
            if clean_cold != m["min_cold"]:
                needs_rewrite = True
            eff_ttl, _, clean_warm, final_cold = calibrate_adaptive_ttl(
                base_ttl,
                [m["max_warm"]] if m["max_warm"] > 0 else [],
                [clean_cold] if clean_cold > 0 else [],
                stored=None,
            )
            if eff_ttl != m["learned_ttl"]:
                needs_rewrite = True
            m["learned_ttl"] = eff_ttl
            m["max_warm"] = clean_warm
            m["min_cold"] = final_cold

        if not needs_rewrite:
            return
        conn.execute("DELETE FROM model_cache_ttl")
        for norm_key, m in merged.items():
            conn.execute(
                """
                INSERT INTO model_cache_ttl (
                    model_key, learned_ttl_sec, max_warm_gap_sec, min_cold_gap_sec,
                    warm_samples, cold_samples, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    norm_key,
                    m["learned_ttl"],
                    m["max_warm"],
                    m["min_cold"],
                    m["warm_samples"],
                    m["cold_samples"] if m["min_cold"] > 0 else 0,
                    m["updated_at"] or datetime.now(timezone.utc).replace(microsecond=0).isoformat(),
                ),
            )

    # ------------------------------------------------------------------
    # Settings Management
    # ------------------------------------------------------------------

    def get_settings(self) -> dict[str, Any]:
        merged = dict(DEFAULT_SETTINGS)
        with self.store._connect() as conn:
            rows = conn.execute("SELECT key, value_json FROM plugin_settings").fetchall()
        for r in rows:
            key = str(r["key"])
            if key.startswith("_"):
                continue
            try:
                merged[key] = json.loads(r["value_json"])
            except Exception:
                pass
        # Env overrides
        if os.environ.get("BILLION_CONTEXT_READ_PRESET"):
            merged["read_preset"] = os.environ["BILLION_CONTEXT_READ_PRESET"]
        return merged

    def update_settings(self, updates: dict[str, Any]) -> dict[str, Any]:
        now = datetime.now(timezone.utc).replace(microsecond=0).isoformat()
        allowed = set(DEFAULT_SETTINGS.keys())
        with self.store._connect() as conn:
            for k, v in updates.items():
                if k not in allowed:
                    continue
                conn.execute(
                    """
                    INSERT INTO plugin_settings (key, value_json, updated_at)
                    VALUES (?, ?, ?)
                    ON CONFLICT(key) DO UPDATE SET value_json = excluded.value_json, updated_at = excluded.updated_at
                    """,
                    (k, json.dumps(v, ensure_ascii=False), now),
                )
        return self.get_settings()

    # ------------------------------------------------------------------
    # Savings Ledger
    # ------------------------------------------------------------------

    def record_saving(self, conversation_id: str, kind: str, saved_bytes: int, detail: str = "") -> None:
        if saved_bytes <= 0:
            return
        saved_tok = max(1, int(round(saved_bytes / 3.8)))
        now = datetime.now(timezone.utc).replace(microsecond=0).isoformat()
        with self.store._connect() as conn:
            conn.execute(
                """
                INSERT INTO guard_savings (conversation_id, kind, saved_bytes, saved_tokens, detail, created_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (conversation_id or "global", kind, int(saved_bytes), saved_tok, detail[:200], now),
            )

    def get_savings_summary(self, conversation_id: str | None = None) -> dict[str, Any]:
        with self.store._connect() as conn:
            if conversation_id:
                rows = conn.execute(
                    """
                    SELECT kind, COALESCE(SUM(saved_bytes), 0) AS b, COALESCE(SUM(saved_tokens), 0) AS t, COUNT(*) AS c
                    FROM guard_savings WHERE conversation_id = ? GROUP BY kind
                    """,
                    (conversation_id,),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT kind, COALESCE(SUM(saved_bytes), 0) AS b, COALESCE(SUM(saved_tokens), 0) AS t, COUNT(*) AS c
                    FROM guard_savings GROUP BY kind
                    """
                ).fetchall()
            all_row = conn.execute(
                "SELECT COALESCE(SUM(saved_tokens), 0) AS total_tok, COALESCE(SUM(saved_bytes), 0) AS total_b FROM guard_savings"
            ).fetchone()
        by_kind = {
            str(r["kind"]): {
                "saved_bytes": int(r["b"]),
                "saved_tokens": int(r["t"]),
                "events": int(r["c"]),
            }
            for r in rows
        }
        return {
            "session_by_kind": by_kind,
            "session_guard_saved_tokens": sum(v["saved_tokens"] for v in by_kind.values()),
            "global_guard_saved_tokens": int(all_row["total_tok"] if all_row else 0),
            "global_guard_saved_bytes": int(all_row["total_b"] if all_row else 0),
        }

    # ------------------------------------------------------------------
    # `PreToolUse`: 4-Tier Read Guard, Secret Block, Dedup, & CLI Filter
    # ------------------------------------------------------------------

    def evaluate_pre_read(
        self,
        conversation_id: str,
        tool_args: dict[str, Any],
    ) -> dict[str, Any]:
        """Evaluate `read_file` / `view_file` against sensitive guard, 4-tier quota, and dedup."""
        path_str = str(tool_args.get("Path") or tool_args.get("TargetFile") or "").strip()
        if not path_str:
            return {"decision": "allow"}

        norm = path_str.replace("\\", "/")
        # 0-SQLite fast path for Skills, Rules, and system logs
        if norm.endswith(("SKILL.md", "AGENTS.md", "GEMINI.md")) or "/.system_generated/" in norm:
            return {"decision": "allow"}

        cfg = self.get_settings()
        if cfg.get("protect_secrets", True) and is_sensitive_file(norm):
            return {
                "decision": "deny",
                "reason": (
                    f"[Billion-Context Security Guard] Blocked direct read of sensitive file `{Path(norm).name}`. "
                    "Inspect safe `.env.example` templates or disable `protect_secrets` in the Billion-Context dashboard if intentional."
                ),
            }

        preset = str(cfg.get("read_preset") or "host-45k")
        if preset == "off":
            return {"decision": "allow"}

        p = Path(path_str)
        if not p.exists() or not p.is_file():
            return {"decision": "allow"}

        # Binary media/images/PDFs bypass text-based outlining completely,
        # with an optional non-blocking warning hint for raster images above 150k tokens.
        if is_binary_media_file(p):
            img_exts = {".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp"}
            if cfg.get("image_highwater_warn", True) and conversation_id and p.suffix.lower() in img_exts:
                try:
                    with self.store._connect() as conn_img:
                        s_row = conn_img.execute(
                            "SELECT last_input_tokens, last_cache_read_tokens FROM sessions WHERE conversation_id = ?",
                            (conversation_id,),
                        ).fetchone()
                    if s_row:
                        cur_tok = int(s_row["last_input_tokens"] or 0) + int(s_row["last_cache_read_tokens"] or 0)
                        if cur_tok >= 150_000:
                            warn_msg = (
                                f"[Billion-Context 高水位读图提醒] 当前会话约 {cur_tok:,} tokens（>150k），"
                                f"直接读取 `{p.name}` 可能触发缓存失效与 TTFT 飙升；建议先 `/compact` 或交给子代理转文字。"
                            )
                            return {"decision": "allow", "warning": warn_msg, "image_highwater": True, "tokens": cur_tok}
                except Exception:
                    pass
            return {"decision": "allow"}

        stat = p.stat()
        size_b = stat.st_size
        mtime_ns = stat.st_mtime_ns
        has_range = tool_args.get("StartLine") is not None or tool_args.get("EndLine") is not None or tool_args.get("ByteOffset") is not None
        s_line = int(tool_args.get("StartLine") or 1) if has_range else 1
        e_line = int(tool_args.get("EndLine") or (s_line + 800)) if has_range else 0
        line_span = max(0, e_line - s_line + 1) if has_range else 0
        range_key = f"{norm}#L{s_line}-{e_line}" if has_range else norm

        # User-pinned `force_skeleton_paths` (added from Bloat Top 5 panel or config)
        force_sk_list = cfg.get("force_skeleton_paths") or []
        if isinstance(force_sk_list, list) and force_sk_list and not has_range:
            norm_low = norm.lower()
            matched_rule = next(
                (str(r).replace("\\", "/").strip() for r in force_sk_list if str(r).strip() and (norm_low == str(r).replace("\\", "/").strip().lower() or norm_low.endswith("/" + str(r).replace("\\", "/").strip().lower()) or str(r).replace("\\", "/").strip().lower() in norm_low)),
                None,
            )
            if matched_rule:
                now_f = time.time()
                pinned_hit = False
                with self.store._connect() as conn_f:
                    prev_f = conn_f.execute(
                        "SELECT mtime_ns, size_bytes, strike_count FROM file_reads WHERE conversation_id = ? AND file_path = ?",
                        (conversation_id, norm),
                    ).fetchone()
                    already_warned = (
                        prev_f is not None
                        and int(prev_f["mtime_ns"]) == mtime_ns
                        and int(prev_f["size_bytes"]) == size_b
                        and int(prev_f["strike_count"]) == 1
                    )
                    if not already_warned:
                        conn_f.execute(
                            """
                            INSERT INTO file_reads (conversation_id, file_path, mtime_ns, size_bytes, strike_count, last_read_at, content_sha256)
                            VALUES (?, ?, ?, ?, 1, ?, '')
                            ON CONFLICT(conversation_id, file_path) DO UPDATE SET
                                mtime_ns = excluded.mtime_ns, size_bytes = excluded.size_bytes,
                                strike_count = 1, last_read_at = excluded.last_read_at
                            """,
                            (conversation_id, norm, mtime_ns, size_b, now_f),
                        )
                        pinned_hit = True
                if pinned_hit:
                    preview_f, _ = _build_read_guard_skeleton(p, max_chars=2400)
                    saved_b = max(0, size_b - len(preview_f.encode("utf-8", errors="ignore")))
                    if saved_b > 0:
                        self.record_saving(conversation_id, "force_skeleton_rule", saved_b, norm)
                    return {
                        "decision": "deny",
                        "reason": (
                            f"[Billion-Context Pinned Skeleton Rule] `{p.name}` matched `{matched_rule}`. "
                            "Use `read_slices(symbols=...)` or targeted `StartLine`..`EndLine`, "
                            "or re-call `read_file` once more to force full read:\n"
                            f"{preview_f}"
                        ),
                    }

        # Pressure-adaptive tightening & Extreme Auto-Compress 18-lang Skeleton Guard
        extreme_on = bool(cfg.get("extreme_auto_compress", False))
        adaptive_tight = extreme_on
        adaptive_urgent = extreme_on
        if cfg.get("auto_compress", True) and conversation_id:
            cfg_budget = int(cfg.get("target_context_budget") or 0)
            if 32000 <= cfg_budget <= 128000:
                adaptive_tight = True
            try:
                with self.store._connect() as conn_p:
                    s_row = conn_p.execute(
                        "SELECT last_input_tokens, last_cache_read_tokens, physical_window FROM sessions WHERE conversation_id = ?",
                        (conversation_id,),
                    ).fetchone()
                if s_row:
                    cur_tok = int(s_row["last_input_tokens"] or 0) + int(s_row["last_cache_read_tokens"] or 0)
                    phys_w = max(1, int(s_row["physical_window"] or 512_000))
                    eff_w = min(phys_w, cfg_budget) if cfg_budget >= 32000 else phys_w
                    ratio = cur_tok / max(1, eff_w)
                    if ratio >= 0.85:
                        adaptive_tight = True
                        adaptive_urgent = True
                    elif ratio >= 0.72:
                        adaptive_tight = True
            except Exception:
                pass

        limits = dict(READ_PRESET_LIMITS.get(preset, READ_PRESET_LIMITS["host-45k"]))
        if adaptive_urgent:
            limits["code"] = min(limits["code"], 12288)
            limits["noisy"] = min(limits["noisy"], 6144)
        elif adaptive_tight:
            limits["code"] = min(limits["code"], 16384)
            limits["noisy"] = min(limits["noisy"], 8192)

        ext = p.suffix.lower()
        if ext in (".patch", ".diff"):
            limit_b = limits["patch"]
        elif ext in (".log", ".lock", ".map") or p.name.endswith((".min.js", ".min.css")):
            limit_b = limits["noisy"]
        else:
            limit_b = limits["code"]

        now_ts = time.time()
        # Content fingerprint defends against same-length rewrites that restore old mtime_ns
        content_sha256 = ""
        if size_b <= 2 * 1024 * 1024:
            try:
                content_sha256 = hashlib.sha256(p.read_bytes()).hexdigest()[:24]
            except OSError:
                content_sha256 = ""

        def _is_unchanged_row(row: Any) -> bool:
            if not row:
                return False
            if int(row["mtime_ns"]) != mtime_ns or int(row["size_bytes"]) != size_b:
                return False
            prev_hash = ""
            try:
                prev_hash = str(row["content_sha256"] or "")
            except (KeyError, IndexError):
                prev_hash = ""
            if prev_hash and content_sha256 and prev_hash != content_sha256:
                return False
            return True

        pending_saving: tuple[str, int, str] | None = None
        decision_out: dict[str, Any] = {"decision": "allow"}

        # Ranged slice handling: dedup identical unchanged slices + pressure-adaptive/extreme guard on huge blind slices
        if has_range:
            with self.store._connect() as conn:
                prev_r = conn.execute(
                    "SELECT mtime_ns, size_bytes, strike_count, last_read_at, content_sha256 FROM file_reads WHERE conversation_id = ? AND file_path = ?",
                    (conversation_id, range_key),
                ).fetchone()

                # 1) Under extreme or tight 100K/high-pressure mode, intercept huge blind slices on 1st strike with 18-lang skeleton
                ranged_size_cap = 12288 if extreme_on else 20480
                ranged_span_cap = 240 if extreme_on else 350
                if adaptive_tight and size_b > ranged_size_cap and line_span > ranged_span_cap:
                    if _is_unchanged_row(prev_r) and int(prev_r["strike_count"]) >= 1:
                        conn.execute(
                            "UPDATE file_reads SET strike_count = strike_count + 1, last_read_at = ?, content_sha256 = ? WHERE conversation_id = ? AND file_path = ?",
                            (now_ts, content_sha256, conversation_id, range_key),
                        )
                        return {"decision": "allow"}
                    conn.execute(
                        """
                        INSERT INTO file_reads (conversation_id, file_path, mtime_ns, size_bytes, strike_count, last_read_at, content_sha256)
                        VALUES (?, ?, ?, ?, 1, ?, ?)
                        ON CONFLICT(conversation_id, file_path) DO UPDATE SET
                            mtime_ns = excluded.mtime_ns, size_bytes = excluded.size_bytes, strike_count = 1,
                            last_read_at = excluded.last_read_at, content_sha256 = excluded.content_sha256
                        """,
                        (conversation_id, range_key, mtime_ns, size_b, now_ts, content_sha256),
                    )
                    outline_preview, total_lines = _build_read_guard_skeleton(p, max_chars=2400)
                    est_slice_b = min(size_b, line_span * 48)
                    saved_b = max(0, est_slice_b - len(outline_preview.encode("utf-8")))
                    pending_saving = ("read_outline_guard", saved_b, range_key)
                    mode_tag = "Extreme Skeleton Guard" if extreme_on else "Adaptive Auto-Compress Guard"
                    decision_out = {
                        "decision": "deny",
                        "reason": (
                            f"[Billion-Context {mode_tag}] Extreme/high-pressure budget active: "
                            f"`{p.name}` slice L{s_line}-L{e_line} ({line_span}/{total_lines} lines) is oversized. "
                            f"Pick a tighter range or call `read_slices(symbols=...)` using this 18-language skeleton "
                            f"(or re-call once to force):\n{outline_preview}"
                        ),
                    }
                # 2) Deduplicate identical unchanged large ranged reads (>=120 lines or >=6KB file) within 10 min
                elif (
                    cfg.get("dedup_reads", True)
                    and line_span >= 120
                    and size_b >= 6144
                    and _is_unchanged_row(prev_r)
                    and (now_ts - float(prev_r["last_read_at"])) < 600
                    and int(prev_r["strike_count"]) == 1
                ):
                    conn.execute(
                        "UPDATE file_reads SET strike_count = 2, last_read_at = ?, content_sha256 = ? WHERE conversation_id = ? AND file_path = ?",
                        (now_ts, content_sha256, conversation_id, range_key),
                    )
                    est_slice_b = min(size_b, line_span * 48)
                    pending_saving = ("duplicate_read_dedup", est_slice_b, range_key)
                    decision_out = {
                        "decision": "deny",
                        "reason": (
                            f"[Billion-Context Duplicate-Read Guard] `{p.name}` lines {s_line}..{e_line} have NOT changed on disk "
                            "since your earlier read in this session. Reuse the lines already in context (or retry once to force re-read)."
                        ),
                    }
                else:
                    conn.execute(
                        """
                        INSERT INTO file_reads (conversation_id, file_path, mtime_ns, size_bytes, strike_count, last_read_at, content_sha256)
                        VALUES (?, ?, ?, ?, 1, ?, ?)
                        ON CONFLICT(conversation_id, file_path) DO UPDATE SET
                            mtime_ns = excluded.mtime_ns, size_bytes = excluded.size_bytes, strike_count = 1,
                            last_read_at = excluded.last_read_at, content_sha256 = excluded.content_sha256
                        """,
                        (conversation_id, range_key, mtime_ns, size_b, now_ts, content_sha256),
                    )
            if pending_saving is not None:
                self.record_saving(conversation_id, *pending_saving)
            return decision_out

        with self.store._connect() as conn:
            prev = conn.execute(
                "SELECT mtime_ns, size_bytes, strike_count, last_read_at, content_sha256 FROM file_reads WHERE conversation_id = ? AND file_path = ?",
                (conversation_id, norm),
            ).fetchone()

            # Sliding-window burst read check (prevents rapid multi-file reads from flooding context)
            burst_hit = False
            burst_cnt = 0
            burst_bytes = 0
            if not has_range and (extreme_on or adaptive_tight) and size_b >= 6144 and ext not in (".patch", ".diff"):
                if not (_is_unchanged_row(prev) and int(prev["strike_count"]) >= 1):
                    brow = conn.execute(
                        """
                        SELECT COUNT(DISTINCT file_path) AS cnt, COALESCE(SUM(size_bytes), 0) AS total_b
                        FROM file_reads
                        WHERE conversation_id = ? AND last_read_at >= ? AND size_bytes >= 6144 AND file_path != ?
                        """,
                        (conversation_id, now_ts - 120.0, norm),
                    ).fetchone()
                    if brow:
                        burst_cnt = int(brow["cnt"] or 0)
                        burst_bytes = int(brow["total_b"] or 0)
                        if extreme_on and (burst_cnt >= 3 or burst_bytes >= 32768):
                            burst_hit = True
                        elif (not extreme_on) and size_b >= 8192 and burst_cnt >= 4 and burst_bytes >= 49152:
                            burst_hit = True

            # Oversized unranged blind read -> 1st strike returns 18-language compact skeleton! 2nd strike passes through!
            if not has_range and size_b > limit_b:
                if _is_unchanged_row(prev) and int(prev["strike_count"]) >= 1:
                    conn.execute(
                        "UPDATE file_reads SET strike_count = strike_count + 1, last_read_at = ?, content_sha256 = ? WHERE conversation_id = ? AND file_path = ?",
                        (now_ts, content_sha256, conversation_id, norm),
                    )
                    return {"decision": "allow"}

                conn.execute(
                    """
                    INSERT INTO file_reads (conversation_id, file_path, mtime_ns, size_bytes, strike_count, last_read_at, content_sha256)
                    VALUES (?, ?, ?, ?, 1, ?, ?)
                    ON CONFLICT(conversation_id, file_path) DO UPDATE SET
                        mtime_ns = excluded.mtime_ns, size_bytes = excluded.size_bytes, strike_count = 1,
                        last_read_at = excluded.last_read_at, content_sha256 = excluded.content_sha256
                    """,
                    (conversation_id, norm, mtime_ns, size_b, now_ts, content_sha256),
                )
                outline_preview, total_lines = _build_read_guard_skeleton(p, max_chars=2400)
                saved_b = max(0, size_b - len(outline_preview.encode("utf-8")))
                pending_saving = ("read_outline_guard", saved_b, norm)
                guard_lbl = "extreme-12k" if extreme_on else preset
                decision_out = {
                    "decision": "deny",
                    "reason": (
                        f"[Billion-Context Read Quota Guard ({guard_lbl})] `{p.name}` is {size_b:,} bytes "
                        f"({total_lines} lines, above {limit_b:,}B limit). "
                        f"Read targeted `StartLine`..`EndLine` slices or call `read_slices(symbols=...)` / `quick_outline(mode='skeleton')` "
                        f"using this 18-language skeleton, or re-call `read_file` once more if full read is strictly required:\n{outline_preview}"
                    ),
                }
            elif burst_hit:
                conn.execute(
                    """
                    INSERT INTO file_reads (conversation_id, file_path, mtime_ns, size_bytes, strike_count, last_read_at, content_sha256)
                    VALUES (?, ?, ?, ?, 2, ?, ?)
                    ON CONFLICT(conversation_id, file_path) DO UPDATE SET
                        mtime_ns = excluded.mtime_ns, size_bytes = excluded.size_bytes, strike_count = 2,
                        last_read_at = excluded.last_read_at, content_sha256 = excluded.content_sha256
                    """,
                    (conversation_id, norm, mtime_ns, size_b, now_ts, content_sha256),
                )
                outline_preview, total_lines = _build_read_guard_skeleton(p, max_chars=2200)
                saved_b = max(0, size_b - len(outline_preview.encode("utf-8")))
                pending_saving = ("read_burst_skeleton_guard", saved_b, norm)
                decision_out = {
                    "decision": "deny",
                    "reason": (
                        f"[Billion-Context Burst Read Guard] Rapid burst of {burst_cnt} medium/large files ({burst_bytes:,}B in 120s) detected. "
                        f"Returning 18-language skeleton for `{p.name}` ({size_b:,}B, {total_lines} lines) — "
                        f"prefer `quick_outline(mode='skeleton')`, `read_slices(symbols=...)`, or delegate multi-file scans to a `research` subagent "
                        f"(or re-call `read_file` once more to force full read):\n{outline_preview}"
                    ),
                }
            elif (
                cfg.get("dedup_reads", True)
                and not has_range
                and size_b >= 6144
                and _is_unchanged_row(prev)
                and (now_ts - float(prev["last_read_at"])) < 600
                and int(prev["strike_count"]) == 1
            ):
                conn.execute(
                    "UPDATE file_reads SET strike_count = 2, last_read_at = ?, content_sha256 = ? WHERE conversation_id = ? AND file_path = ?",
                    (now_ts, content_sha256, conversation_id, norm),
                )
                pending_saving = ("duplicate_read_dedup", size_b, norm)
                decision_out = {
                    "decision": "deny",
                    "reason": (
                        f"[Billion-Context Duplicate-Read Guard] `{p.name}` ({size_b:,}B) has NOT changed on disk "
                        "since your earlier full read in this session. Reuse the content already in context "
                        "(or pass `StartLine`/`EndLine`, or retry once to force re-read)."
                    ),
                }
            elif (
                cfg.get("diff_read", True)
                and not has_range
                and size_b <= 131072
                and (not _is_unchanged_row(prev))
            ):
                snap_row = conn.execute(
                    "SELECT mtime_ns, content_gzip FROM file_snapshots WHERE conversation_id = ? AND file_path = ?",
                    (conversation_id, norm),
                ).fetchone()
                diff_handled = False
                if snap_row:
                    try:
                        old_text = gzip.decompress(bytes(snap_row["content_gzip"])).decode("utf-8", errors="replace")
                        new_text = p.read_text(encoding="utf-8", errors="replace")
                        diff_lines = list(
                            difflib.unified_diff(
                                old_text.splitlines(),
                                new_text.splitlines(),
                                fromfile=f"a/{p.name}",
                                tofile=f"b/{p.name}",
                                lineterm="",
                                n=2,
                            )
                        )
                        if 0 < len(diff_lines) <= 140:
                            diff_body = "\n".join(diff_lines)
                            if len(diff_body.encode("utf-8")) < min(6001, int(size_b * 0.65)):
                                # Update baseline & mark strike_count=1 so an immediate 2nd read passes full file
                                conn.execute(
                                    """
                                    INSERT INTO file_snapshots (conversation_id, file_path, mtime_ns, content_gzip, updated_at)
                                    VALUES (?, ?, ?, ?, ?)
                                    ON CONFLICT(conversation_id, file_path) DO UPDATE SET
                                        mtime_ns = excluded.mtime_ns, content_gzip = excluded.content_gzip, updated_at = excluded.updated_at
                                    """,
                                    (conversation_id, norm, mtime_ns, gzip.compress(new_text.encode("utf-8")), now_ts),
                                )
                                conn.execute(
                                    """
                                    INSERT INTO file_reads (conversation_id, file_path, mtime_ns, size_bytes, strike_count, last_read_at, content_sha256)
                                    VALUES (?, ?, ?, ?, 2, ?, ?)
                                    ON CONFLICT(conversation_id, file_path) DO UPDATE SET
                                        mtime_ns = excluded.mtime_ns, size_bytes = excluded.size_bytes, strike_count = 2,
                                        last_read_at = excluded.last_read_at, content_sha256 = excluded.content_sha256
                                    """,
                                    (conversation_id, norm, mtime_ns, size_b, now_ts, content_sha256),
                                )
                                saved_b = max(0, size_b - len(diff_body.encode("utf-8")))
                                pending_saving = ("diff_read_guard", saved_b, norm)
                                decision_out = {
                                    "decision": "deny",
                                    "reason": (
                                        f"[Billion-Context Diff-Read Guard] `{p.name}` changed since your earlier read. "
                                        "Returning only changed lines (re-call `read_file` once more for full file):\n"
                                        + truncate_utf8_safe(diff_body, max_bytes=6000)
                                    ),
                                }
                                diff_handled = True
                    except Exception:
                        diff_handled = False
                if not diff_handled:
                    conn.execute(
                        """
                        INSERT INTO file_reads (conversation_id, file_path, mtime_ns, size_bytes, strike_count, last_read_at, content_sha256)
                        VALUES (?, ?, ?, ?, 1, ?, ?)
                        ON CONFLICT(conversation_id, file_path) DO UPDATE SET
                            mtime_ns = excluded.mtime_ns, size_bytes = excluded.size_bytes, strike_count = 1,
                            last_read_at = excluded.last_read_at, content_sha256 = excluded.content_sha256
                        """,
                        (conversation_id, norm, mtime_ns, size_b, now_ts, content_sha256),
                    )
                    if size_b <= 131072:
                        try:
                            raw_bytes = p.read_bytes()
                            conn.execute(
                                """
                                INSERT INTO file_snapshots (conversation_id, file_path, mtime_ns, content_gzip, updated_at)
                                VALUES (?, ?, ?, ?, ?)
                                ON CONFLICT(conversation_id, file_path) DO UPDATE SET
                                    mtime_ns = excluded.mtime_ns, content_gzip = excluded.content_gzip, updated_at = excluded.updated_at
                                """,
                                (conversation_id, norm, mtime_ns, gzip.compress(raw_bytes), now_ts),
                            )
                        except Exception:
                            pass
            else:
                conn.execute(
                    """
                    INSERT INTO file_reads (conversation_id, file_path, mtime_ns, size_bytes, strike_count, last_read_at, content_sha256)
                    VALUES (?, ?, ?, ?, 1, ?, ?)
                    ON CONFLICT(conversation_id, file_path) DO UPDATE SET
                        mtime_ns = excluded.mtime_ns, size_bytes = excluded.size_bytes, strike_count = 1,
                        last_read_at = excluded.last_read_at, content_sha256 = excluded.content_sha256
                    """,
                    (conversation_id, norm, mtime_ns, size_b, now_ts, content_sha256),
                )
                if size_b <= 131072:
                    try:
                        raw_bytes = p.read_bytes()
                        conn.execute(
                            """
                            INSERT INTO file_snapshots (conversation_id, file_path, mtime_ns, content_gzip, updated_at)
                            VALUES (?, ?, ?, ?, ?)
                            ON CONFLICT(conversation_id, file_path) DO UPDATE SET
                                mtime_ns = excluded.mtime_ns, content_gzip = excluded.content_gzip, updated_at = excluded.updated_at
                            """,
                            (conversation_id, norm, mtime_ns, gzip.compress(raw_bytes), now_ts),
                        )
                    except Exception:
                        pass

        if pending_saving is not None:
            self.record_saving(conversation_id, *pending_saving)
        return decision_out

    def invalidate_file_read(self, conversation_id: str, file_path: str | None) -> None:
        if not file_path:
            return
        norm = str(file_path).replace("\\", "/")
        with self.store._connect() as conn:
            conn.execute(
                "DELETE FROM file_reads WHERE conversation_id = ? AND (file_path = ? OR file_path LIKE ?)",
                (conversation_id, norm, norm + "#L%"),
            )

    def check_and_record_cli_dedup(
        self,
        conversation_id: str,
        cmd: str,
        raw_output: str,
        exit_code: int = 0,
        ttl_sec: float = 600.0,
    ) -> dict[str, Any] | None:
        """SQZ-style SHA-256 session deduplication: swap identical >=1.5KB CLI outputs for a ~15-tok inline ref."""
        raw_bytes = len(raw_output.encode("utf-8", errors="replace"))
        if not conversation_id or raw_bytes < 1536:
            return None
        digest = content_sha256(raw_output)
        now_ts = time.time()
        with self.store._connect() as conn:
            row = conn.execute(
                "SELECT source_id, raw_bytes, last_seen_at FROM cli_dedup_cache WHERE conversation_id = ? AND content_hash = ?",
                (conversation_id, digest),
            ).fetchone()
            if row and (now_ts - float(row["last_seen_at"] or 0)) <= ttl_sec:
                conn.execute(
                    "UPDATE cli_dedup_cache SET last_seen_at = ? WHERE conversation_id = ? AND content_hash = ?",
                    (now_ts, conversation_id, digest),
                )
                src_ref = f" | vault `{row['source_id']}`" if row["source_id"] else ""
                inline = (
                    f"[§ref:{digest[:8]}§ Identical CLI output to earlier run (`{cmd[:55]}`, exit={exit_code}, "
                    f"{raw_bytes:,}B deduplicated{src_ref})]"
                )
                return {
                    "inline_ref": inline,
                    "saved_bytes": max(0, raw_bytes - len(inline.encode("utf-8"))),
                    "content_hash": digest[:8],
                }
            conn.execute(
                """
                INSERT INTO cli_dedup_cache (conversation_id, content_hash, cmd_preview, source_id, raw_bytes, exit_code, last_seen_at)
                VALUES (?, ?, ?, '', ?, ?, ?)
                ON CONFLICT(conversation_id, content_hash) DO UPDATE SET
                    cmd_preview = excluded.cmd_preview, raw_bytes = excluded.raw_bytes,
                    exit_code = excluded.exit_code, last_seen_at = excluded.last_seen_at
                """,
                (conversation_id, digest, cmd[:120], raw_bytes, exit_code, now_ts),
            )
        return None

    def update_cli_dedup_source(self, conversation_id: str, raw_output: str, source_id: str) -> None:
        if not conversation_id or not source_id:
            return
        digest = content_sha256(raw_output)
        with self.store._connect() as conn:
            conn.execute(
                "UPDATE cli_dedup_cache SET source_id = ? WHERE conversation_id = ? AND content_hash = ?",
                (source_id, conversation_id, digest),
            )

    # ------------------------------------------------------------------
    # Watchdog Leases, Stall Detection, Auto-Keepalive & 1-Click Rescue
    # ------------------------------------------------------------------

    def update_lease(
        self,
        conversation_id: str,
        phase: str,
        detail: str = "",
        workspace_key: str = "",
        modified_file: str | None = None,
        last_test_status: str | None = None,
        reset_keepalive_count: bool = False,
    ) -> None:
        if not conversation_id:
            return
        now_ts = time.time()
        clean_detail = redact_secrets(detail)[:180]
        with self.store._connect() as conn:
            row = conn.execute(
                "SELECT modified_files, last_test_status, keepalive_mode, keepalive_count, workspace_key FROM watchdog_leases WHERE conversation_id = ?",
                (conversation_id,),
            ).fetchone()
            mod_files: list[str] = []
            prev_test = ""
            ka_mode = "inherit"
            ka_cnt = 0
            ws = workspace_key
            if row:
                try:
                    mod_files = json.loads(row["modified_files"] or "[]")
                except Exception:
                    mod_files = []
                prev_test = str(row["last_test_status"] or "")
                ka_mode = str(row["keepalive_mode"] or "inherit")
                ka_cnt = 0 if reset_keepalive_count else int(row["keepalive_count"] or 0)
                ws = workspace_key or str(row["workspace_key"] or "")

            if modified_file:
                mf = modified_file.replace("\\", "/")
                if mf not in mod_files:
                    mod_files.append(mf)
                    mod_files = mod_files[-25:]

            conn.execute(
                """
                INSERT INTO watchdog_leases (
                    conversation_id, workspace_key, phase, detail, modified_files,
                    last_test_status, keepalive_mode, keepalive_count, updated_wall_ts
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(conversation_id) DO UPDATE SET
                    workspace_key = CASE WHEN excluded.workspace_key != '' THEN excluded.workspace_key ELSE watchdog_leases.workspace_key END,
                    phase = excluded.phase,
                    detail = excluded.detail,
                    modified_files = excluded.modified_files,
                    last_test_status = CASE WHEN ? IS NOT NULL THEN ? ELSE watchdog_leases.last_test_status END,
                    keepalive_count = excluded.keepalive_count,
                    updated_wall_ts = excluded.updated_wall_ts
                """,
                (
                    conversation_id,
                    ws,
                    phase,
                    clean_detail,
                    json.dumps(mod_files, ensure_ascii=False),
                    last_test_status if last_test_status is not None else prev_test,
                    ka_mode,
                    ka_cnt,
                    now_ts,
                    last_test_status,
                    last_test_status or "",
                ),
            )

    def get_learned_model_ttl(self, model_name: str | None) -> dict[str, Any] | None:
        mkey = normalize_model_ttl_key(model_name)
        if mkey == "auto":
            return None
        with self.store._connect() as conn:
            row = conn.execute(
                "SELECT * FROM model_cache_ttl WHERE model_key = ?",
                (mkey,),
            ).fetchone()
        return dict(row) if row else None

    def get_all_learned_model_ttls(self) -> dict[str, dict[str, Any]]:
        with self.store._connect() as conn:
            rows = conn.execute("SELECT * FROM model_cache_ttl").fetchall()
        return {str(r["model_key"]): dict(r) for r in rows}

    def analyze_session_kv_cache(
        self,
        steps: list[dict[str, Any]],
        model_name: str | None,
        now_ts: float | None = None,
        orchestrator_target: str | None = None,
    ) -> dict[str, Any]:
        """Run per-model adaptive KV-cache analysis (Orchestrator-aware) and persist newly
        observed warm/cold TTL bounds independently per model family."""
        cfg = self.get_settings()
        target_policy = orchestrator_target or str(cfg.get("keepalive_orchestrator_target") or "planner")
        ttl_map = self.get_all_learned_model_ttls()
        mkey = normalize_model_ttl_key(model_name)
        stored = ttl_map.get(mkey)
        kv = analyze_kv_cache_and_loops(
            steps,
            model_name,
            now_ts=now_ts,
            stored_ttl=stored,
            stored_ttl_map=ttl_map,
            orchestrator_target=target_policy,
        )
        try:
            daemon_info = detect_host_daemon_versions()
            if isinstance(kv.get("collapse_watch"), dict):
                kv["collapse_watch"]["host_ls_version"] = daemon_info.get("primary_ls_version")
        except Exception:
            pass

        # Persist learned TTL bounds independently for EVERY model family observed in this transcript
        per_model_list = (kv.get("orchestrator") or {}).get("per_model_ttls") or []
        to_persist: list[dict[str, Any]] = []
        if per_model_list:
            to_persist = per_model_list
        elif mkey != "auto":
            to_persist = [
                {
                    "model_key": mkey,
                    "effective_ttl_sec": kv.get("effective_ttl_sec"),
                    "max_warm_gap_sec": kv.get("max_warm_gap_sec"),
                    "min_cold_gap_sec": kv.get("min_cold_gap_sec"),
                    "observed_warm_count": kv.get("observed_warm_count"),
                    "observed_cold_count": kv.get("observed_cold_count"),
                }
            ]

        now_iso = datetime.now(timezone.utc).replace(microsecond=0).isoformat()
        with self.store._connect() as conn:
            for item in to_persist:
                mk = str(item.get("model_key") or "")
                if not mk or mk == "auto":
                    continue
                obs_w = int(item.get("observed_warm_count") or 0)
                obs_c = int(item.get("observed_cold_count") or 0)
                if obs_w <= 0 and obs_c <= 0:
                    continue
                prev = ttl_map.get(mk)
                new_warm = float(item.get("max_warm_gap_sec") or 0.0)
                new_cold = float(item.get("min_cold_gap_sec") or 0.0)
                new_ttl = int(item.get("effective_ttl_sec") or 300)
                prev_ttl = int(prev["learned_ttl_sec"]) if prev else 0
                prev_warm = float(prev["max_warm_gap_sec"]) if prev else 0.0
                prev_cold = float(prev["min_cold_gap_sec"]) if prev else 0.0
                if (
                    not prev
                    or new_ttl != prev_ttl
                    or new_warm > prev_warm + 5.0
                    or (new_cold > 0 and (prev_cold == 0 or new_cold < prev_cold - 5.0))
                ):
                    w_cnt = max(int(prev["warm_samples"]) if prev else 0, obs_w)
                    c_cnt = max(int(prev["cold_samples"]) if prev else 0, obs_c) if new_cold > 0 else 0
                    conn.execute(
                        """
                        INSERT INTO model_cache_ttl (
                            model_key, learned_ttl_sec, max_warm_gap_sec, min_cold_gap_sec,
                            warm_samples, cold_samples, updated_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?)
                        ON CONFLICT(model_key) DO UPDATE SET
                            learned_ttl_sec = excluded.learned_ttl_sec,
                            max_warm_gap_sec = excluded.max_warm_gap_sec,
                            min_cold_gap_sec = excluded.min_cold_gap_sec,
                            warm_samples = excluded.warm_samples,
                            cold_samples = excluded.cold_samples,
                            updated_at = excluded.updated_at
                        """,
                        (mk, new_ttl, new_warm, new_cold, w_cnt, c_cnt, now_iso),
                    )
        return kv

    def set_session_keepalive_mode(self, conversation_id: str, mode: str) -> dict[str, Any]:
        valid = {"inherit", "off", "auto", "4m", "9m", "15m", "55m"}
        m = mode if mode in valid else "off"
        with self.store._connect() as conn:
            conn.execute(
                """
                INSERT INTO watchdog_leases (conversation_id, phase, keepalive_mode, keepalive_count, updated_wall_ts)
                VALUES (?, 'IDLE', ?, 0, ?)
                ON CONFLICT(conversation_id) DO UPDATE SET
                    keepalive_mode = excluded.keepalive_mode,
                    keepalive_count = 0
                """,
                (conversation_id, m, time.time()),
            )
        return {"conversation_id": conversation_id, "keepalive_mode": m}

    def list_watchdog_sessions(self, now_ts: float | None = None) -> list[dict[str, Any]]:
        now = now_ts if now_ts is not None else time.time()
        with self.store._connect() as conn:
            rows = conn.execute(
                """
                SELECT w.*, s.model_name, s.last_input_tokens, s.last_cache_read_tokens,
                       s.context_window, s.physical_window, s.parent_conversation_id,
                       relay.value_json AS relay_json
                FROM watchdog_leases w
                LEFT JOIN continuity_state relay ON relay.key = 'continuity.relay.' || w.workspace_key
                LEFT JOIN sessions s ON w.conversation_id = s.conversation_id
                ORDER BY w.updated_wall_ts DESC LIMIT 12
                """
            ).fetchall()

        items: list[dict[str, Any]] = []
        for r in rows:
            age_s = max(0, int(now - float(r["updated_wall_ts"] or now)))
            try:
                relay = json.loads(r["relay_json"] or "{}")
            except (TypeError, ValueError):
                relay = {}
            relayed = (relay.get("source") == r["conversation_id"]
                       and relay.get("at", 0) >= float(r["updated_wall_ts"] or 0)
                       and (bool(relay.get("target")) or ("status" not in relay and now-relay["at"] < 120)))
            phase = str(r["phase"] or "IDLE")
            # Stall detection: LLM_INFLIGHT > 180s or TOOL_RUNNING > 300s (and < 2h so laptop sleep isn't flagged)
            stalled = False
            if phase == "LLM_INFLIGHT" and 180 <= age_s <= 7200:
                stalled = True
            elif phase == "TOOL_RUNNING" and 300 <= age_s <= 7200:
                stalled = True

            tot_tok = int(r["last_input_tokens"] or 0) + int(r["last_cache_read_tokens"] or 0)
            win_tok = int(r["physical_window"] or r["context_window"] or 512000)
            pct = round((tot_tok / max(1, win_tok)) * 100, 1)
            try:
                mods = json.loads(r["modified_files"] or "[]")
            except Exception:
                mods = []

            items.append(
                {
                    "conversation_id": r["conversation_id"],
                    "workspace_key": r["workspace_key"],
                    "relayed": relayed,
                    "phase": "STALLED" if stalled else phase,
                    "raw_phase": phase,
                    "stalled": stalled,
                    "age_sec": age_s,
                    "detail": r["detail"],
                    "modified_files": mods,
                    "last_test_status": r["last_test_status"] or "未记录",
                    "keepalive_mode": r["keepalive_mode"] or "inherit",
                    "keepalive_count": int(r["keepalive_count"] or 0),
                    "tokens_used": tot_tok,
                    "window_tokens": win_tok,
                    "usage_percent": pct,
                    "model_name": r["model_name"] or "auto",
                }
            )
        return items

    def tick_auto_keepalive(
        self,
        conversation_id: str | None = None,
        send_fn: Any = None,
        now_ts: float | None = None,
    ) -> dict[str, Any]:
        """Evaluate idle interactive sessions and fire a lightweight `OK` keepalive ping shortly
        before cache expiry.

        Orchestrator-aware: in multi-model sessions (e.g. Planner 4n 60m + Executor 4h 5m), follows
        `keepalive_orchestrator_target` (default `planner` -> 4n 60m) instead of firing every 4m on 4h.
        Strictly skips headless subagent transcripts (no `USER_INPUT` steps).
        """
        cfg = self.get_settings()
        global_mode = str(cfg.get("keepalive_mode") or "auto")
        max_pings = max(1, min(10, int(cfg.get("keepalive_max_pings") or 1)))
        orch_target = str(cfg.get("keepalive_orchestrator_target") or "planner")
        now = float(now_ts if now_ts is not None else time.time())

        sessions = self.list_watchdog_sessions(now_ts=now)
        pinged: list[str] = []
        for ws_sess in sessions:
            cid = ws_sess["conversation_id"]
            if conversation_id and cid != conversation_id:
                continue
            if ws_sess.get("relayed") or ws_sess["raw_phase"] != "IDLE":
                continue
            eff_mode = ws_sess["keepalive_mode"] if ws_sess["keepalive_mode"] != "inherit" else global_mode
            if eff_mode == "off":
                continue
            if ws_sess["keepalive_count"] >= max_pings:
                continue

            # Anti-double-ping 120s cooldown
            with self.store._connect() as conn:
                lrow = conn.execute(
                    "SELECT last_keepalive_ts FROM watchdog_leases WHERE conversation_id = ?",
                    (cid,),
                ).fetchone()
            last_ka_ts = float(lrow["last_keepalive_ts"] or 0.0) if lrow else 0.0
            if last_ka_ts > 0 and (now - last_ka_ts) < 120.0:
                continue

            # Determine trigger interval from transcript KV state
            sess_row = self.store.resolve_session(cid)
            if not sess_row:
                continue
            steps = self.store.read_transcript_steps(sess_row.get("transcript_path"), prefer_full=False)
            # Never ping finished/headless subagent sessions (zero USER_INPUT steps)!
            if is_subagent_transcript(steps):
                continue

            kv = self.analyze_session_kv_cache(
                steps,
                sess_row.get("model_name"),
                now_ts=now,
                orchestrator_target=orch_target,
            )
            eff_tokens = max(
                [int(ws_sess["tokens_used"])]
                + [int(t["total_prompt_tokens"]) for t in kv.get("recent_15_turns", [])]
            )
            if eff_tokens < 4000 or kv["warmth"] == "COLD":
                continue

            interval_map = {"4m": 240, "9m": 540, "15m": 840, "55m": 3300}
            if eff_mode == "auto":
                eff_ttl = int(kv.get("effective_ttl_sec") or 300)
                lead_sec = max(65, min(180, int(eff_ttl * 0.08)))
                should_fire = 15 <= kv["ttl_remaining_sec"] <= lead_sec
            else:
                target_iv = interval_map.get(eff_mode, 240)
                should_fire = ws_sess["age_sec"] >= target_iv and kv["ttl_remaining_sec"] > 0

            if not should_fire:
                continue

            # Record inflight keepalive timestamp BEFORE calling send so synchronous PreInvocation
            # hooks immediately recognize the ping and avoid resetting keepalive_count or re-running /compact.
            prev_ka_ts = last_ka_ts
            with self.store._connect() as conn:
                conn.execute(
                    "UPDATE watchdog_leases SET last_keepalive_ts = ? WHERE conversation_id = ?",
                    (now, cid),
                )
            ok = False
            if callable(send_fn):
                ok = bool(send_fn(cid, "Reply with OK only."))
            else:
                ok = self._send_agentapi_keepalive(cid)

            if ok:
                with self.store._connect() as conn:
                    conn.execute(
                        "UPDATE watchdog_leases SET keepalive_count = keepalive_count + 1, last_keepalive_ts = ? WHERE conversation_id = ?",
                        (now, cid),
                    )
                pinged.append(cid)
            else:
                with self.store._connect() as conn:
                    conn.execute(
                        "UPDATE watchdog_leases SET last_keepalive_ts = ? WHERE conversation_id = ?",
                        (prev_ka_ts, cid),
                    )
        return {"evaluated": len(sessions), "pinged": pinged}

    @staticmethod
    def _parse_dispatch_state(raw_json: str | None) -> dict[str, dict[str, Any]]:
        """Parse persisted `_auto_dispatch_state` supporting both legacy `{cid: ts}` and v4.0.2 dicts."""
        out: dict[str, dict[str, Any]] = {}
        if not raw_json:
            return out
        try:
            raw_ds = json.loads(raw_json)
        except Exception:
            return out
        if not isinstance(raw_ds, dict):
            return out
        for k, v in raw_ds.items():
            cid = str(k)
            if isinstance(v, (int, float)):
                out[cid] = {
                    "ts": float(v),
                    "last_step_count": -1,
                    "last_real_activity_idx": -1,
                    "last_checkpoint_count": -1,
                    "last_verified": None,
                    "fail_streak": 0,
                }
            elif isinstance(v, dict):
                out[cid] = {
                    "ts": float(v.get("ts") or 0.0),
                    "last_step_count": int(v.get("last_step_count", -1)),
                    "last_real_activity_idx": int(v.get("last_real_activity_idx", -1)),
                    "last_checkpoint_count": int(v.get("last_checkpoint_count", -1)),
                    "last_verified": v.get("last_verified") if isinstance(v.get("last_verified"), bool) else None,
                    "fail_streak": int(v.get("fail_streak") or 0),
                }
        return out

    @staticmethod
    def _step_text(step: dict[str, Any]) -> str:
        parts: list[str] = []
        for k in ("content", "text", "userInput", "message", "output", "response"):
            val = step.get(k)
            if isinstance(val, str) and val:
                parts.append(val)
        return "\n".join(parts)

    @classmethod
    def _is_compact_user_step(cls, step: dict[str, Any]) -> bool:
        stype = str(step.get("type") or step.get("stepType") or "").upper()
        if stype != "USER_INPUT":
            return False
        raw = cls._step_text(step)
        m = re.search(r"<USER_REQUEST>\s*(.*?)\s*</USER_REQUEST>", raw, flags=re.S | re.I)
        txt = (m.group(1) if m else raw).strip()
        return txt == "/compact" or txt.startswith("/compact ")

    @classmethod
    def inspect_compact_dispatch_safety(
        cls,
        steps: list[dict[str, Any]],
        transcript_path: str | Path | None = None,
        *,
        now_ts: float | None = None,
        eff_idle_sec: int = 10,
        prev_state: dict[str, Any] | None = None,
        check_file_mtime: bool = True,
    ) -> dict[str, Any]:
        """Verify whether it is safe to auto-dispatch `/compact` without looping or interrupting work."""
        now = float(now_ts if now_ts is not None else time.time())
        step_count = len(steps)
        checkpoint_count = 0
        last_checkpoint_idx = -1
        last_compact_user_idx = -1
        last_real_activity_idx = -1

        bg_launch_re = re.compile(r"Tool is running as a background task with task id:\s*([^\s\"'<>]+)", re.I)
        bg_done_re = re.compile(r'(?:sender=([^\s\"\'<>]+)|Task id\s+"([^"]+)")', re.I)
        bg_kill_re = re.compile(r"(?:killed|terminated|cancelled|canceled)\s+(?:background\s+)?task", re.I)
        launched_bg: dict[str, int] = {}
        completed_bg: set[str] = set()

        for i, step in enumerate(steps):
            if not isinstance(step, dict):
                continue
            stype = str(step.get("type") or step.get("stepType") or "").upper()
            text = cls._step_text(step)
            if stype == "CHECKPOINT":
                checkpoint_count += 1
                last_checkpoint_idx = i
                continue
            if stype == "SYSTEM_MESSAGE":
                for m_done in bg_done_re.finditer(text):
                    tid = (m_done.group(1) or m_done.group(2) or "").strip()
                    if tid:
                        completed_bg.add(tid)
                continue
            if stype == "USER_INPUT" and cls._is_compact_user_step(step):
                last_compact_user_idx = i
                continue
            last_real_activity_idx = i
            if stype == "GENERIC" or "background task" in text.lower():
                for m_bg in bg_launch_re.finditer(text):
                    tid = m_bg.group(1).strip()
                    if tid:
                        launched_bg[tid] = i
                if bg_kill_re.search(text):
                    for m_done in bg_done_re.finditer(text):
                        tid = (m_done.group(1) or m_done.group(2) or "").strip()
                        if tid:
                            completed_bg.add(tid)

        # Only treat recently launched background tasks (last 25 steps and <= 1800s if timestamped) as active
        pending_bg_tasks: list[str] = []
        for tid, l_idx in launched_bg.items():
            if tid in completed_bg:
                continue
            if (step_count - 1 - l_idx) > 25:
                continue
            raw_ts = steps[l_idx].get("created_at") or steps[l_idx].get("timestamp")
            if isinstance(raw_ts, str) and raw_ts.strip():
                try:
                    dt = datetime.fromisoformat(raw_ts.strip().replace("Z", "+00:00"))
                    if dt.tzinfo is None:
                        dt = dt.replace(tzinfo=timezone.utc)
                    age_bg = now - dt.timestamp()
                    if age_bg > 1800.0:
                        continue
                except Exception:
                    pass
            pending_bg_tasks.append(tid)

        tx_active = False
        if check_file_mtime and transcript_path:
            try:
                p = Path(transcript_path)
                if p.is_file():
                    age_file = now - p.stat().st_mtime
                    if 0.0 <= age_file < float(eff_idle_sec):
                        tx_active = True
            except Exception:
                pass

        prev_act = int(prev_state.get("last_real_activity_idx", -1)) if isinstance(prev_state, dict) else -1
        prev_verified = prev_state.get("last_verified") if isinstance(prev_state, dict) else None
        prev_ts = float(prev_state.get("ts") or 0.0) if isinstance(prev_state, dict) else 0.0
        prev_fail_streak = int(prev_state.get("fail_streak") or 0) if isinstance(prev_state, dict) else 0
        prev_cp_count = int(prev_state.get("last_checkpoint_count", -1)) if isinstance(prev_state, dict) else -1
        # Self-heal pending checkpoint circuit break if the delayed CHECKPOINT finally landed
        if prev_verified is False and prev_cp_count >= 0 and checkpoint_count > prev_cp_count:
            prev_verified = True
            prev_fail_streak = 0

        sig = {
            "step_count": step_count,
            "checkpoint_count": checkpoint_count,
            "last_checkpoint_idx": last_checkpoint_idx,
            "last_compact_user_idx": last_compact_user_idx,
            "last_real_activity_idx": last_real_activity_idx,
            "pending_bg_tasks": pending_bg_tasks,
        }

        if tx_active:
            return {"safe": False, "reason": "transcript_active", **sig}
        if pending_bg_tasks:
            return {"safe": False, "reason": "background_task_running", **sig}
        if last_compact_user_idx > last_real_activity_idx:
            return {"safe": False, "reason": "compact_already_queued", **sig}
        if last_checkpoint_idx >= 0 and last_checkpoint_idx >= last_real_activity_idx:
            return {"safe": False, "reason": "already_compacted", **sig}
        if prev_ts > 0.0 and prev_act >= 0 and last_real_activity_idx <= prev_act:
            reason = "circuit_broken" if prev_verified is False else "waiting_new_turn"
            return {"safe": False, "reason": reason, **sig}
        if prev_verified is False and prev_fail_streak >= 2 and (now - prev_ts) < 3600.0:
            return {"safe": False, "reason": "circuit_broken", **sig}
        if prev_ts > 0.0 and (now - prev_ts) < 600.0:
            return {"safe": False, "reason": "cooldown", **sig}
        return {"safe": True, "reason": "ok", **sig}

    def tick_auto_compact(
        self,
        now_ts: float | None = None,
        send_fn: Any = None,
        dispatch_fn: Any = None,
    ) -> dict[str, Any]:
        """Automatic background LSM folding, pre-compact checkpoint sealing, & optional idle real `/compact` dispatch.

        For every interactive IDLE session (skipping subagents and never interrupting active LLM/tool runs):
          1. If `auto_compress` is enabled and unfolded episodes exist, runs zero-LLM T1->T2->T3 sweep.
          2. If `auto_compact` (or `auto_compact_dispatch` / `extreme_auto_compress`) is enabled and active prompt
             tokens exceed `auto_compact_threshold_pct` of the effective budget and cooldown (>= 600s) has elapsed,
             seals all LSM blocks (including prior epochs) + guarantees a fresh 7-section `acp_handoff.md` checkpoint.
          3. If `auto_compact_dispatch` or `extreme_auto_compress` is enabled, strictly verifies:
             - ZERO interactive sessions are currently `LLM_INFLIGHT` or `TOOL_RUNNING` (never interrupts active work)
             - Target is the SINGLE most recently active interactive non-subagent tab (`20s <= age_sec <= 900s`)
             - Per-session 600s anti-loop dispatch cooldown has elapsed
             - Foreground OS window is Antigravity (enforced inside `dispatch_composer_compact`)
             Then dispatches real `/compact` via Antigravity's composer so the physical context window actually shrinks
             and `PreInvocation` automatically rehydrates the lossless LSM memory + Pins on the next turn!
        """
        now = float(now_ts if now_ts is not None else time.time())
        cfg = self.get_settings()
        auto_compress_on = bool(cfg.get("auto_compress", True))
        auto_compact_on = bool(cfg.get("auto_compact", True))
        dispatch_compact_on = bool(cfg.get("auto_compact_dispatch", True))
        if not auto_compress_on and not auto_compact_on and not dispatch_compact_on:
            return {"evaluated": 0, "folded": [], "compacted": [], "dispatched_compact": []}

        thresh_pct = max(55, min(95, int(cfg.get("auto_compact_threshold_pct") or 80)))
        cfg_idle_sec = max(8, min(120, int(cfg.get("auto_compact_idle_sec") or 10)))
        cfg_budget = int(cfg.get("target_context_budget") or 0)
        sessions = self.list_watchdog_sessions(now_ts=now)
        folded: list[str] = []
        compacted: list[str] = []
        dispatched_compact: list[str] = []

        # Pre-pass: identify interactive non-subagent sessions, active busy state, and single newest tab
        any_interactive_busy = False
        most_recent_interactive_cid: str | None = None
        interactive_cids: set[str] = set()
        interactive_steps_map: dict[str, list[dict[str, Any]]] = {}
        for ws_sess in sessions:
            cid = ws_sess["conversation_id"]
            sess_row = self.store.resolve_session(cid)
            if not sess_row:
                continue
            steps = self.store.read_transcript_steps(sess_row.get("transcript_path"), prefer_full=False)
            if is_subagent_transcript(steps):
                continue
            interactive_cids.add(cid)
            interactive_steps_map[cid] = steps
            if most_recent_interactive_cid is None:
                most_recent_interactive_cid = cid
            if ws_sess.get("raw_phase") in ("LLM_INFLIGHT", "TOOL_RUNNING") and int(ws_sess.get("age_sec") or 0) < 180:
                any_interactive_busy = True

        # Load persisted auto-dispatch state (supports legacy `{cid: ts}` and v4.0.2 safety metadata)
        dispatch_state: dict[str, dict[str, Any]] = {}
        try:
            with self.store._connect() as conn:
                drow = conn.execute(
                    "SELECT value_json FROM plugin_settings WHERE key = '_auto_dispatch_state'"
                ).fetchone()
            dispatch_state = self._parse_dispatch_state(drow["value_json"] if drow else None)
        except Exception:
            dispatch_state = {}

        for ws_sess in sessions:
            cid = ws_sess["conversation_id"]
            if cid not in interactive_cids:
                continue
            if ws_sess.get("relayed") or ws_sess["phase"] != "IDLE" or ws_sess["age_sec"] < min(8, cfg_idle_sec):
                continue

            status = self.store.get_status(cid, detail="compact")
            if status.get("status") == "NO_SESSION":
                continue
            tel = status.get("telemetry", {})
            lsm = status.get("lsm_memory", {})
            phys_tokens = int(tel.get("physical_prompt_tokens") or 0)
            phys_win = max(1, int(tel.get("physical_window_tokens") or 512_000))
            eff_cap = min(phys_win, cfg_budget) if cfg_budget >= 32000 else phys_win
            occ_pct = (phys_tokens / max(1, eff_cap)) * 100.0
            unfolded_tok = int(lsm.get("unfolded_compressible_tokens") or 0)
            eff_idle_sec = min(cfg_idle_sec, 8) if occ_pct >= 88.0 else cfg_idle_sec

            # 1) Background zero-LLM T1->T2->T3 folding when unfolded episodes accumulate
            if auto_compress_on and unfolded_tok >= 4000 and ws_sess["age_sec"] >= min(15, eff_idle_sec):
                try:
                    sw = self.store.auto_compress_sweep(
                        cid,
                        max_folds=4,
                        create_checkpoint=False,
                        include_prior_epochs=True,
                        reason="watchdog_auto_fold",
                    )
                    if sw.get("status") == "COMPRESSED":
                        folded.append(cid)
                except Exception:
                    pass

            # 2) Threshold-based silent pre-compact LSM & handoff checkpoint sealing (10-min anti-loop cooldown)
            # When mid-turn KV-cache collapse or error-retry storm strikes, shrink early (>=55%) to cut uncached re-bill loss!
            from core.continuity import forecast
            eff_thresh_pct = forecast(interactive_steps_map[cid], phys_tokens, eff_cap, thresh_pct)["threshold"]
            min_seal_tokens = 16000
            if cfg.get("collapse_auto_shrink", True):
                try:
                    sess_row = self.store.resolve_session(cid)
                    if sess_row and sess_row.get("transcript_path"):
                        cw_steps = self.store.read_transcript_steps(sess_row.get("transcript_path"), prefer_full=False)
                        cw_kv = analyze_kv_cache_and_loops(cw_steps, sess_row.get("model_name"), now_ts=now)
                        if (cw_kv.get("collapse_watch") or {}).get("severe_collapse_mode"):
                            eff_thresh_pct = min(eff_thresh_pct, 55.0)
                            min_seal_tokens = 12000
                except Exception:
                    pass
            if (
                (not auto_compact_on and not dispatch_compact_on)
                or phys_tokens < min_seal_tokens
                or occ_pct < eff_thresh_pct
                or ws_sess["age_sec"] < min(15, eff_idle_sec)
            ):
                continue

            with self.store._connect() as conn:
                lease_row = conn.execute(
                    "SELECT last_auto_compact_ts FROM watchdog_leases WHERE conversation_id = ?",
                    (cid,),
                ).fetchone()
            last_compact_ts = float(lease_row["last_auto_compact_ts"] or 0.0) if lease_row else 0.0
            sealed_now = False
            sealed_cp_id = ""
            if (now - last_compact_ts) >= 600.0:
                try:
                    sw_seal = self.store.auto_compress_sweep(
                        cid,
                        max_folds=6,
                        create_checkpoint=True,
                        include_prior_epochs=True,
                        reason="auto_compact_pre_seal",
                    )
                    sealed_cp_id = str(sw_seal.get("checkpoint_id") or "")
                    if not sealed_cp_id:
                        cp_res = self.store.create_checkpoint(cid, reason="auto_compact_pre_seal", write_artifact=True)
                        if isinstance(cp_res, dict):
                            sealed_cp_id = str(cp_res.get("checkpoint_id") or cp_res.get("id") or "")
                    if callable(send_fn):
                        send_fn(cid, "sealed")
                    with self.store._connect() as conn:
                        conn.execute(
                            "UPDATE watchdog_leases SET last_auto_compact_ts = ?, auto_compact_count = auto_compact_count + 1 WHERE conversation_id = ?",
                            (now, cid),
                        )
                    self.record_saving(cid, "auto_compact_seal", max(2000, int(unfolded_tok * 3)), f"auto pre-compact seal at {occ_pct:.1f}%")
                    compacted.append(cid)
                    sealed_now = True
                except Exception as exc:
                    from core.error_journal import record_silent_error
                    record_silent_error("guard.auto_compact_seal", exc, data_dir=self.store.data_dir, context={"cid": cid})

            # 3) Closed-loop idle over-threshold real `/compact` dispatch (strict active-tab + post-compact + bg-task safety gates)
            # Automatically accelerates idle threshold down to <= 8s at >= 88% high-watermark pressure
            eff_idle_sec = min(cfg_idle_sec, 8) if occ_pct >= 88.0 else cfg_idle_sec
            prev_ds = dispatch_state.get(cid)
            last_dispatch_ts = float(prev_ds.get("ts") or 0.0) if isinstance(prev_ds, dict) else 0.0
            check_mtime = (dispatch_fn is None) or (os.environ.get("BILLION_CONTEXT_CHECK_MTIME") == "1")
            safety = self.inspect_compact_dispatch_safety(
                interactive_steps_map.get(cid, []),
                ws_sess.get("transcript_path"),
                now_ts=now,
                eff_idle_sec=eff_idle_sec,
                prev_state=prev_ds,
                check_file_mtime=check_mtime,
            )
            if (
                dispatch_compact_on
                and not dispatched_compact
                and not any_interactive_busy
                and cid == most_recent_interactive_cid
                and eff_idle_sec <= int(ws_sess["age_sec"]) <= 900
                and (now - last_dispatch_ts) >= 600.0
                and safety.get("safe")
            ):
                try:
                    if not sealed_now:
                        latest_cp = self.store.get_latest_checkpoint(conversation_id=cid)
                        if latest_cp:
                            sealed_cp_id = str(latest_cp.get("checkpoint_id") or latest_cp.get("id") or "")
                        else:
                            cp_res = self.store.create_checkpoint(cid, reason="auto_compact_dispatch", write_artifact=True)
                            if isinstance(cp_res, dict):
                                sealed_cp_id = str(cp_res.get("checkpoint_id") or cp_res.get("id") or "")
                    if not self.store.preview_compact(cid).get("audit", {}).get("safe"):
                        continue
                    if callable(dispatch_fn):
                        dres = dispatch_fn("/compact")
                    else:
                        from core.composer_dispatch import dispatch_composer_compact

                        dres = dispatch_composer_compact(
                            "/compact",
                            allow_hotkey_fallback=False,
                            require_idle_input_sec=3.0,
                            transcript_path=ws_sess.get("transcript_path"),
                            verify_checkpoint_sec=4.5,
                        )
                    if isinstance(dres, dict) and dres.get("dispatched"):
                        cp_verify = dres.get("checkpoint_verify") if isinstance(dres.get("checkpoint_verify"), dict) else None
                        verified_flag: bool | None = None
                        verify_suffix = ""
                        if cp_verify is not None:
                            verified_flag = bool(cp_verify.get("verified"))
                            verify_suffix = " (checkpoint verified)" if verified_flag else " (checkpoint pending - circuit broken)"
                        prev_fails = int(prev_ds.get("fail_streak") or 0) if isinstance(prev_ds, dict) else 0
                        new_fails = 0 if verified_flag is not False else (prev_fails + 1)
                        dispatch_state[cid] = {
                            "ts": now,
                            "last_step_count": int(safety["step_count"]),
                            "last_real_activity_idx": int(safety["last_real_activity_idx"]),
                            "last_checkpoint_count": int(safety["checkpoint_count"]),
                            "last_verified": verified_flag,
                            "fail_streak": new_fails,
                        }
                        # Keep only the 20 most recent entries to bound state size
                        trimmed_ds = dict(
                            sorted(
                                dispatch_state.items(),
                                key=lambda kv: float(kv[1].get("ts") or 0.0) if isinstance(kv[1], dict) else 0.0,
                                reverse=True,
                            )[:20]
                        )
                        iso_now = datetime.now(timezone.utc).replace(microsecond=0).isoformat()
                        with self.store._connect() as conn:
                            conn.execute(
                                """
                                INSERT INTO plugin_settings (key, value_json, updated_at)
                                VALUES ('_auto_dispatch_state', ?, ?)
                                ON CONFLICT(key) DO UPDATE SET value_json = excluded.value_json, updated_at = excluded.updated_at
                                """,
                                (json.dumps(trimmed_ds, ensure_ascii=False), iso_now),
                            )
                        self.record_saving(
                            cid,
                            "auto_compact_dispatch",
                            max(4000, int(phys_tokens * 2)),
                            f"auto real /compact dispatched at {occ_pct:.1f}%{verify_suffix}",
                        )
                        try:
                            att = self.record_compact_attempt(
                                conversation_id=cid,
                                source="auto",
                                pre_tokens=phys_tokens,
                                checkpoint_id=sealed_cp_id,
                                transcript_path=ws_sess.get("transcript_path"),
                                dispatched=True,
                                dispatch_result=dres,
                                now_ts=now,
                            )
                            self.update_compact_attempt_events(
                                cid,
                                transcript_path=ws_sess.get("transcript_path"),
                                now_ts=now,
                            )
                            _ = att
                        except Exception:
                            pass
                        dispatched_compact.append(cid)
                except Exception:
                    pass

        return {
            "evaluated": len(sessions),
            "folded": folded,
            "compacted": compacted,
            "dispatched_compact": dispatched_compact,
        }

    def _load_compact_attempts(self) -> list[dict[str, Any]]:
        try:
            with self.store._connect() as conn:
                row = conn.execute(
                    "SELECT value_json FROM plugin_settings WHERE key = '_compact_attempts'"
                ).fetchone()
            if row and row["value_json"]:
                data = json.loads(row["value_json"])
                if isinstance(data, list):
                    return [x for x in data if isinstance(x, dict)]
        except Exception:
            pass
        return []

    def _save_compact_attempts(self, items: list[dict[str, Any]]) -> None:
        trimmed = sorted(items, key=lambda x: float(x.get("created_ts") or 0.0), reverse=True)[:20]
        iso_now = datetime.now(timezone.utc).replace(microsecond=0).isoformat()
        with self.store._connect() as conn:
            conn.execute(
                """
                INSERT INTO plugin_settings (key, value_json, updated_at)
                VALUES ('_compact_attempts', ?, ?)
                ON CONFLICT(key) DO UPDATE SET value_json = excluded.value_json, updated_at = excluded.updated_at
                """,
                (json.dumps(trimmed, ensure_ascii=False), iso_now),
            )

    def _transcript_compact_markers(self, transcript_path: str | None) -> dict[str, int]:
        step_count = 0
        cp_count = 0
        last_cp_step = -1
        has_rehyd = False
        if not transcript_path:
            return {"step_count": 0, "checkpoint_count": 0, "last_checkpoint_step": -1, "has_rehydration": 0}
        try:
            steps = self.store.read_transcript_steps(transcript_path, prefer_full=False)
            step_count = len(steps)
            for idx, st in enumerate(steps):
                if not isinstance(st, dict):
                    continue
                stype = str(st.get("type") or "").upper()
                sidx = int(st.get("step_index") if st.get("step_index") is not None else idx)
                if stype == "CHECKPOINT":
                    cp_count += 1
                    last_cp_step = max(last_cp_step, sidx)
                    has_rehyd = False
                elif last_cp_step >= 0 and "<acp-memory-rehydration" in json.dumps(st, ensure_ascii=False):
                    has_rehyd = True
        except Exception:
            pass
        return {
            "step_count": step_count,
            "checkpoint_count": cp_count,
            "last_checkpoint_step": last_cp_step,
            "has_rehydration": 1 if has_rehyd else 0,
        }

    def record_compact_attempt(
        self,
        *,
        conversation_id: str,
        source: str = "manual",
        pre_tokens: int = 0,
        checkpoint_id: str = "",
        transcript_path: str | None = None,
        dispatched: bool = False,
        dispatch_result: dict[str, Any] | None = None,
        now_ts: float | None = None,
        timeout_sec: float = 120.0,
    ) -> dict[str, Any]:
        """Record a traceable `/compact` attempt receipt distinguishing save -> dispatch -> checkpoint -> rehydrate."""
        ts = float(now_ts if now_ts is not None else time.time())
        iso = datetime.fromtimestamp(ts, tz=timezone.utc).replace(microsecond=0).isoformat()
        markers = self._transcript_compact_markers(transcript_path)
        import secrets as _secrets
        att_id = f"cmp_{int(ts * 1000) % 10_000_000:07d}_{os.getpid() % 1000:03d}_{_secrets.token_hex(3)}"
        events: list[dict[str, Any]] = []
        stage = "created"
        if checkpoint_id:
            stage = "checkpoint_saved"
            events.append({"stage": "checkpoint_saved", "ts": ts, "at": iso, "detail": checkpoint_id})
        if dispatched:
            stage = "dispatched"
            method = str((dispatch_result or {}).get("method") or "composer")
            events.append({"stage": "dispatched", "ts": ts, "at": iso, "detail": method})
        elif dispatch_result is not None:
            reason = str(dispatch_result.get("reason") or "skipped")
            events.append({"stage": "dispatch_skipped", "ts": ts, "at": iso, "detail": reason})

        cp_verify = (dispatch_result or {}).get("checkpoint_verify") if isinstance(dispatch_result, dict) else None
        if isinstance(cp_verify, dict) and cp_verify.get("verified"):
            stage = "checkpoint_observed"
            events.append({"stage": "checkpoint_observed", "ts": ts, "at": iso, "detail": "observed immediately"})

        rec: dict[str, Any] = {
            "attempt_id": att_id,
            "conversation_id": str(conversation_id),
            "source": str(source or "manual"),
            "created_at": iso,
            "created_ts": ts,
            "timeout_sec": float(timeout_sec),
            "start_step_count": int(markers["step_count"]),
            "start_checkpoint_count": int(markers["checkpoint_count"]),
            "start_checkpoint_step": int(markers["last_checkpoint_step"]),
            "pre_tokens": int(pre_tokens or 0),
            "post_tokens": None,
            "delta_tokens": None,
            "new_input_during_window": False,
            "checkpoint_id": str(checkpoint_id or ""),
            "stage": stage,
            "model_read_confirmed": False,
            "events": events,
        }
        items = self._load_compact_attempts()
        items.insert(0, rec)
        self._save_compact_attempts(items)
        return rec

    def update_compact_attempt_events(
        self,
        conversation_id: str,
        *,
        transcript_path: str | None = None,
        post_tokens: int | None = None,
        rehydrated: bool = False,
        now_ts: float | None = None,
    ) -> list[dict[str, Any]]:
        """Correlate delayed CHECKPOINT / rehydration / timeout events to matching session attempts."""
        ts = float(now_ts if now_ts is not None else time.time())
        iso = datetime.fromtimestamp(ts, tz=timezone.utc).replace(microsecond=0).isoformat()
        cid = str(conversation_id or "").strip()
        if not cid or self._is_empty_cid(cid):
            return []
        markers = self._transcript_compact_markers(transcript_path)
        items = self._load_compact_attempts()
        changed = False
        matched: list[dict[str, Any]] = []
        for rec in items:
            if str(rec.get("conversation_id") or "") != cid:
                continue
            cur_stage = str(rec.get("stage") or "")
            if cur_stage not in ("checkpoint_saved", "dispatched", "checkpoint_observed", "rehydrated", "timeout"):
                continue
            events = list(rec.get("events") or [])
            seen_stages = {e.get("stage") for e in events if isinstance(e, dict)}
            new_cp = markers["checkpoint_count"] > int(rec.get("start_checkpoint_count") or 0) and (
                markers["last_checkpoint_step"] > int(rec.get("start_checkpoint_step") if rec.get("start_checkpoint_step") is not None else -1)
            )
            if cur_stage in ("dispatched", "timeout") and new_cp and "checkpoint_observed" not in seen_stages:
                events.append({"stage": "checkpoint_observed", "ts": ts, "at": iso, "detail": f"step {markers['last_checkpoint_step']}"})
                rec["stage"] = "checkpoint_observed"
                seen_stages.add("checkpoint_observed")
                changed = True
            has_rehyd_now = bool(rehydrated) or (new_cp and bool(markers["has_rehydration"]))
            if has_rehyd_now and ("checkpoint_observed" in seen_stages or new_cp or rehydrated) and "rehydrated" not in seen_stages:
                # Only attach rehydration if attempt started at or before the new checkpoint (or explicit rehydrated on active attempt)
                if cur_stage in ("dispatched", "checkpoint_observed", "timeout") and (new_cp or rehydrated):
                    events.append({"stage": "rehydrated", "ts": ts, "at": iso, "detail": "rehydration generated (model read unconfirmed)"})
                    rec["stage"] = "rehydrated"
                    seen_stages.add("rehydrated")
                    changed = True
            if (
                post_tokens is not None
                and int(post_tokens) > 0
                and int(rec.get("pre_tokens") or 0) > 0
                and rec.get("stage") in ("checkpoint_observed", "rehydrated")
            ):
                rec["post_tokens"] = int(post_tokens)
                rec["delta_tokens"] = int(post_tokens) - int(rec["pre_tokens"])
                if markers["step_count"] > int(rec.get("start_step_count") or 0) + 2:
                    rec["new_input_during_window"] = True
                changed = True
            if rec.get("stage") == "dispatched" and (ts - float(rec.get("created_ts") or ts)) >= float(rec.get("timeout_sec") or 120.0):
                events.append({"stage": "timeout", "ts": ts, "at": iso, "detail": "no new CHECKPOINT observed before timeout; will NOT auto-resend"})
                rec["stage"] = "timeout"
                changed = True
            rec["events"] = events
            matched.append(rec)
        if changed:
            self._save_compact_attempts(items)
        return matched

    def list_compact_attempts(self, conversation_id: str | None = None, limit: int = 5) -> list[dict[str, Any]]:
        if self._is_empty_cid(conversation_id):
            return []
        cid = str(conversation_id).strip()
        items = [x for x in self._load_compact_attempts() if str(x.get("conversation_id") or "") == cid]
        return items[: max(1, min(20, int(limit)))]

    _PROBE_CIRCUIT_STATE: dict[str, Any] = {
        "consecutive_failures": 0,
        "open_until_ts": 0.0,
        "last_error": "",
    }

    @classmethod
    def get_probe_circuit_state(cls, now_ts: float | None = None) -> dict[str, Any]:
        now = float(now_ts if now_ts is not None else time.time())
        open_until = float(cls._PROBE_CIRCUIT_STATE.get("open_until_ts") or 0.0)
        is_open = open_until > now
        return {
            "open": is_open,
            "consecutive_failures": int(cls._PROBE_CIRCUIT_STATE.get("consecutive_failures") or 0),
            "cooldown_remaining_sec": int(max(0.0, open_until - now)) if is_open else 0,
            "last_error": str(cls._PROBE_CIRCUIT_STATE.get("last_error") or ""),
        }

    @classmethod
    def reset_probe_circuit(cls) -> None:
        cls._PROBE_CIRCUIT_STATE["consecutive_failures"] = 0
        cls._PROBE_CIRCUIT_STATE["open_until_ts"] = 0.0
        cls._PROBE_CIRCUIT_STATE["last_error"] = ""

    @classmethod
    def _record_probe_outcome(cls, ok: bool, detail: str = "", now_ts: float | None = None) -> None:
        if ok:
            cls.reset_probe_circuit()
            return
        now = float(now_ts if now_ts is not None else time.time())
        fails = int(cls._PROBE_CIRCUIT_STATE.get("consecutive_failures") or 0) + 1
        cls._PROBE_CIRCUIT_STATE["consecutive_failures"] = fails
        cls._PROBE_CIRCUIT_STATE["last_error"] = detail[:120]
        if fails >= 3:
            cls._PROBE_CIRCUIT_STATE["open_until_ts"] = now + 120.0

    @classmethod
    def _run_agentapi_probe(cls, conversation_id: str, text: str, timeout_sec: int = 8) -> bool:
        """Send background agentapi probe gated by executable preflight & 3-failure 120s OAuth/CLI circuit breaker."""
        if cls.get_probe_circuit_state()["open"]:
            return False
        cmd_prefix = cls.resolve_agentapi_executable()
        if not cmd_prefix:
            cls._record_probe_outcome(False, "agentapi executable unavailable")
            return False
        try:
            creationflags = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
            res = subprocess.run(
                [*cmd_prefix, "send-message", conversation_id, text],
                capture_output=True,
                timeout=timeout_sec,
                check=False,
                creationflags=creationflags,
            )
            ok = res.returncode == 0
            if not ok:
                err_txt = (res.stderr or res.stdout or b"").decode("utf-8", errors="replace").strip()
                cls._record_probe_outcome(False, err_txt or f"exit {res.returncode}")
            else:
                cls._record_probe_outcome(True)
            return ok
        except Exception as exc:
            cls._record_probe_outcome(False, str(exc))
            return False

    @classmethod
    def _send_agentapi_message(cls, conversation_id: str, text: str) -> bool:
        return cls._run_agentapi_probe(conversation_id, text, timeout_sec=8)

    @staticmethod
    def resolve_agentapi_executable() -> list[str] | None:
        """Resolve `agentapi` CLI across PATH, ~/.gemini/antigravity/bin/agentapi.bat, and language_server.exe."""
        from core.acp_store import default_app_data_dir

        for name in ("agentapi", "agentapi.bat", "agentapi.exe"):
            found = shutil.which(name)
            if found:
                if found.lower().endswith((".bat", ".cmd")) and sys.platform == "win32":
                    return ["cmd.exe", "/c", found]
                return [found]

        app_bin = default_app_data_dir() / "bin"
        for cand_name in ("agentapi.bat", "agentapi"):
            cand = app_bin / cand_name
            if cand.exists():
                if cand.suffix.lower() in (".bat", ".cmd") and sys.platform == "win32":
                    return ["cmd.exe", "/c", str(cand)]
                return [str(cand)]

        if sys.platform == "win32":
            local_app = Path(os.environ.get("LOCALAPPDATA", ""))
            ls_exe = local_app / "Programs" / "antigravity" / "resources" / "bin" / "language_server.exe"
            if ls_exe.exists():
                return [str(ls_exe), "agentapi"]
        return None

    @classmethod
    def _send_agentapi_keepalive(cls, conversation_id: str) -> bool:
        return cls._run_agentapi_probe(conversation_id, "Reply with OK only.", timeout_sec=6)

    def record_cli_diagnostic(
        self,
        conversation_id: str,
        *,
        cmd_str: str,
        exit_code: int,
        incomplete: bool = False,
        truncated_bytes: int = 0,
        source_id: str = "",
    ) -> None:
        """Persist recent CLI incomplete/truncation/failure events so handoff checkpoints preserve warnings (`agy-dart #34`)."""
        cid = conversation_id or "global"
        now_iso = datetime.now(timezone.utc).replace(microsecond=0).isoformat()
        entry = {
            "cid": cid,
            "cmd": (cmd_str or "").strip()[:120],
            "exit_code": int(exit_code),
            "incomplete": bool(incomplete),
            "truncated_bytes": int(truncated_bytes or 0),
            "source_id": str(source_id or ""),
            "ts": time.time(),
            "created_at": now_iso,
        }
        try:
            with self.store._connect() as conn:
                row = conn.execute("SELECT value_json FROM plugin_settings WHERE key = '_cli_diagnostics'").fetchone()
                items = json.loads(row["value_json"]) if (row and row["value_json"]) else []
                if not isinstance(items, list):
                    items = []
                items = [it for it in items if isinstance(it, dict)]
                items.append(entry)
                items = items[-24:]
                conn.execute(
                    """
                    INSERT INTO plugin_settings (key, value_json, updated_at)
                    VALUES ('_cli_diagnostics', ?, ?)
                    ON CONFLICT(key) DO UPDATE SET value_json = excluded.value_json, updated_at = excluded.updated_at
                    """,
                    (json.dumps(items, ensure_ascii=False), now_iso),
                )
        except Exception:
            pass

    def get_recent_cli_diagnostics(self, conversation_id: str | None = None, limit: int = 6) -> list[dict[str, Any]]:
        try:
            with self.store._connect() as conn:
                row = conn.execute("SELECT value_json FROM plugin_settings WHERE key = '_cli_diagnostics'").fetchone()
            items = json.loads(row["value_json"]) if (row and row["value_json"]) else []
            if not isinstance(items, list):
                return []
            if conversation_id:
                items = [it for it in items if isinstance(it, dict) and it.get("cid") in (conversation_id, "global")]
            return list(reversed(items[-max(1, limit) :]))
        except Exception:
            return []

    def get_auto_compact_countdown(self, conversation_id: str | None, now_ts: float | None = None) -> dict[str, Any]:
        """Compute live auto-compact eligibility & countdown seconds for Studio UI & HUD widget."""
        cfg = self.get_settings()
        enabled = bool(cfg.get("auto_compact_dispatch", True))
        thresh_pct = max(55, min(95, int(cfg.get("auto_compact_threshold_pct") or 80)))
        cfg_idle_sec = max(8, min(120, int(cfg.get("auto_compact_idle_sec") or 10)))
        if not enabled or not conversation_id:
            return {"enabled": enabled, "threshold_pct": thresh_pct, "idle_sec": cfg_idle_sec, "remaining_sec": None, "state": "disabled"}

        now = float(now_ts if now_ts is not None else time.time())
        status = self.store.get_status(conversation_id, detail="compact")
        if status.get("status") == "NO_SESSION":
            return {"enabled": True, "threshold_pct": thresh_pct, "idle_sec": cfg_idle_sec, "remaining_sec": None, "state": "no_session"}
        tel = status.get("telemetry", {})
        phys_tokens = int(tel.get("physical_prompt_tokens") or 0)
        phys_win = max(1, int(tel.get("physical_window_tokens") or 512_000))
        cfg_budget = int(cfg.get("target_context_budget") or 0)
        eff_cap = min(phys_win, cfg_budget) if cfg_budget >= 32000 else phys_win
        occ_pct = (phys_tokens / max(1, eff_cap)) * 100.0
        from core.continuity import forecast
        session = self.store.resolve_session(conversation_id) or {}
        steps = self.store.read_transcript_steps(session.get("transcript_path"), prefer_full=False)
        thresh_pct = forecast(steps, phys_tokens, eff_cap, thresh_pct)["threshold"]
        eff_idle = min(cfg_idle_sec, 8) if occ_pct >= 88.0 else cfg_idle_sec
        if phys_tokens < 16000 or occ_pct < float(thresh_pct):
            return {"enabled": True, "threshold_pct": thresh_pct, "idle_sec": eff_idle, "occ_pct": round(occ_pct, 1), "remaining_sec": None, "state": "below_threshold"}

        sessions = self.list_watchdog_sessions(now_ts=now)
        cur_ws = next((s for s in sessions if s.get("conversation_id") == conversation_id), None)
        if not cur_ws or cur_ws.get("phase") != "IDLE":
            return {"enabled": True, "threshold_pct": thresh_pct, "idle_sec": eff_idle, "occ_pct": round(occ_pct, 1), "remaining_sec": eff_idle, "state": "waiting_idle"}

        # Reflect post-compact / queued / background-task / circuit-breaker guards honestly
        try:
            sess_row = self.store.resolve_session(conversation_id)
            steps = self.store.read_transcript_steps(sess_row.get("transcript_path"), prefer_full=False) if sess_row else []
            with self.store._connect() as conn:
                drow = conn.execute(
                    "SELECT value_json FROM plugin_settings WHERE key = '_auto_dispatch_state'"
                ).fetchone()
            prev_ds = self._parse_dispatch_state(drow["value_json"] if drow else None).get(conversation_id)
            safety = self.inspect_compact_dispatch_safety(
                steps,
                sess_row.get("transcript_path") if sess_row else None,
                now_ts=now,
                eff_idle_sec=eff_idle,
                prev_state=prev_ds,
                check_file_mtime=(now_ts is None or os.environ.get("BILLION_CONTEXT_CHECK_MTIME") == "1"),
            )
            if not safety.get("safe") and safety.get("reason") != "cooldown":
                return {
                    "enabled": True,
                    "threshold_pct": thresh_pct,
                    "idle_sec": eff_idle,
                    "occ_pct": round(occ_pct, 1),
                    "age_sec": int(cur_ws.get("age_sec") or 0),
                    "remaining_sec": None,
                    "state": str(safety.get("reason")),
                }
        except Exception:
            pass

        age_sec = int(cur_ws.get("age_sec") or 0)
        rem_sec = max(0, eff_idle - age_sec)
        return {
            "enabled": True,
            "threshold_pct": thresh_pct,
            "idle_sec": eff_idle,
            "occ_pct": round(occ_pct, 1),
            "age_sec": age_sec,
            "remaining_sec": rem_sec,
            "state": "armed" if rem_sec == 0 else "counting_down",
        }

    def record_watchdog_heartbeat(self, worker_id: str, stalled_count: int = 0, detail: str = "") -> None:
        has_api = 1 if self.resolve_agentapi_executable() else 0
        with self.store._connect() as conn:
            conn.execute(
                """
                INSERT INTO watchdog_heartbeats (worker_id, last_beat_ts, agentapi_available, stalled_count, detail)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(worker_id) DO UPDATE SET
                    last_beat_ts = excluded.last_beat_ts,
                    agentapi_available = excluded.agentapi_available,
                    stalled_count = excluded.stalled_count,
                    detail = excluded.detail
                """,
                (worker_id, time.time(), has_api, stalled_count, detail[:160]),
            )

    def run_watchdog_cycle(self, worker_id: str = "sidecar:watchdog") -> dict[str, Any]:
        """Run one complete Watchdog tick serialized across sidecar & MCP fallback via shared file lock."""
        lock_path = Path(self.store.data_dir) / ".watchdog_cycle.lock"
        fh = acquire_nonblocking_file_lock(lock_path)
        if fh is None:
            return {
                "status": "skipped_locked",
                "evaluated": 0,
                "pinged": 0,
                "folded": 0,
                "compacted": 0,
                "dispatched_compact": 0,
                "stalled": 0,
            }
        try:
            try:
                from core.continuity import optimize
                optimize(self.store)
            except Exception as exc:
                from core.error_journal import record_silent_error
                record_silent_error("continuity.optimize", exc, data_dir=self.store.data_dir)
            ka_res = self.tick_auto_keepalive()
            ac_res = self.tick_auto_compact()
            sessions = self.list_watchdog_sessions()
            stalled = [s for s in sessions if s.get("stalled")]
            for st in stalled:
                cid = st["conversation_id"]
                sess = self.store.resolve_session(cid)
                if sess and sess.get("artifact_dir"):
                    try:
                        rb = self.build_rescue_brief(cid)
                        out_path = Path(sess["artifact_dir"]) / "acp_rescue.md"
                        out_path.parent.mkdir(parents=True, exist_ok=True)
                        out_path.write_text(rb["rescue_markdown"], encoding="utf-8")
                    except Exception:
                        pass
            self.record_watchdog_heartbeat(
                worker_id=worker_id,
                stalled_count=len(stalled),
                detail=(
                    f"pinged={len(ka_res.get('pinged', []))}, "
                    f"folded={len(ac_res.get('folded', []))}, "
                    f"compacted={len(ac_res.get('compacted', []))}, "
                    f"dispatched_compact={len(ac_res.get('dispatched_compact', []))}, "
                    f"sessions={len(sessions)}"
                ),
            )
            return {
                "evaluated": len(sessions),
                "pinged": len(ka_res.get("pinged", [])),
                "folded": len(ac_res.get("folded", [])),
                "compacted": len(ac_res.get("compacted", [])),
                "dispatched_compact": len(ac_res.get("dispatched_compact", [])),
                "stalled": len(stalled),
            }
        finally:
            release_nonblocking_file_lock(fh)

    def run_watchdog_fallback_tick(
        self,
        *,
        stale_sec: float = 45.0,
        worker_id: str = "mcp:watchdog",
        now_ts: float | None = None,
    ) -> dict[str, Any]:
        """Fallback Watchdog runner for always-on MCP server when UI Sidecar is absent/inactive.

        Yields cleanly whenever `sidecar:watchdog` has beaten within `stale_sec`, or when
        the database has zero recorded sessions (e.g. an unused CLI data_dir).
        """
        now = float(now_ts if now_ts is not None else time.time())
        with self.store._connect() as conn:
            row = conn.execute(
                "SELECT worker_id, last_beat_ts FROM watchdog_heartbeats WHERE worker_id = 'sidecar:watchdog'"
            ).fetchone()
            if row and (now - float(row["last_beat_ts"] or 0.0)) < float(stale_sec):
                return {
                    "status": "yielded_to_primary",
                    "primary_age_sec": round(max(0.0, now - float(row["last_beat_ts"] or 0.0)), 1),
                }
            sess_cnt_row = conn.execute("SELECT COUNT(*) AS c FROM sessions").fetchone()
            sess_cnt = int(sess_cnt_row["c"] if sess_cnt_row else 0)
        if sess_cnt <= 0:
            return {"status": "idle_no_sessions"}
        cycle = self.run_watchdog_cycle(worker_id=worker_id)
        return {"status": "executed", **cycle}

    def get_watchdog_health(self) -> dict[str, Any]:
        api_cmd = self.resolve_agentapi_executable()
        now = time.time()
        sidecar_active = False
        last_beat_age: int | None = None
        with self.store._connect() as conn:
            row = conn.execute(
                "SELECT * FROM watchdog_heartbeats ORDER BY last_beat_ts DESC LIMIT 1"
            ).fetchone()
        if row:
            age = int(max(0.0, now - float(row["last_beat_ts"])))
            last_beat_age = age
            if age <= 60:
                sidecar_active = True
        return {
            "agentapi_available": api_cmd is not None,
            "agentapi_cmd": " ".join(api_cmd) if api_cmd else None,
            "watchdog_active": sidecar_active,
            "last_beat_age_sec": last_beat_age,
            "worker_id": str(row["worker_id"]) if row else None,
            "detail": str(row["detail"] or "") if row else "",
        }

    def audit_prefix_and_skills(
        self,
        workspace_dir: str | None = None,
        conversation_id: str | None = None,
    ) -> dict[str, Any]:
        """Audit Turn-0 MCP tools budget, external MCP configs, rules, skills frontmatter tax,
        and actual cold Turn-0 baseline from local transcripts."""
        from core.acp_store import default_app_data_dir, estimate_tokens
        from core.agy_compat import sanitize_schema_to_minimal_subset
        from server.mcp_server import TOOLS_SPEC

        canonical_json = json.dumps(TOOLS_SPEC, sort_keys=True, ensure_ascii=False)
        tools_sha = hashlib.sha256(canonical_json.encode("utf-8")).hexdigest()[:16]
        mcp_tokens = estimate_tokens(canonical_json)
        min_spec = [
            {**t, "inputSchema": sanitize_schema_to_minimal_subset(t.get("inputSchema") or {})}
            for t in TOOLS_SPEC
        ]
        mcp_minimal_tokens = estimate_tokens(json.dumps(min_spec, sort_keys=True, ensure_ascii=False))

        home = Path.home()
        app_data = default_app_data_dir()
        plugins_dir = home / ".gemini" / "config" / "plugins"

        disabled_plugins: set[str] = set()
        plugins_meta = home / ".gemini" / "config" / "plugins.json"
        if plugins_meta.is_file():
            try:
                pm = json.loads(plugins_meta.read_text(encoding="utf-8", errors="replace"))
                if isinstance(pm, dict):
                    for pname, pinfo in pm.items():
                        if isinstance(pinfo, dict) and pinfo.get("enabled") is False:
                            disabled_plugins.add(str(pname))
            except Exception:
                pass

        skill_roots: list[Path] = [
            home / ".gemini" / "config" / "skills",
            home / ".agents" / "skills",
            app_data / "builtin" / "skills",
        ]
        if plugins_dir.exists():
            for pdir in plugins_dir.iterdir():
                if pdir.is_dir() and pdir.name not in disabled_plugins and (pdir / "skills").exists():
                    skill_roots.append(pdir / "skills")
        if workspace_dir:
            for cand in (".agents/skills", ".agent/skills"):
                sp = Path(workspace_dir) / cand
                if sp.exists():
                    skill_roots.append(sp)

        skills_report: list[dict[str, Any]] = []
        seen_paths: set[str] = set()
        total_frontmatter_tok = 0
        for root in skill_roots:
            if not root.exists():
                continue
            for sk_file in root.glob("*/SKILL.md"):
                resolved = str(sk_file.resolve())
                if resolved in seen_paths:
                    continue
                seen_paths.add(resolved)
                try:
                    raw = sk_file.read_text(encoding="utf-8", errors="replace")
                except Exception:
                    continue
                fm_match = re.match(r"^---\s*\n([\s\S]*?)\n---", raw)
                fm_text = fm_match.group(1) if fm_match else ""
                fm_tok = estimate_tokens(fm_text) if fm_text else 0
                total_frontmatter_tok += fm_tok
                total_lines = len(raw.splitlines())
                skills_report.append(
                    {
                        "name": sk_file.parent.name,
                        "frontmatter_tokens": fm_tok,
                        "total_lines": total_lines,
                        "bloated_frontmatter": fm_tok > 120,
                        "path": str(sk_file).replace("\\", "/"),
                    }
                )
        skills_report.sort(key=lambda s: -s["frontmatter_tokens"])

        # Always-on rules audit (~/.gemini/config/rules, enabled plugins' rules, workspace rules)
        rule_files: list[Path] = []
        global_rules_dir = home / ".gemini" / "config" / "rules"
        if global_rules_dir.is_dir():
            rule_files.extend(sorted(global_rules_dir.glob("*.md")))
        if plugins_dir.exists():
            for pdir in sorted(plugins_dir.iterdir()):
                if pdir.is_dir() and pdir.name not in disabled_plugins and (pdir / "rules").is_dir():
                    rule_files.extend(sorted((pdir / "rules").glob("*.md")))
        if workspace_dir:
            for cand in (".agents/rules", ".agent/rules"):
                rp = Path(workspace_dir) / cand
                if rp.is_dir():
                    rule_files.extend(sorted(rp.glob("*.md")))

        rules_report: list[dict[str, Any]] = []
        seen_rules: set[str] = set()
        total_rules_tok = 0
        for rf in rule_files:
            res_r = str(rf.resolve())
            if res_r in seen_rules:
                continue
            seen_rules.add(res_r)
            try:
                rtxt = rf.read_text(encoding="utf-8", errors="replace")
            except Exception:
                continue
            rtok = estimate_tokens(rtxt)
            total_rules_tok += rtok
            rules_report.append(
                {
                    "name": f"{rf.parent.parent.name}/{rf.name}",
                    "tokens": rtok,
                    "bytes": len(rtxt.encode("utf-8")),
                    "path": str(rf).replace("\\", "/"),
                }
            )
        rules_report.sort(key=lambda r: -r["tokens"])

        # External MCP configs audit
        ext_mcps: list[dict[str, Any]] = []
        mcp_candidates: list[tuple[str, Path]] = [("user_global", app_data / "mcp_config.json")]
        if plugins_dir.exists():
            for pdir in sorted(plugins_dir.iterdir()):
                if pdir.is_dir() and pdir.name not in disabled_plugins and pdir.name != "billion-context":
                    mc = pdir / "mcp_config.json"
                    if mc.is_file():
                        mcp_candidates.append((pdir.name, mc))
        for src_name, mc_path in mcp_candidates:
            if not mc_path.is_file():
                continue
            try:
                mc_obj = json.loads(mc_path.read_text(encoding="utf-8", errors="replace"))
            except Exception:
                continue
            srvs = mc_obj.get("mcpServers") if isinstance(mc_obj, dict) else None
            if isinstance(srvs, dict):
                for sname, sdef in srvs.items():
                    if isinstance(sdef, dict) and sdef.get("disabled"):
                        continue
                    ext_mcps.append({"source": src_name, "server": str(sname)})

        # Actual measured cold Turn-0 baseline from active/latest transcript
        measured_turn0_tokens = 0
        measured_turn0_model = None
        sess = self.store.resolve_session(conversation_id)
        if sess and sess.get("transcript_path"):
            steps = self.store.read_transcript_steps(sess.get("transcript_path"), prefer_full=False)
            for st in steps:
                in_t = int(st.get("input_tokens") or 0)
                cr_t = int(st.get("cache_read_tokens") or 0)
                if st.get("type") == "PLANNER_RESPONSE" and in_t > 0 and cr_t == 0:
                    measured_turn0_tokens = in_t
                    measured_turn0_model = str(st.get("model") or "") or None
                    break

        known_overhead = mcp_tokens + total_frontmatter_tok + total_rules_tok
        est_host_builtin = max(0, measured_turn0_tokens - known_overhead) if measured_turn0_tokens > 0 else 0

        bloat_warnings: list[str] = []
        if measured_turn0_tokens >= 35000:
            bloat_warnings.append(
                f"Turn-0 实测冷输入达 {measured_turn0_tokens:,} tok（其中客户端内置/外部 MCP 约占 {est_host_builtin:,} tok），"
                "建议停用闲置 MCP 插件或精简全局 Rules/Skills。"
            )
        if total_rules_tok >= 6000:
            bloat_warnings.append(f"常驻 Rules 合计 {total_rules_tok:,} tok（{len(rules_report)} 个文件），建议清理冗余规则。")
        if total_frontmatter_tok >= 2500:
            bloat_warnings.append(f"Skills 列表头开销 {total_frontmatter_tok:,} tok（{len(skills_report)} 个），可精简 >120 tok 描述。")
        if len(ext_mcps) >= 3:
            bloat_warnings.append(f"同时启用了 {len(ext_mcps)} 个外部 MCP Server，会叠加 Turn-0 工具定义膨胀。")

        return {
            "mcp_server": "billion-context_acp",
            "tool_count": len(TOOLS_SPEC),
            "mcp_turn0_tokens": mcp_tokens,
            "mcp_minimal_tokens": mcp_minimal_tokens,
            "mcp_sha256": tools_sha,
            "skills_scanned": len(skills_report),
            "skills_frontmatter_tokens": total_frontmatter_tok,
            "rules_scanned": len(rules_report),
            "rules_tokens": total_rules_tok,
            "external_mcp_count": len(ext_mcps),
            "external_mcp_servers": ext_mcps[:20],
            "measured_turn0_tokens": measured_turn0_tokens,
            "measured_turn0_model": measured_turn0_model,
            "estimated_host_builtin_tokens": est_host_builtin,
            "total_turn0_overhead_tokens": known_overhead,
            "bloat_warnings": bloat_warnings,
            "rules": rules_report[:15],
            "skills": skills_report[:20],
        }

    def build_kv_quota_audit(
        self,
        conversation_id: str | None = None,
        limit: int = 12,
    ) -> dict[str, Any]:
        """Generate a forensic KV-Cache Collapse, ERROR_MESSAGE Retry, & Turn-0 Bloat audit."""
        from core.agy_benchmark import collect_local_transcripts

        daemon_info = detect_host_daemon_versions()
        sess = self.store.resolve_session(conversation_id)
        ws_dir = sess.get("cwd") if sess else None
        prefix_audit = self.audit_prefix_and_skills(workspace_dir=ws_dir, conversation_id=conversation_id)

        tx_paths, skipped = collect_local_transcripts(store=self.store, limit=max(1, min(30, int(limit))))
        if sess and sess.get("transcript_path"):
            active_p = Path(sess["transcript_path"])
            if active_p.is_file() and all(str(p.resolve()) != str(active_p.resolve()) for p in tx_paths):
                tx_paths.insert(0, active_p)

        total_collapses = 0
        total_pure_collapses = 0
        total_errors = 0
        total_wasted_tokens = 0
        total_wasted_usd = 0.0
        affected_sessions: list[dict[str, Any]] = []
        sample_collapses: list[dict[str, Any]] = []

        seen_cids: set[str] = set()
        for tp in tx_paths:
            cid_name = tp.parent.parent.parent.name
            if cid_name in seen_cids:
                continue
            seen_cids.add(cid_name)
            steps = self.store.read_transcript_steps(str(tp), prefer_full=False)
            if not steps:
                continue
            model_guess = None
            for st in steps:
                if st.get("model"):
                    model_guess = str(st["model"])
            kv = analyze_kv_cache_and_loops(steps, model_guess)
            cw = kv.get("collapse_watch") or {}
            c_cnt = int(cw.get("mid_turn_collapse_count") or 0)
            p_cnt = int(cw.get("pure_collapse_count") or 0)
            e_cnt = int(cw.get("error_events_total") or 0)
            w_tok = int(cw.get("wasted_uncached_tokens") or 0)
            w_usd = float(cw.get("wasted_uncached_usd_est") or 0.0)

            total_collapses += c_cnt
            total_pure_collapses += p_cnt
            total_errors += e_cnt
            total_wasted_tokens += w_tok
            total_wasted_usd += w_usd

            cid_name = tp.parent.parent.parent.name
            if c_cnt > 0 or e_cnt > 0:
                affected_sessions.append(
                    {
                        "conversation_id": cid_name,
                        "model": model_guess or "auto",
                        "mid_turn_collapses": c_cnt,
                        "pure_collapses": p_cnt,
                        "error_events": e_cnt,
                        "max_error_streak": int(cw.get("max_error_streak") or 0),
                        "wasted_uncached_tokens": w_tok,
                        "wasted_uncached_usd_est": round(w_usd, 4),
                    }
                )
                for ev in cw.get("recent_collapses") or []:
                    if len(sample_collapses) < 15:
                        sample_collapses.append({"conversation_id": cid_name[:12], **ev})

        recommendations: list[str] = []
        if total_collapses > 0 or total_errors >= 5:
            recommendations.append(
                "检测到同模型中途 KV 缓存掉零/错误重试消耗：开启 `collapse_auto_shrink` 并设置 `target_context_budget=100000`（尽早 `/compact` 将单次重计费面压缩 3–5 倍）。"
            )
        recommendations.extend(prefix_audit.get("bloat_warnings") or [])
        if daemon_info.get("primary_ls_version"):
            recommendations.append(
                f"本机 Antigravity 客户端版本：`{daemon_info['primary_ls_version']}`（可在 Google AI 论坛附带以下 Trace 步号反馈服务端 KV 掉零问题）。"
            )

        return {
            "host_daemon": daemon_info,
            "sessions_scanned": len(seen_cids),
            "skipped_count": len(skipped),
            "total_mid_turn_collapses": total_collapses,
            "total_pure_collapses": total_pure_collapses,
            "total_error_events": total_errors,
            "total_wasted_uncached_tokens": total_wasted_tokens,
            "total_wasted_uncached_usd_est": round(total_wasted_usd, 4),
            "affected_sessions": affected_sessions,
            "sample_collapses": sample_collapses,
            "turn0_prefix_audit": prefix_audit,
            "recommendations": recommendations,
        }

    def build_rescue_brief(self, conversation_id: str | None = None) -> dict[str, Any]:
        """Generate a 1-click redacted Crash/Stall Rescue Brief to paste into a fresh chat."""
        sess = self.store.resolve_session(conversation_id)
        if not sess:
            raise ValueError("No active session found to rescue.")
        cid = sess["conversation_id"]
        ws_key = sess.get("workspace_key") or ""
        status = self.store.get_status(cid, detail="full")
        steps = self.store.read_transcript_steps(sess.get("transcript_path"), prefer_full=False)

        with self.store._connect() as conn:
            lease = conn.execute(
                "SELECT * FROM watchdog_leases WHERE conversation_id = ?",
                (cid,),
            ).fetchone()

        mod_files: list[str] = []
        last_test = "未记录"
        phase_str = "IDLE"
        last_detail = ""
        if lease:
            try:
                mod_files = json.loads(lease["modified_files"] or "[]")
            except Exception:
                mod_files = []
            last_test = str(lease["last_test_status"] or "未记录")
            phase_str = str(lease["phase"] or "IDLE")
            last_detail = str(lease["detail"] or "")

        # Also harvest git status / diff --stat safely if workspace exists on disk
        git_summary = ""
        cwd_path = sess.get("cwd") or (json.loads(sess.get("workspace_paths") or "[]") or [""])[0]
        if cwd_path and Path(cwd_path).exists():
            try:
                br = subprocess.run(
                    ["git", "-c", "core.hooksPath=_disabled_", "status", "-sb"],
                    cwd=cwd_path,
                    capture_output=True,
                    text=True,
                    timeout=3,
                    check=False,
                )
                if br.returncode == 0 and br.stdout.strip():
                    git_summary = br.stdout.strip()[:600]
            except Exception:
                pass

        last_user_req = ""
        for s in reversed(steps):
            if s.get("type") == "USER_INPUT":
                last_user_req = str(s.get("content") or "")[:300]
                break

        pins = status.get("pins", [])
        blocks = status.get("blocks", [])

        lines = [
            "# 🛟 Billion-Context 会话崩溃/卡死抢救简报 (Session Rescue Brief)",
            f"- **原会话 ID**: `{cid}`",
            f"- **运行状态**: `{phase_str}` {('— ' + last_detail) if last_detail else ''}",
            f"- **上下文水位**: `{status['telemetry']['logical_working_tokens']:,} / {status['telemetry']['effective_budget_tokens']:,}` ({status['telemetry']['pressure_percent']})",
            f"- **最近测试/构建状态**: `{last_test}`",
            "",
        ]
        if last_user_req:
            lines.extend(["## 最近用户指令", redact_secrets(last_user_req).strip(), ""])
        if mod_files:
            lines.append("## 本会话已修改文件")
            for mf in mod_files[-15:]:
                lines.append(f"- `{mf}`")
            lines.append("")
        if git_summary:
            lines.extend(["## Git 工作区状态", "```text", redact_secrets(git_summary), "```", ""])
        if pins:
            lines.append("## 固定的关键架构不变量 (Pins)")
            for p in pins[:10]:
                lines.append(f"- **[{p['category']}] {p['title']}**: {p['content']}")
            lines.append("")
        if blocks:
            lines.append("## 已折叠历史里程碑 (ACP LSM Blocks)")
            for b in blocks[:6]:
                lines.append(f"- **[{b['block_id']} | {b['tier']} | {b['range_ref']}] {b['title']}**: {b['summary'][:240]}")
            lines.append("")
        lines.append(
            f"> 粘贴此简报到新对话即可无缝继续；如需调取原会话逐字细节，可调用 `search_context(workspace_wide=True)` 或 `decompress(conversation_id=\"{cid}\", ...)`。"
        )
        brief_md = truncate_utf8_safe("\n".join(lines), max_bytes=MAX_INLINE_UTF8_BYTES)
        return {
            "conversation_id": cid,
            "workspace_key": ws_key,
            "phase": phase_str,
            "modified_files": mod_files,
            "last_test_status": last_test,
            "rescue_markdown": brief_md,
        }

    # ------------------------------------------------------------------
    # Fast Batch Suite (`batch_search`, `read_slices`, `run_checks`, `apply_edits`)
    # ------------------------------------------------------------------

    @staticmethod
    def _fuzzy_score_path(query: str, rel_path: str) -> float:
        """Score a relative file path against a fuzzy query (higher is better; 0 = no match)."""
        q = query.strip().lower()
        if not q:
            return 0.0
        p = rel_path.lower()
        name = Path(rel_path).name.lower()

        # Token-based multi-word fuzzy match (e.g. "smart comp" -> "smart_compressor.py")
        tokens = [tok for tok in re.split(r"[\s/\\_\-.]+", q) if tok]
        if len(tokens) > 1:
            if all(tok in p for tok in tokens):
                name_hits = sum(1 for tok in tokens if tok in name)
                return 80.0 + name_hits * 12.0 - len(p) * 0.08
            return 0.0

        # Direct substring match gets highest priority
        if q == name:
            return 150.0
        if q in name:
            bonus = 20.0 if name.startswith(q) else 0.0
            return 115.0 + bonus - len(name) * 0.15
        if q in p:
            return 85.0 - len(p) * 0.08

        # Ordered character subsequence match with boundary & consecutive run bonuses
        qi = 0
        score = 0.0
        consec = 0
        target = name if len(q) <= len(name) else p
        for idx, ch in enumerate(target):
            if qi < len(q) and ch == q[qi]:
                qi += 1
                consec += 1
                boundary = idx == 0 or target[idx - 1] in "/\\_-. "
                score += 6.0 + consec * 2.5 + (8.0 if boundary else 0.0)
            else:
                consec = 0
        if qi == len(q):
            return max(1.0, score - len(target) * 0.08)

        # Fallback: subsequence against full relative path
        if target is name:
            qi = 0
            score = 0.0
            consec = 0
            for idx, ch in enumerate(p):
                if qi < len(q) and ch == q[qi]:
                    qi += 1
                    consec += 1
                    boundary = idx == 0 or p[idx - 1] in "/\\_-. "
                    score += 4.5 + consec * 2.0 + (6.0 if boundary else 0.0)
                else:
                    consec = 0
            if qi == len(q):
                return max(1.0, score - len(p) * 0.10)
        return 0.0

    @staticmethod
    def _run_readonly_git_query(pattern: str, root: Path, max_hits: int) -> dict[str, Any]:
        """Execute a strictly read-only git subcommand (`status`, `log`, `diff`, `branch`, `show`)."""
        import shlex

        allowed_sub = {"status", "log", "diff", "branch", "show", "rev-parse"}
        blocked_flags = {"--exec", "--upload-pack", "--receive-pack", "-c", "--output", "--ext-diff"}
        raw = pattern.strip()
        if raw.lower().startswith("git "):
            raw = raw[4:].strip()
        try:
            tokens = shlex.split(raw) if raw else ["status", "-sb"]
        except ValueError as exc:
            return {"pattern": pattern, "type": "git", "error": f"Invalid git query syntax: {exc}"}
        if not tokens:
            tokens = ["status", "-sb"]
        sub = tokens[0].lower()
        if sub not in allowed_sub:
            return {
                "pattern": pattern,
                "type": "git",
                "error": f"Blocked non-read-only git subcommand `{sub}` (allowed: {', '.join(sorted(allowed_sub))}).",
            }
        if any(tok in blocked_flags or tok.startswith(("--output=", "--exec=")) for tok in tokens[1:]):
            return {"pattern": pattern, "type": "git", "error": "Blocked unsafe git flag."}

        git_exe = shutil.which("git")
        if not git_exe:
            return {"pattern": pattern, "type": "git", "error": "git binary not found in PATH."}
        try:
            creationflags = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
            proc = subprocess.run(
                [git_exe, "-c", "core.hooksPath=_disabled_", *tokens],
                cwd=str(root),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=6,
                check=False,
                creationflags=creationflags,
            )
            combined = (proc.stdout or "") + ("\n" + proc.stderr if proc.stderr else "")
            compressed, _ = compress_semantic_cli(f"git {' '.join(tokens)}", combined, proc.returncode, max_bytes=2600)
            lines = [ln for ln in redact_secrets(compressed).splitlines() if ln.strip()][: max(10, max_hits)]
            return {"pattern": pattern, "type": "git", "exit_code": proc.returncode, "matches": lines}
        except subprocess.TimeoutExpired:
            return {"pattern": pattern, "type": "git", "error": "git query timed out (6s)."}
        except Exception as exc:
            return {"pattern": pattern, "type": "git", "error": str(exc)}

    def batch_search(
        self,
        queries: Any,
        cwd: str | None = None,
        conversation_id: str | None = None,
        max_chars: int = 8_500,
    ) -> dict[str, Any]:
        """Run up to 20 concurrent text/regex/symbol/related/glob/fuzzy/git queries (agy-fast v0.3.5 + FTS5 vault)."""
        from core.agy_fast import run_batch_search

        protect_secrets = bool(self.get_settings().get("protect_secrets", True))
        out = run_batch_search(
            queries=queries,
            cwd=cwd,
            max_chars=max_chars,
            redactor=redact_secrets,
            secret_checker=(is_sensitive_file if protect_secrets else None),
        )
        if out.get("is_error"):
            return {"formatted": out["text"], "text": out["text"], "query_count": 0, "is_error": True}

        capped = out["formatted"]
        if out.get("truncated"):
            try:
                v_res = self.ctx_index(
                    text=out.get("raw_json") or capped,
                    label=f"batch_search:{out['query_count']}q",
                    conversation_id=conversation_id,
                )
                v_note = f" [vault:`{v_res['source_id']}`]"
                if len((capped + v_note).encode("utf-8")) <= MAX_INLINE_UTF8_BYTES:
                    capped += v_note
            except Exception:
                pass
        raw_scanned = int(out.get("raw_scanned_bytes") or 0)
        if conversation_id and raw_scanned > len(capped.encode("utf-8")):
            self.record_saving(conversation_id, "batch_search", min(raw_scanned, 65536), f"{out['query_count']} queries")
        return {
            "formatted": capped,
            "text": out["text"],
            "results": out["results"],
            "query_count": out["query_count"],
            "spill": out.get("spill"),
            "is_error": False,
        }

    @staticmethod
    def _diagnose_target_mismatch(content: str, target: str) -> str:
        """Give actionable indentation / whitespace mismatch diagnostics when a hunk target is not found."""
        t_lines = [ln for ln in target.splitlines() if ln.strip()]
        if not t_lines:
            return "target is empty or whitespace-only"
        first_stripped = t_lines[0].strip()
        c_lines = content.splitlines()
        near_hits: list[int] = []
        for idx, cl in enumerate(c_lines, 1):
            if cl.strip() == first_stripped:
                near_hits.append(idx)
                if len(near_hits) >= 3:
                    break
        if near_hits:
            ln0 = c_lines[near_hits[0] - 1]
            t0 = t_lines[0]
            file_uses_tabs = ln0.startswith("\t")
            target_uses_tabs = t0.startswith("\t")
            if file_uses_tabs != target_uses_tabs:
                kind = "tab-vs-space indentation mismatch"
            else:
                kind = "leading whitespace or trailing-context mismatch"
            return f"exact target not found; likely {kind} near line {near_hits[0]} (stripped first line matched at lines {near_hits})"
        return "exact target not found in file"

    @staticmethod
    def _norm_ws_path(p: str | None) -> str:
        s = str(p or "").strip().replace("\\", "/")
        if not s:
            return ""
        try:
            s = str(Path(os.path.expanduser(s)).resolve()).replace("\\", "/")
        except Exception:
            pass
        s = s.rstrip("/")
        return s.lower() if os.name == "nt" else s

    @staticmethod
    def _is_empty_cid(cid: str | None) -> bool:
        return not cid or str(cid).strip() in ("", "__empty__", "__none__", "__new__")

    def _record_edit_wal(
        self,
        conversation_id: str,
        workspace_root: str,
        planned_writes: list[dict[str, Any]],
        status: str = "committed",
    ) -> str:
        """Persist exact pre-edit bytes and post-edit sha256 fingerprints in SQLite WAL."""
        import base64
        import secrets as _secrets

        now_iso = datetime.now(timezone.utc).replace(microsecond=0).isoformat()
        wal_id = f"wal_{int(time.time() * 1000) % 10_000_000:07d}_{os.getpid() % 1000:03d}_{_secrets.token_hex(3)}"
        entries = []
        for item in planned_writes:
            orig_bytes = item.get("orig_bytes") or b""
            out_bytes = item.get("out_bytes")
            after_sha = str(item.get("after_sha256") or "")
            if not after_sha and isinstance(out_bytes, (bytes, bytearray)):
                after_sha = hashlib.sha256(bytes(out_bytes)).hexdigest()
            orig_sha = str(item.get("orig_sha256") or "")
            if not orig_sha and item.get("existed", True):
                orig_sha = hashlib.sha256(orig_bytes).hexdigest()
            write_target = str(item.get("write_target") or item["path"]).replace("\\", "/")
            entries.append(
                {
                    "path": str(item["path"]).replace("\\", "/"),
                    "write_target": write_target,
                    "is_symlink": bool(item.get("is_symlink", False)),
                    "rel": item["rel"],
                    "existed": bool(item.get("existed", True)),
                    "orig_mode": int(item["orig_mode"]),
                    "orig_b64": base64.b64encode(orig_bytes).decode("ascii"),
                    "orig_sha256": orig_sha,
                    "after_sha256": after_sha,
                }
            )
        payload_gz = gzip.compress(json.dumps(entries, separators=(",", ":")).encode("utf-8"))
        files_meta = json.dumps([item["rel"] for item in planned_writes], ensure_ascii=False)
        wal_status = status if status in ("prepared", "committed", "partial", "aborted", "legacy") else "committed"
        with self.store._connect() as conn:
            conn.execute(
                """
                INSERT INTO edit_wal (wal_id, conversation_id, workspace_root, files_json, payload_gzip, rolled_back, created_at, status, items_json)
                VALUES (?, ?, ?, ?, ?, 0, ?, ?, '')
                """,
                (wal_id, conversation_id or "", workspace_root, files_meta, payload_gz, now_iso, wal_status),
            )
            # Retain latest 25 WAL checkpoints to keep SQLite compact
            conn.execute(
                """
                DELETE FROM edit_wal WHERE wal_id NOT IN (
                    SELECT wal_id FROM edit_wal ORDER BY created_at DESC LIMIT 25
                )
                """
            )
        return wal_id

    def _update_edit_wal_status(
        self,
        wal_id: str,
        status: str,
        item_states: list[dict[str, Any]] | None = None,
    ) -> None:
        wal_status = status if status in ("prepared", "committed", "partial", "aborted", "legacy") else "partial"
        items_json = json.dumps(item_states or [], ensure_ascii=False)
        with self.store._connect() as conn:
            conn.execute(
                "UPDATE edit_wal SET status = ?, items_json = ? WHERE wal_id = ?",
                (wal_status, items_json, wal_id),
            )

    def list_edit_wal(
        self,
        conversation_id: str | None = None,
        limit: int = 5,
        scope: str = "session",
        workspace_root: str | None = None,
    ) -> list[dict[str, Any]]:
        """List recent `apply_edits` WAL snapshots strictly scoped by session (or explicit `scope='global'`)."""
        lim = max(1, min(25, int(limit)))
        norm_ws = self._norm_ws_path(workspace_root) if workspace_root else ""
        with self.store._connect() as conn:
            if scope == "global":
                rows = conn.execute(
                    """
                    SELECT wal_id, conversation_id, workspace_root, files_json, rolled_back, created_at, status
                    FROM edit_wal
                    ORDER BY created_at DESC LIMIT ?
                    """,
                    (lim,),
                ).fetchall()
            else:
                if self._is_empty_cid(conversation_id):
                    return []
                rows = conn.execute(
                    """
                    SELECT wal_id, conversation_id, workspace_root, files_json, rolled_back, created_at, status
                    FROM edit_wal
                    WHERE conversation_id = ?
                    ORDER BY created_at DESC LIMIT ?
                    """,
                    (str(conversation_id).strip(), lim * 2 if norm_ws else lim),
                ).fetchall()
        out: list[dict[str, Any]] = []
        for r in rows:
            row_ws = str(r["workspace_root"] or "")
            if norm_ws and self._norm_ws_path(row_ws) != norm_ws:
                continue
            try:
                files = json.loads(r["files_json"] or "[]")
            except Exception:
                files = []
            if not isinstance(files, list):
                files = []
            raw_status = str(r["status"] or "legacy") if "status" in r.keys() else "legacy"
            out.append(
                {
                    "wal_id": str(r["wal_id"]),
                    "conversation_id": str(r["conversation_id"] or ""),
                    "workspace_root": row_ws,
                    "files": [str(f) for f in files[:8]],
                    "file_count": len(files),
                    "rolled_back": bool(int(r["rolled_back"] or 0)),
                    "status": raw_status,
                    "created_at": str(r["created_at"] or ""),
                }
            )
            if len(out) >= lim:
                break
        return out

    def add_force_skeleton_path(self, raw_path: str) -> dict[str, Any]:
        """Add a file path/suffix to `force_skeleton_paths` (capped at 30 entries)."""
        norm = str(raw_path or "").replace("\\", "/").strip()
        if not norm:
            return {"ok": False, "error": "empty path"}
        cfg = self.get_settings()
        cur = [str(x).replace("\\", "/").strip() for x in (cfg.get("force_skeleton_paths") or []) if str(x).strip()]
        if norm not in cur:
            cur.append(norm)
        cur = cur[-30:]
        self.update_settings({"force_skeleton_paths": cur})
        return {"ok": True, "path": norm, "force_skeleton_paths": cur}

    def remove_force_skeleton_path(self, raw_path: str) -> dict[str, Any]:
        norm = str(raw_path or "").replace("\\", "/").strip()
        cfg = self.get_settings()
        cur = [str(x).replace("\\", "/").strip() for x in (cfg.get("force_skeleton_paths") or []) if str(x).strip() and str(x).replace("\\", "/").strip() != norm]
        self.update_settings({"force_skeleton_paths": cur})
        return {"ok": True, "path": norm, "force_skeleton_paths": cur}

    def record_auto_lesson(
        self,
        *,
        conversation_id: str,
        workspace_key: str,
        symptom: str,
        fix_hint: str,
        file_hint: str = "",
    ) -> dict[str, Any] | None:
        """Persist a deduplicated 1-line fail->fix lesson card and index it into FTS5 vault."""
        sym = " ".join(str(symptom or "").split())[:180]
        fix = " ".join(str(fix_hint or "").split())[:180]
        fhint = str(file_hint or "").replace("\\", "/").strip()[:160]
        if not sym or not fix:
            return None
        sig = content_sha256(f"{workspace_key}|{sym.lower()}|{fhint.lower()}")[:16]
        now = datetime.now(timezone.utc).replace(microsecond=0).isoformat()
        with self.store._connect() as conn:
            row = conn.execute(
                "SELECT lesson_id, hit_count FROM auto_lessons WHERE signature = ?",
                (sig,),
            ).fetchone()
            if row:
                lid = str(row["lesson_id"])
                hits = int(row["hit_count"] or 1) + 1
                conn.execute(
                    "UPDATE auto_lessons SET fix_hint = ?, hit_count = ?, updated_at = ? WHERE lesson_id = ?",
                    (fix, hits, now, lid),
                )
            else:
                lid = f"lsn_{sig[:10]}"
                hits = 1
                conn.execute(
                    """
                    INSERT INTO auto_lessons (lesson_id, workspace_key, signature, symptom, fix_hint, file_hint, hit_count, created_at, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, 1, ?, ?)
                    """,
                    (lid, workspace_key or "", sig, sym, fix, fhint, now, now),
                )
                # Keep table bounded to 80 newest lessons
                conn.execute(
                    """
                    DELETE FROM auto_lessons WHERE lesson_id NOT IN (
                        SELECT lesson_id FROM auto_lessons ORDER BY updated_at DESC LIMIT 80
                    )
                    """
                )
        try:
            self.ctx_index(
                text=f"[Lesson {lid}] {sym} -> {fix}" + (f" (file: {fhint})" if fhint else ""),
                label="lesson",
                conversation_id=conversation_id,
                workspace_key=workspace_key,
            )
        except Exception:
            pass
        return {"lesson_id": lid, "symptom": sym, "fix_hint": fix, "file_hint": fhint, "hit_count": hits}

    def list_auto_lessons(self, workspace_key: str = "", limit: int = 5) -> list[dict[str, Any]]:
        lim = max(1, min(20, int(limit)))
        with self.store._connect() as conn:
            if workspace_key:
                rows = conn.execute(
                    """
                    SELECT lesson_id, workspace_key, symptom, fix_hint, file_hint, hit_count, updated_at
                    FROM auto_lessons
                    WHERE workspace_key = ? OR workspace_key = ''
                    ORDER BY updated_at DESC LIMIT ?
                    """,
                    (workspace_key, lim),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT lesson_id, workspace_key, symptom, fix_hint, file_hint, hit_count, updated_at
                    FROM auto_lessons
                    ORDER BY updated_at DESC LIMIT ?
                    """,
                    (lim,),
                ).fetchall()
        return [dict(r) for r in rows]

    def get_bloat_top5(self, conversation_id: str | None) -> list[dict[str, Any]]:
        """Aggregate Top-5 token consumers (files / commands / heavy tool calls) for the active session."""
        if not conversation_id or conversation_id in ("__empty__", "__none__", "__new__"):
            return []
        cfg = self.get_settings()
        pinned_set = {str(x).replace("\\", "/").strip() for x in (cfg.get("force_skeleton_paths") or []) if str(x).strip()}
        buckets: dict[str, dict[str, Any]] = {}
        with self.store._connect() as conn:
            tel_rows = conn.execute(
                """
                SELECT tool_name, approx_tokens, summary
                FROM tool_telemetry
                WHERE conversation_id = ?
                ORDER BY id DESC LIMIT 400
                """,
                (conversation_id,),
            ).fetchall()
            fr_rows = conn.execute(
                """
                SELECT file_path, size_bytes, strike_count
                FROM file_reads
                WHERE conversation_id = ?
                ORDER BY size_bytes DESC LIMIT 40
                """,
                (conversation_id,),
            ).fetchall()

        for r in tel_rows:
            tname = str(r["tool_name"] or "tool")
            tok = int(r["approx_tokens"] or 0)
            summary = str(r["summary"] or "")
            target = ""
            try:
                parsed = json.loads(summary) if summary.startswith("{") else {}
                if isinstance(parsed, dict):
                    target = str(parsed.get("Path") or parsed.get("TargetFile") or parsed.get("CommandLine") or parsed.get("pattern") or "")
            except Exception:
                target = ""
            if not target:
                m_path = re.search(r'"(?:Path|TargetFile)"\s*:\s*"([^"]+)"', summary)
                m_cmd = re.search(r'"CommandLine"\s*:\s*"([^"]+)"', summary)
                target = m_path.group(1) if m_path else (m_cmd.group(1) if m_cmd else summary[:60])
            target_norm = target.replace("\\", "/").strip()
            short_lbl = Path(target_norm).name if tname in ("read_file", "view_file", "edit_file", "write_file") and target_norm else (target_norm[:48] or tname)
            key = f"{tname}|{short_lbl}"
            ent = buckets.setdefault(
                key,
                {
                    "tool_name": tname,
                    "label": short_lbl,
                    "path": target_norm if tname in ("read_file", "view_file") else "",
                    "approx_tokens": 0,
                    "hits": 0,
                    "can_skeleton": tname in ("read_file", "view_file") and bool(target_norm),
                    "pinned": any(p in target_norm for p in pinned_set) if target_norm else False,
                },
            )
            ent["approx_tokens"] += tok
            ent["hits"] += 1

        for r in fr_rows:
            fp = str(r["file_path"] or "").replace("\\", "/")
            sz_tok = max(1, int(round(int(r["size_bytes"] or 0) / 3.8)))
            strikes = max(1, int(r["strike_count"] or 1))
            short_lbl = Path(fp).name or fp[-40:]
            key = f"read_file|{short_lbl}"
            if key not in buckets:
                buckets[key] = {
                    "tool_name": "read_file",
                    "label": short_lbl,
                    "path": fp,
                    "approx_tokens": sz_tok * strikes,
                    "hits": strikes,
                    "can_skeleton": True,
                    "pinned": any(p in fp for p in pinned_set) if fp else False,
                }
            else:
                buckets[key]["path"] = buckets[key]["path"] or fp
                buckets[key]["can_skeleton"] = True
                buckets[key]["pinned"] = any(p in fp for p in pinned_set) if fp else False
                buckets[key]["approx_tokens"] = max(buckets[key]["approx_tokens"], sz_tok)

        ranked = sorted(buckets.values(), key=lambda x: (-int(x["approx_tokens"]), -int(x["hits"]), x["label"]))
        return ranked[:5]

    def _validate_wal_row_scope(
        self,
        row: Any,
        conversation_id: str | None = None,
        workspace_root: str | None = None,
        require_scope: bool = False,
    ) -> dict[str, Any] | None:
        """Return scope_mismatch error dict if row does not belong to requested session/workspace."""
        row_cid = str(row["conversation_id"] or "").strip()
        req_cid = "" if self._is_empty_cid(conversation_id) else str(conversation_id).strip()
        if require_scope and not req_cid:
            return {
                "ok": False,
                "error_code": "scope_mismatch",
                "wal_id": str(row["wal_id"]),
                "error": "缺少当前会话标识，已拒绝执行回退。",
            }
        if req_cid:
            if row_cid != req_cid:
                return {
                    "ok": False,
                    "error_code": "scope_mismatch",
                    "wal_id": str(row["wal_id"]),
                    "error": f"快照 `{row['wal_id']}` 不属于当前会话，已拒绝回退。",
                }
        row_ws = self._norm_ws_path(row["workspace_root"])
        req_ws = self._norm_ws_path(workspace_root)
        if req_ws and row_ws and req_ws != row_ws:
            return {
                "ok": False,
                "error_code": "scope_mismatch",
                "wal_id": str(row["wal_id"]),
                "error": f"快照 `{row['wal_id']}` 工作区与当前目录不匹配，已拒绝回退。",
            }
        return None

    def _classify_wal_entries(self, entries: list[dict[str, Any]]) -> dict[str, Any]:
        """Read-only inspection classifying each WAL entry against current disk content."""
        restore: list[dict[str, Any]] = []
        delete: list[dict[str, Any]] = []
        changed: list[dict[str, Any]] = []
        missing: list[dict[str, Any]] = []
        unknown: list[dict[str, Any]] = []
        for ent in entries:
            fp_raw = str(ent.get("write_target") or ent.get("path") or "")
            fp = Path(fp_raw)
            rel = str(ent.get("rel") or fp.name)
            existed = bool(ent.get("existed", True))
            after_sha = str(ent.get("after_sha256") or "").strip().lower()
            is_symlink = bool(ent.get("is_symlink", False)) or fp.is_symlink()
            info: dict[str, Any] = {
                "rel": rel,
                "path": fp_raw.replace("\\", "/"),
                "existed": existed,
                "is_symlink": is_symlink,
                "expected_sha256": after_sha,
            }
            if not after_sha:
                info["reason"] = "旧快照缺少写后指纹，仅支持预览或另存副本。"
                try:
                    if fp.exists() and fp.is_file():
                        info["current_sha256"] = hashlib.sha256(fp.read_bytes()).hexdigest()
                except OSError as exc:
                    info["read_error"] = str(exc)
                unknown.append(info)
                continue
            if not fp.exists():
                info["current_sha256"] = ""
                info["reason"] = "文件已不存在（无法核对写后内容）" if existed else "新建文件已不存在"
                missing.append(info)
                continue
            try:
                cur_bytes = fp.read_bytes()
                cur_sha = hashlib.sha256(cur_bytes).hexdigest()
            except OSError as exc:
                info["reason"] = f"读取当前文件失败: {exc}"
                unknown.append(info)
                continue
            info["current_sha256"] = cur_sha
            if cur_sha == after_sha:
                if existed:
                    restore.append(info)
                else:
                    delete.append(info)
            else:
                info["reason"] = "文件在 AI 编辑后被继续修改（指纹不一致）"
                changed.append(info)
        has_conflicts = bool(changed or unknown or any(m.get("existed", True) for m in missing))
        return {
            "restore": restore,
            "delete": delete,
            "changed": changed,
            "missing": missing,
            "unknown": unknown,
            "has_conflicts": has_conflicts,
            "is_legacy": any(not str(e.get("after_sha256") or "").strip() for e in entries),
        }

    def _fetch_wal_row(
        self,
        wal_id: str | None = None,
        conversation_id: str | None = None,
        workspace_root: str | None = None,
        require_scope: bool = False,
    ) -> tuple[Any | None, dict[str, Any] | None]:
        wid = str(wal_id or "").strip()
        req_cid = "" if self._is_empty_cid(conversation_id) else str(conversation_id).strip()
        if not wid and not req_cid:
            return None, {
                "ok": False,
                "error_code": "scope_required",
                "error": "无会话模式下必须同时指定 wal_id 和 workspace_root，禁止自动选择全局最近快照。",
            }
        with self.store._connect() as conn:
            if wid:
                row = conn.execute("SELECT * FROM edit_wal WHERE wal_id = ?", (wid,)).fetchone()
            else:
                row = conn.execute(
                    "SELECT * FROM edit_wal WHERE conversation_id = ? AND rolled_back = 0 ORDER BY created_at DESC LIMIT 1",
                    (req_cid,),
                ).fetchone()
        if not row:
            return None, {
                "ok": False,
                "error_code": "not_found",
                "error": f"No active WAL entry found{f' for `{wid}`' if wid else ''}.",
            }
        # In un-scoped CLI mode with wal_id, require explicit workspace_root
        if wid and not req_cid and not workspace_root:
            return None, {
                "ok": False,
                "error_code": "scope_required",
                "wal_id": str(row["wal_id"]),
                "error": "无会话模式下回退必须明确指定 workspace_root。",
            }
        scope_err = self._validate_wal_row_scope(
            row,
            conversation_id=conversation_id,
            workspace_root=workspace_root,
            require_scope=require_scope,
        )
        if scope_err:
            return None, scope_err
        return row, None

    def preview_rollback_apply_edits(
        self,
        wal_id: str | None = None,
        conversation_id: str | None = None,
        workspace_root: str | None = None,
        require_scope: bool = False,
    ) -> dict[str, Any]:
        """Read-only rollback preview checking session/workspace scope and post-edit conflicts."""
        row, err = self._fetch_wal_row(
            wal_id=wal_id,
            conversation_id=conversation_id,
            workspace_root=workspace_root,
            require_scope=require_scope,
        )
        if err:
            return err
        raw_status = str(row["status"] or "legacy") if "status" in row.keys() else "legacy"
        if int(row["rolled_back"] or 0):
            return {
                "ok": False,
                "error_code": "already_rolled_back",
                "wal_id": str(row["wal_id"]),
                "status": raw_status,
                "error": f"WAL `{row['wal_id']}` was already rolled back.",
            }
        entries = json.loads(gzip.decompress(bytes(row["payload_gzip"])).decode("utf-8"))
        cls = self._classify_wal_entries(entries)
        incomplete_wal = raw_status in ("prepared", "aborted", "partial")
        can_rollback = (not cls["has_conflicts"]) and (not incomplete_wal) and (len(cls["restore"]) + len(cls["delete"]) > 0 or len(cls["missing"]) > 0)
        return {
            "ok": True,
            "wal_id": str(row["wal_id"]),
            "conversation_id": str(row["conversation_id"] or ""),
            "workspace_root": str(row["workspace_root"] or ""),
            "status": raw_status,
            "incomplete_wal": incomplete_wal,
            "can_rollback": can_rollback,
            "has_conflicts": cls["has_conflicts"],
            "is_legacy": cls["is_legacy"],
            "restore": cls["restore"],
            "delete": cls["delete"],
            "changed": cls["changed"],
            "missing": cls["missing"],
            "unknown": cls["unknown"],
            "summary": {
                "restore_count": len(cls["restore"]),
                "delete_count": len(cls["delete"]),
                "changed_count": len(cls["changed"]),
                "missing_count": len(cls["missing"]),
                "unknown_count": len(cls["unknown"]),
            },
            "note": "注意：外部进程在预览与确认之间并发修改文件仍存在极短时间窗口，确认时将再次逐文件校验指纹。",
        }

    def save_rollback_copy(
        self,
        wal_id: str,
        conversation_id: str | None = None,
        workspace_root: str | None = None,
        require_scope: bool = False,
    ) -> dict[str, Any]:
        """Safely export original bytes of a WAL snapshot to a side backup directory without overwriting live files."""
        import base64

        row, err = self._fetch_wal_row(
            wal_id=wal_id,
            conversation_id=conversation_id,
            workspace_root=workspace_root,
            require_scope=require_scope,
        )
        if err:
            return err
        ws_dir = Path(str(row["workspace_root"] or self.store.data_dir))
        backup_root = ws_dir / ".bili_wal_backups" / str(row["wal_id"])
        entries = json.loads(gzip.decompress(bytes(row["payload_gzip"])).decode("utf-8"))
        saved: list[str] = []
        for ent in entries:
            if not ent.get("existed", True):
                continue
            rel = str(ent.get("rel") or Path(ent["path"]).name).replace("\\", "/").lstrip("/")
            if ".." in Path(rel).parts:
                rel = Path(rel).name
            dest = backup_root / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(base64.b64decode(ent["orig_b64"].encode("ascii")))
            saved.append(rel)
        return {
            "ok": True,
            "wal_id": str(row["wal_id"]),
            "backup_dir": str(backup_root).replace("\\", "/"),
            "saved_files": saved,
        }

    def rollback_apply_edits(
        self,
        wal_id: str | None = None,
        conversation_id: str | None = None,
        workspace_root: str | None = None,
        require_scope: bool = False,
    ) -> dict[str, Any]:
        """Atomically restore all files from a verified WAL snapshot with conflict protection & compensation."""
        import base64

        row, err = self._fetch_wal_row(
            wal_id=wal_id,
            conversation_id=conversation_id,
            workspace_root=workspace_root,
            require_scope=require_scope,
        )
        if err:
            return err
        raw_status = str(row["status"] or "legacy") if "status" in row.keys() else "legacy"
        if int(row["rolled_back"] or 0):
            return {
                "ok": False,
                "error_code": "already_rolled_back",
                "wal_id": str(row["wal_id"]),
                "error": f"WAL `{row['wal_id']}` was already rolled back.",
            }
        if raw_status in ("prepared", "aborted", "partial"):
            return {
                "ok": False,
                "error_code": "incomplete_wal",
                "wal_id": str(row["wal_id"]),
                "status": raw_status,
                "error": f"WAL `{row['wal_id']}` 状态为 `{raw_status}`（未完整提交），禁止直接回退，请先预览或另存副本。",
            }

        entries = json.loads(gzip.decompress(bytes(row["payload_gzip"])).decode("utf-8"))
        # Re-read and verify ALL files right before touching disk
        cls = self._classify_wal_entries(entries)
        if cls["has_conflicts"]:
            code = "legacy_snapshot" if cls["is_legacy"] else "conflict_detected"
            return {
                "ok": False,
                "error_code": code,
                "wal_id": str(row["wal_id"]),
                "error": (
                    "旧快照缺少写后指纹，仅允许预览或另存副本，已中止覆盖。"
                    if cls["is_legacy"]
                    else "检测到部分文件在 AI 编辑后被修改或缺失，已整批中止回退以保护您的改动。"
                ),
                "preview": {
                    "restore": cls["restore"],
                    "delete": cls["delete"],
                    "changed": cls["changed"],
                    "missing": cls["missing"],
                    "unknown": cls["unknown"],
                },
            }

        # Stage current content for every file before applying rollback (enables mid-batch compensation)
        staged: list[dict[str, Any]] = []
        for ent in entries:
            fp = Path(str(ent.get("write_target") or ent["path"]))
            cur_existed = fp.exists()
            cur_bytes = b""
            cur_mode = 0o644
            if cur_existed:
                try:
                    cur_bytes = fp.read_bytes()
                    cur_mode = fp.stat().st_mode
                except OSError as exc:
                    return {
                        "ok": False,
                        "error_code": "stage_failed",
                        "wal_id": str(row["wal_id"]),
                        "error": f"暂存当前文件 `{ent.get('rel') or fp.name}` 失败，已中止回退: {exc}",
                    }
            staged.append(
                {
                    "ent": ent,
                    "fp": fp,
                    "rel": str(ent.get("rel") or fp.name),
                    "cur_existed": cur_existed,
                    "cur_bytes": cur_bytes,
                    "cur_mode": cur_mode,
                }
            )

        applied: list[dict[str, Any]] = []
        failed_items: list[dict[str, Any]] = []
        for st_item in staged:
            ent = st_item["ent"]
            fp: Path = st_item["fp"]
            rel = st_item["rel"]
            try:
                if not ent.get("existed", True):
                    if fp.exists():
                        fp.unlink()
                else:
                    orig_bytes = base64.b64decode(ent["orig_b64"].encode("ascii"))
                    fp.parent.mkdir(parents=True, exist_ok=True)
                    tmp_path = fp.with_name(f".{fp.name}.bili_undo_{os.getpid()}")
                    try:
                        tmp_path.write_bytes(orig_bytes)
                        try:
                            os.chmod(tmp_path, int(ent.get("orig_mode", 0o644)))
                        except OSError:
                            pass
                        os.replace(str(tmp_path), str(fp))
                    finally:
                        if tmp_path.exists():
                            try:
                                tmp_path.unlink()
                            except OSError:
                                pass
                applied.append(st_item)
            except Exception as exc:
                failed_items.append({"rel": rel, "error": str(exc)})
                break

        if failed_items:
            compensated: list[str] = []
            unrecovered: list[str] = []
            for prev in reversed(applied):
                fp = prev["fp"]
                try:
                    if not prev["cur_existed"]:
                        if fp.exists():
                            fp.unlink()
                    else:
                        fp.parent.mkdir(parents=True, exist_ok=True)
                        ctmp = fp.with_name(f".{fp.name}.bili_rbcomp_{os.getpid()}")
                        try:
                            ctmp.write_bytes(prev["cur_bytes"])
                            try:
                                os.chmod(ctmp, int(prev["cur_mode"]))
                            except OSError:
                                pass
                            os.replace(str(ctmp), str(fp))
                        finally:
                            if ctmp.exists():
                                try:
                                    ctmp.unlink()
                                except OSError:
                                    pass
                    compensated.append(prev["rel"])
                except Exception as cexc:
                    unrecovered.append(f"{prev['rel']}: {cexc}")
            return {
                "ok": False,
                "error_code": "rollback_failed",
                "wal_id": str(row["wal_id"]),
                "error": f"回退中途失败（{failed_items[0]['rel']}: {failed_items[0]['error']}），未标记为已回退。",
                "files_restored": 0,
                "failed_items": failed_items,
                "compensated_items": compensated,
                "unrecovered_items": unrecovered,
            }

        restored: list[str] = []
        cid_eff = str(row["conversation_id"] or "")
        for st_item in applied:
            ent = st_item["ent"]
            if cid_eff:
                self.invalidate_file_read(cid_eff, ent["path"])
            restored.append(st_item["rel"])

        with self.store._connect() as conn:
            conn.execute("UPDATE edit_wal SET rolled_back = 1 WHERE wal_id = ?", (row["wal_id"],))

        return {
            "ok": True,
            "wal_id": str(row["wal_id"]),
            "files_restored": len(restored),
            "files": restored,
            "note": "外部并发写入仍存在极短时间窗口",
        }

    def apply_edits(
        self,
        edits: Any = None,
        cwd: str | None = None,
        dry_run: bool = False,
        best_effort: bool = False,
        diff: bool = False,
        verify: str | None = None,
        verify_timeout_sec: int = 60,
        max_verify_chars: int = 4000,
        conversation_id: str | None = None,
        rollback_id: str | None = None,
    ) -> dict[str, Any]:
        """Full agy-fast v0.3.5 apply_edits fused with Billion-Context WAL rollback, Secret Guard & Watchdog."""
        if rollback_id:
            return self.rollback_apply_edits(
                wal_id=rollback_id,
                conversation_id=conversation_id,
                workspace_root=cwd,
            )

        from core.agy_fast import run_apply_edits

        cfg = self.get_settings()
        protect_secrets = bool(cfg.get("protect_secrets", True))

        def _commit_wal(ws_root: str, planned: list[dict[str, Any]]) -> str:
            return self._record_edit_wal(conversation_id or "", ws_root, planned, status="prepared")

        def _update_wal(wid: str, status: str, item_states: list[dict[str, Any]]) -> None:
            self._update_edit_wal_status(wid, status, item_states)

        def _on_written(fp: Path) -> None:
            if conversation_id:
                norm_abs = str(fp).replace("\\", "/")
                self.invalidate_file_read(conversation_id, norm_abs)
                self.update_lease(conversation_id, phase="LLM_INFLIGHT", detail="apply_edits", modified_file=norm_abs)

        def _on_verify(passed: bool, rc: int) -> None:
            if conversation_id:
                self.update_lease(
                    conversation_id,
                    phase="LLM_INFLIGHT",
                    detail="apply_edits:verify",
                    last_test_status="PASS" if passed else f"FAIL (exit {rc})",
                )

        res = run_apply_edits(
            edits=edits,
            cwd=cwd,
            dry_run=dry_run,
            best_effort=best_effort,
            diff=diff,
            verify=verify,
            verify_timeout_sec=verify_timeout_sec,
            max_verify_chars=max_verify_chars,
            secret_checker=(is_sensitive_file if protect_secrets else None),
            binary_checker=is_binary_media_file,
            on_commit_wal=_commit_wal,
            on_update_wal=_update_wal,
            on_file_written=_on_written,
            on_verify_done=_on_verify,
        )
        mod_cnt = int(res.get("files_modified") or 0)
        if conversation_id and not dry_run and mod_cnt >= 2:
            self.record_saving(
                conversation_id,
                "apply_edits",
                (mod_cnt - 1) * 2400,
                f"{mod_cnt} files atomic batch",
            )
        return res

    def quick_outline(
        self,
        paths: Any,
        mode: str = "outline",
        cwd: str | None = None,
        max_chars: int = 8_500,
        conversation_id: str | None = None,
    ) -> dict[str, Any]:
        """Dedicated agy-fast quick_outline tool (18+ languages, outline or skeleton mode, <=40 files)."""
        from core.agy_fast import run_quick_outline

        protect_secrets = bool(self.get_settings().get("protect_secrets", True))
        res = run_quick_outline(
            paths=paths,
            mode=mode,
            cwd=cwd,
            max_chars=max_chars,
            secret_checker=(is_sensitive_file if protect_secrets else None),
            redactor=redact_secrets,
        )
        if not res.get("is_error") and conversation_id:
            raw_b = int(res.get("raw_bytes") or 0)
            ret_b = len(res["text"].encode("utf-8"))
            if raw_b > ret_b:
                self.record_saving(conversation_id, "quick_outline", raw_b - ret_b, f"mode={mode}")
        return res

    def read_slices(
        self,
        outlines: Any = None,
        slices: Any = None,
        cwd: str | None = None,
        conversation_id: str | None = None,
        repo_map: bool = False,
        max_files: int = 15,
        focus_query: str = "",
        symbols: Any = None,
        line_ranges: Any = None,
        max_chars: int = 8_500,
    ) -> str:
        """Full agy-fast read_slices (outlines, direct symbols, slices, lineRanges) + PageRank repo_map."""
        from core.agy_fast import run_read_slices

        base = Path(cwd or os.getcwd()).resolve()
        protect_secrets = bool(self.get_settings().get("protect_secrets", True))
        rmap_text: str | None = None
        rmap_raw = 0
        if repo_map:
            rmap = build_pagerank_repo_map(base, max_files=max_files, focus_query=focus_query, max_bytes=MAX_INLINE_UTF8_BYTES)
            rmap_raw = int(rmap.get("raw_bytes_represented") or 0)
            rmap_text = rmap["formatted"]

        res = run_read_slices(
            outlines=outlines,
            symbols=symbols,
            slices=slices,
            line_ranges=line_ranges,
            cwd=str(base),
            max_chars=max_chars,
            outline_mode="outline",
            uppercase_outline_header=True,
            repo_map_text=rmap_text,
            secret_checker=(is_sensitive_file if protect_secrets else None),
            redactor=redact_secrets,
        )
        text = res["text"]
        if res.get("truncated") and res.get("untruncated"):
            try:
                v_res = self.ctx_index(
                    text=res["untruncated"],
                    label="read_slices:overflow",
                    conversation_id=conversation_id,
                )
                v_note = f"\n... [Truncated; full output archived in FTS5 vault `{v_res['source_id']}` — query via search_context(scope='vault')]"
                if len((text + v_note).encode("utf-8")) <= MAX_INLINE_UTF8_BYTES:
                    text += v_note
                else:
                    text = truncate_utf8_safe(text, max_bytes=MAX_INLINE_UTF8_BYTES, suffix=v_note)
            except Exception:
                pass
        raw_total = int(res.get("raw_bytes") or 0) + rmap_raw
        ret_bytes = len(text.encode("utf-8"))
        if conversation_id and raw_total > ret_bytes:
            self.record_saving(conversation_id, "read_slices", raw_total - ret_bytes, "batched outlines/symbols/slices/repo_map")
        return text

    def run_checks(
        self,
        commands: Any,
        cwd: str | None = None,
        conversation_id: str | None = None,
        concurrency: int = 4,
        timeout_sec: int = 60,
        output_mode: str = "compact",
        fail_fast: bool = False,
        max_chars: int = 8_000,
    ) -> str:
        """Full agy-fast v0.3.5 concurrent run_checks (<=12 cmds, failFast, CI=1, error hydration, spill)."""
        from core.agy_fast import run_checks_fast

        res = run_checks_fast(
            commands=commands,
            cwd=cwd,
            concurrency=concurrency,
            timeout_sec=timeout_sec,
            output_mode=output_mode,
            fail_fast=fail_fast,
            max_chars=max_chars,
            redactor=redact_secrets,
        )
        if not res.get("is_error") and conversation_id:
            all_pass = bool(res.get("all_passed", False))
            failed_n = int(res.get("failed_count") or 0)
            total_n = int(res.get("total_count") or 0)
            self.update_lease(
                conversation_id,
                phase="LLM_INFLIGHT",
                last_test_status="PASS" if all_pass else f"FAIL ({failed_n}/{total_n})",
            )
            saved = int(res.get("saved_bytes") or 0)
            if saved > 0:
                self.record_saving(conversation_id, "run_checks", saved, f"{total_n} checks")
        return res["text"]

    # ------------------------------------------------------------------
    # Heading-Aware FTS5 Vault (`ctx_index`, `ctx_search`, `ctx_execute`, `ctx_purge`)
    # ------------------------------------------------------------------

    def ctx_index(
        self,
        path: str | None = None,
        url: str | None = None,
        text: str | None = None,
        label: str = "doc",
        conversation_id: str | None = None,
        workspace_key: str = "",
    ) -> dict[str, Any]:
        """Chunk long Markdown/docs/logs or SSRF-safe URLs by section into local FTS5 vault."""
        if url:
            safe_u = validate_public_url(url)
            req = urllib.request.Request(safe_u, headers={"User-Agent": "BillionContext-Vault/3.0"})
            with urllib.request.urlopen(req, timeout=10) as resp:
                raw_body = resp.read(2_000_000).decode("utf-8", errors="replace")
            origin = safe_u
        elif path:
            p = Path(path)
            if is_sensitive_file(str(p)) and self.get_settings().get("protect_secrets", True):
                raise ValueError(f"Refusing to index sensitive file: {p.name}")
            raw_body = p.read_text(encoding="utf-8", errors="replace")
            origin = str(p).replace("\\", "/")
        elif text:
            raw_body = text
            origin = f"inline:{label}"
        else:
            raise ValueError("Provide one of path, url, or text to ctx_index.")

        sanitized = redact_secrets(raw_body)
        chash = hashlib.sha256(sanitized.encode("utf-8")).hexdigest()[:16]
        source_id = f"src_{chash[:10]}"

        # Split by Markdown headings or ~1800-char paragraphs
        chunks: list[tuple[str, str]] = []
        cur_head = label
        cur_lines: list[str] = []
        cur_len = 0
        for ln in sanitized.splitlines():
            if re.match(r"^#{1,4}\s+\S", ln) and cur_lines:
                chunks.append((cur_head, "\n".join(cur_lines)))
                cur_head = ln.lstrip("#").strip()[:120]
                cur_lines = [ln]
                cur_len = len(ln)
            else:
                cur_lines.append(ln)
                cur_len += len(ln) + 1
                if cur_len >= 1800:
                    chunks.append((cur_head, "\n".join(cur_lines)))
                    cur_lines = []
                    cur_len = 0
        if cur_lines:
            chunks.append((cur_head, "\n".join(cur_lines)))

        now = datetime.now(timezone.utc).replace(microsecond=0).isoformat()
        with self.store._connect() as conn:
            existing = conn.execute("SELECT source_id, chunk_count FROM vault_sources WHERE source_id = ?", (source_id,)).fetchone()
            if existing:
                return {
                    "status": "DEDUP_REUSED",
                    "source_id": source_id,
                    "label": label,
                    "chunks": int(existing["chunk_count"]),
                    "total_bytes": len(sanitized.encode("utf-8")),
                }
            conn.execute(
                """
                INSERT INTO vault_sources (source_id, conversation_id, workspace_key, label, origin, content_hash, total_bytes, chunk_count, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (source_id, conversation_id or "", workspace_key, label, origin, chash, len(sanitized.encode("utf-8")), len(chunks), now),
            )
            for h, body in chunks:
                conn.execute(
                    "INSERT INTO vault_chunks (source_id, heading, body) VALUES (?, ?, ?)",
                    (source_id, h, body),
                )
                try:
                    conn.execute(
                        "INSERT INTO vault_fts (source_id, label, heading, body) VALUES (?, ?, ?, ?)",
                        (source_id, label, h, body),
                    )
                except sqlite3.OperationalError:
                    pass

        if conversation_id and len(sanitized.encode("utf-8")) > 4096:
            self.record_saving(conversation_id, "ctx_index", len(sanitized.encode("utf-8")) - 512, origin)

        return {
            "status": "INDEXED",
            "source_id": source_id,
            "label": label,
            "chunks": len(chunks),
            "total_bytes": len(sanitized.encode("utf-8")),
        }

    def ctx_vault_search(self, query: str, source_id: str | None = None, limit: int = 8) -> list[dict[str, Any]]:
        tokens = re.findall(r"[\w\u4e00-\u9fff\-./:]+", query)
        fts_q = " OR ".join('"' + t.replace('"', '""') + '"' for t in tokens[:10])
        rows: list[sqlite3.Row] = []
        with self.store._connect() as conn:
            if fts_q:
                try:
                    if source_id:
                        rows = conn.execute(
                            "SELECT source_id, label, heading, body FROM vault_fts WHERE source_id = ? AND vault_fts MATCH ? ORDER BY bm25(vault_fts) LIMIT ?",
                            (source_id, fts_q, limit),
                        ).fetchall()
                    else:
                        rows = conn.execute(
                            "SELECT source_id, label, heading, body FROM vault_fts WHERE vault_fts MATCH ? ORDER BY bm25(vault_fts) LIMIT ?",
                            (fts_q, limit),
                        ).fetchall()
                except sqlite3.OperationalError:
                    rows = []
            if not rows:
                like = f"%{query}%"
                rows = conn.execute(
                    "SELECT c.source_id, s.label, c.heading, c.body FROM vault_chunks c JOIN vault_sources s ON c.source_id = s.source_id WHERE c.body LIKE ? OR c.heading LIKE ? LIMIT ?",
                    (like, like, limit),
                ).fetchall()
        return [
            {
                "source_id": r["source_id"],
                "label": r["label"],
                "heading": r["heading"],
                "snippet": str(r["body"])[:650],
            }
            for r in rows
        ]

    def ctx_execute(
        self,
        code: str,
        language: str = "python",
        cwd: str | None = None,
        timeout_sec: int = 30,
        intent: str = "",
        conversation_id: str | None = None,
    ) -> dict[str, Any]:
        """Run a short local Python/PowerShell analysis script on huge logs/CSVs, returning <=8.8KB."""
        lang = language.lower()
        t_sec = max(1, min(120, int(timeout_sec)))
        if lang in ("python", "py"):
            cmd = [sys.executable, "-c", code]
        elif lang in ("powershell", "ps1", "pwsh"):
            cmd = ["powershell", "-NoProfile", "-Command", code]
        else:
            raise ValueError(f"Unsupported language '{language}'. Use 'python' or 'powershell'.")

        proc = subprocess.run(
            cmd,
            cwd=cwd or os.getcwd(),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=t_sec,
            check=False,
        )
        combined = (proc.stdout or "") + ("\n" + proc.stderr if proc.stderr else "")
        trimmed, saved = compress_cli_output(combined.strip(), exit_code=proc.returncode, max_bytes=MAX_INLINE_UTF8_BYTES)
        if conversation_id and saved > 0:
            self.record_saving(conversation_id, "ctx_execute", saved, intent or "sandbox script")
        return {
            "exit_code": proc.returncode,
            "output": trimmed,
            "saved_bytes": saved,
        }

    def ctx_purge(self, scope: str = "stale", conversation_id: str | None = None) -> dict[str, Any]:
        with self.store._connect() as conn:
            if scope == "all":
                c1 = conn.execute("DELETE FROM vault_sources").rowcount
                conn.execute("DELETE FROM vault_chunks")
                try:
                    conn.execute("DELETE FROM vault_fts")
                except sqlite3.OperationalError:
                    pass
                conn.execute("DELETE FROM file_reads")
                conn.execute("DELETE FROM file_snapshots")
                conn.execute("DELETE FROM cli_dedup_cache")
            elif scope == "transient" and conversation_id:
                c1 = 0
                for table in ("file_reads", "file_snapshots", "cli_dedup_cache"):
                    c1 += conn.execute(f"DELETE FROM {table} WHERE conversation_id=?", (conversation_id,)).rowcount
            elif scope == "session" and conversation_id:
                sids = [
                    r["source_id"]
                    for r in conn.execute("SELECT source_id FROM vault_sources WHERE conversation_id = ?", (conversation_id,)).fetchall()
                ]
                c1 = len(sids)
                for sid in sids:
                    conn.execute("DELETE FROM vault_sources WHERE source_id = ?", (sid,))
                    conn.execute("DELETE FROM vault_chunks WHERE source_id = ?", (sid,))
                    try:
                        conn.execute("DELETE FROM vault_fts WHERE source_id = ?", (sid,))
                    except sqlite3.OperationalError:
                        pass
                conn.execute("DELETE FROM file_reads WHERE conversation_id = ?", (conversation_id,))
                conn.execute("DELETE FROM file_snapshots WHERE conversation_id = ?", (conversation_id,))
                conn.execute("DELETE FROM cli_dedup_cache WHERE conversation_id = ?", (conversation_id,))
            else:
                cutoff = time.time() - 86400 * 7
                c1 = conn.execute("DELETE FROM file_reads WHERE last_read_at < ?", (cutoff,)).rowcount
                conn.execute("DELETE FROM file_snapshots WHERE updated_at < ?", (cutoff,))
                conn.execute("DELETE FROM cli_dedup_cache WHERE last_seen_at < ?", (cutoff,))
                conn.execute("DELETE FROM watchdog_leases WHERE updated_wall_ts < ?", (cutoff,))
        return {"status": "PURGED", "scope": scope, "removed_records": c1}


def acquire_nonblocking_file_lock(lock_path: Path) -> Any | None:
    """Acquire an OS-level non-blocking exclusive byte/file lock; return handle or None if busy."""
    try:
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        fh = open(lock_path, "a+b")
        try:
            fh.seek(0, os.SEEK_END)
            if fh.tell() == 0:
                fh.write(b"1")
                fh.flush()
            fh.seek(0)
            if sys.platform == "win32":
                import msvcrt

                msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            return fh
        except Exception:
            try:
                fh.close()
            except Exception:
                pass
            return None
    except Exception:
        return None


def release_nonblocking_file_lock(fh: Any | None) -> None:
    """Release an exclusive file lock handle acquired via `acquire_nonblocking_file_lock`."""
    if fh is None:
        return
    try:
        fh.seek(0)
        if sys.platform == "win32":
            import msvcrt

            msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
    except Exception:
        pass
    try:
        fh.close()
    except Exception:
        pass

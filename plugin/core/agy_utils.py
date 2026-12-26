"""Shared zero-dependency utilities ported from INK-Q/agy-fast v0.3.5.

Includes:
  - Boundary argument validation & coercion (JSON-string array compat, bare-string wrap,
    corrupted-literal circuit-breaker, 1-line validation examples)
  - Symbol shorthand splitter (`path::sym1,Cls.m` / `path#sym`)
  - Read-only multi-encoding text reader (UTF-8, BOM UTF-16 LE/BE, GB18030 fallback)
  - Private spill-on-overflow manager (2 MiB cap, 20-file FIFO rotation, 24h TTL)
  - Output filter, water-fill budget allocator, head-tail UTF-8 truncation,
    Pino/Bunyan/Maven/pytest collapsing, fatal signal & Windows NTSTATUS diagnostics
  - Automatic failure source-context hydrator (`hydrate_error_context`)
  - Non-interactive shell execution helpers (`CI=1`, watch-mode timeout hints,
    Windows redundant PowerShell unwrapping, clean process-tree cancellation)
"""

from __future__ import annotations

import base64
import json
import locale
import os
import re
import secrets
import shutil
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

DEFAULT_INLINE_MAX_BYTES = 8_800
MCP_CALL_BUDGET_SEC = 150

SPILL_MAX_FILE_BYTES = 2 * 1024 * 1024
SPILL_MAX_FILES = 20
SPILL_TTL_MS = 24 * 60 * 60 * 1000
SPILL_HARD_MIN_CONTENT_BYTES = 120
SPILL_DEFAULT_MIN_BODY_BYTES = 400
SPILL_MAX_FOOTER_SHARE = 0.35
SPILL_FILENAME_RE = re.compile(r"^spill-\d+-[a-z0-9_-]+-[0-9a-f]+\.txt$")

_DISABLED_VALUES = frozenset({"0", "off", "false", "no"})
_ENABLED_VALUES = frozenset({"1", "on", "true", "yes"})

TOOL_VALIDATION_EXAMPLES: dict[str, str] = {
    "batch_search": '{"queries":[{"type":"text","pattern":"foo","path":"src"}]}',
    "apply_edits": '{"edits":[{"path":"src/app.ts","hunks":[{"target":"old","replacement":"new"}]}]}',
    "read_slices": '{"outlines":["src/app.ts"],"lineRanges":["src/app.ts:1-60"]}',
    "read_slices_line_range": '{"lineRanges":["src/app.ts:1-60"]}',
    "read_slices_symbols": '{"symbols":["src/app.ts::main,MyClass.run"]}',
    "quick_outline": '{"paths":["src/app.ts"]}',
    "run_checks": '{"commands":[{"name":"test","command":"npm test"}]}',
}


def to_posix_path(p: str | Path) -> str:
    return str(p).replace("\\", "/")


def utf8_len(text: str) -> int:
    return len(text.encode("utf-8"))


def slice_utf8_bytes(text: str, max_bytes: int) -> str:
    if max_bytes <= 0:
        return ""
    raw = text.encode("utf-8")
    if len(raw) <= max_bytes:
        return text
    cut = raw[:max_bytes]
    while cut:
        try:
            return cut.decode("utf-8")
        except UnicodeDecodeError:
            cut = cut[:-1]
    return ""


def truncate_utf8_notice(text: str, max_bytes: int, suffix: str = "\n... [truncated]") -> str:
    if utf8_len(text) <= max_bytes:
        return text
    sb = utf8_len(suffix)
    if max_bytes <= sb + 4:
        return slice_utf8_bytes(text, max_bytes)
    body = slice_utf8_bytes(text, max_bytes - sb).rstrip("\r\n")
    return f"{body}{suffix}"


def truncate_head_tail_utf8(
    text: str,
    max_chars: int,
    max_bytes: int,
    marker_fmt: str = "\n... [truncated: omitted {omitted} chars; showing head + tail] ...\n",
) -> tuple[str, bool]:
    """Preserve BOTH root-cause head lines and trailing summary/stack tail within char & UTF-8 byte caps."""
    if len(text) <= max_chars and utf8_len(text) <= max_bytes:
        return text, False
    sample_marker = marker_fmt.format(omitted=max(1, len(text)))
    m_chars = len(sample_marker)
    m_bytes = utf8_len(sample_marker)
    avail_c = max(40, max_chars - m_chars)
    avail_b = max(40, max_bytes - m_bytes)
    # 55% head (first root-cause error), 45% tail (summary/final traceback)
    head_c = int(avail_c * 0.55)
    tail_c = avail_c - head_c
    head_b = int(avail_b * 0.55)
    tail_b = avail_b - head_b

    head = slice_utf8_bytes(text[:head_c], head_b)
    # Snap head to line boundary when reasonable
    nl_h = head.rfind("\n")
    if nl_h > len(head) * 0.5:
        head = head[:nl_h]

    tail_raw = text[-tail_c:] if tail_c > 0 else ""
    if utf8_len(tail_raw) > tail_b:
        # Trim from the front of tail_raw until it fits tail_b bytes
        enc = tail_raw.encode("utf-8")
        enc = enc[-tail_b:]
        while enc:
            try:
                tail_raw = enc.decode("utf-8")
                break
            except UnicodeDecodeError:
                enc = enc[1:]
    nl_t = tail_raw.find("\n")
    if 0 <= nl_t < len(tail_raw) * 0.45:
        tail_raw = tail_raw[nl_t + 1 :]

    omitted = max(1, len(text) - len(head) - len(tail_raw))
    marker = marker_fmt.format(omitted=omitted)
    combined = f"{head}{marker}{tail_raw}"
    if len(combined) > max_chars or utf8_len(combined) > max_bytes:
        combined = truncate_utf8_notice(combined, min(max_bytes, max_chars * 4), "\n... [truncated]")
        if len(combined) > max_chars:
            combined = combined[: max(0, max_chars - 16)] + "\n... [truncated]"
    return combined, True


# ---------------------------------------------------------------------------
# Argument validation & coercion (arg-validation.ts parity)
# ---------------------------------------------------------------------------

def describe_value_type(value: Any) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return f"boolean ({str(value).lower()})"
    if isinstance(value, list):
        return f"array (len={len(value)})"
    if isinstance(value, (int, float)):
        return f"number ({value})"
    if isinstance(value, str):
        return f"string (len={len(value)})"
    if isinstance(value, dict):
        return "object"
    return type(value).__name__


def with_validation_example(message: str, example_json: str) -> str:
    return f"{message}\nExample: {example_json}"


def parse_maybe_json_array(value: Any) -> dict[str, Any]:
    """Accept native list or stringified JSON array; detect corrupted boolean/null literals."""
    if value is None:
        return {"ok": False, "kind": "corrupted_literal", "detail": "null", "value": None}
    if isinstance(value, bool):
        return {"ok": False, "kind": "corrupted_literal", "detail": describe_value_type(value), "value": value}
    if isinstance(value, list):
        return {"ok": True, "value": value}
    if isinstance(value, str):
        trimmed = value.strip()
        if not trimmed:
            return {"ok": False, "kind": "wrong_type", "detail": "empty string"}
        try:
            parsed = json.loads(trimmed)
        except Exception as exc:
            return {"ok": False, "kind": "invalid_json", "detail": str(exc)}
        if isinstance(parsed, list):
            return {"ok": True, "value": parsed}
        if parsed is None or isinstance(parsed, bool):
            return {"ok": False, "kind": "corrupted_literal", "detail": describe_value_type(parsed), "value": parsed}
        return {
            "ok": False,
            "kind": "invalid_json",
            "detail": f"decoded to {describe_value_type(parsed)} instead of a JSON array",
        }
    return {"ok": False, "kind": "wrong_type", "detail": describe_value_type(value)}


def parse_maybe_string_or_json_array(value: Any) -> dict[str, Any]:
    """Accept native list, stringified JSON array, or clean bare single string (wrapped in 1-elem list)."""
    parsed = parse_maybe_json_array(value)
    if parsed["ok"] or parsed["kind"] == "corrupted_literal":
        return parsed
    if isinstance(value, str):
        trimmed = value.strip()
        if not trimmed:
            return parsed
        if trimmed.startswith(("[", "{", "```")) or "\n" in trimmed or "\r" in trimmed:
            return parsed
        if parsed["kind"] == "invalid_json" and str(parsed.get("detail", "")).startswith("decoded to "):
            return parsed
        return {"ok": True, "value": [trimmed]}
    return parsed


def format_corrupted_array_error(
    header: str,
    tool_name: str,
    items: list[dict[str, Any]],
    fallback_advice: str,
) -> str:
    details = [
        f"- {it['label']}: received {describe_value_type(it.get('value'))} instead of {it.get('expected') or 'an object'}"
        for it in items[:8]
    ]
    if len(items) > 8:
        details.append(f"- ... (+{len(items) - 8} more corrupted entries)")
    return "\n".join(
        [
            f"{header}: nested argument serialization corruption detected in call_mcp_tool.",
            *details,
            "",
            f"Hint: untyped call_mcp_tool Arguments can occasionally collapse nested objects/arrays into booleans, null, or an empty array. Do NOT retry the same {tool_name} payload — {fallback_advice}",
        ]
    )


def split_symbol_shorthand_spec(raw: str) -> tuple[str, str] | None:
    """Split `path::sym1,Cls.m` or `path#sym` accurately (preserving Windows drive colons)."""
    trimmed = raw.strip()
    if not trimmed:
        return None
    sep_idx = trimmed.find("::")
    split_at = -1
    sep_len = 0
    if sep_idx != -1:
        hash_before = trimmed.rfind("#", 0, sep_idx)
        last_slash = max(trimmed.rfind("/", 0, sep_idx), trimmed.rfind("\\", 0, sep_idx))
        if hash_before >= 0 and hash_before > last_slash:
            between = trimmed[hash_before + 1 : sep_idx].strip()
            base_before = trimmed[last_slash + 1 : hash_before]
            if re.match(r"^[A-Za-z_$]", between) and ("." not in between or "." in base_before):
                split_at, sep_len = hash_before, 1
            else:
                split_at, sep_len = sep_idx, 2
        else:
            split_at, sep_len = sep_idx, 2
    else:
        hash_idx = trimmed.rfind("#")
        if hash_idx >= 0:
            split_at, sep_len = hash_idx, 1
    if split_at <= 0:
        return None
    file_path = trimmed[:split_at].strip()
    if not file_path:
        return None
    return file_path, trimmed[split_at + sep_len :]


# ---------------------------------------------------------------------------
# Multi-encoding safe file reader (fs-utils.ts parity)
# ---------------------------------------------------------------------------

DEFAULT_IGNORE_DIRS = frozenset(
    {
        ".git",
        ".hg",
        ".svn",
        "node_modules",
        "__pycache__",
        ".pytest_cache",
        ".mypy_cache",
        ".ruff_cache",
        ".venv",
        "venv",
        "env",
        "dist",
        "build",
        "target",
        ".next",
        ".nuxt",
        ".svelte-kit",
        ".turbo",
        ".cache",
        "coverage",
        ".idea",
        ".vs",
        ".gemini",
        "vendor",
        "out",
    }
)


def detect_utf16_bom(buf: bytes) -> str | None:
    if len(buf) >= 2:
        if buf[0] == 0xFF and buf[1] == 0xFE:
            return "UTF-16 LE"
        if buf[0] == 0xFE and buf[1] == 0xFF:
            return "UTF-16 BE"
    return None


def has_utf8_bom(buf: bytes) -> bool:
    return len(buf) >= 3 and buf[0] == 0xEF and buf[1] == 0xBB and buf[2] == 0xBF


def is_likely_binary(buf: bytes) -> bool:
    if not buf:
        return False
    if detect_utf16_bom(buf):
        return False
    sample = buf[:8192]
    if b"\x00" in sample:
        return True
    non_text = sum(1 for b in sample if b < 9 or (13 < b < 32 and b != 27))
    return (non_text / len(sample)) > 0.25


def is_valid_utf8_bytes(buf: bytes) -> bool:
    try:
        buf.decode("utf-8", errors="strict")
        return True
    except UnicodeDecodeError:
        return False


def read_text_file(
    path_obj: str | Path,
    max_bytes: int = 2 * 1024 * 1024,
    *,
    decode_utf16: bool = True,
    allow_legacy_encoding: bool = True,
) -> dict[str, Any]:
    """Read a text file with strict UTF-8, BOM UTF-16 LE/BE, and optional GB18030 read-only fallback."""
    p = Path(path_obj)
    st = p.stat()
    if not p.is_file():
        raise IsADirectoryError(f"Not a regular file: {p}")
    if st.st_size > max_bytes:
        raise ValueError(f"File too large ({st.st_size:,} bytes > {max_bytes:,} bytes limit)")
    raw = p.read_bytes()

    utf16 = detect_utf16_bom(raw)
    if utf16:
        if not decode_utf16:
            raise ValueError(f"File is encoded as {utf16}; refusing UTF-8 write.")
        if len(raw) % 2 != 0:
            raise ValueError(f"Malformed {utf16} file (odd byte length).")
        codec = "utf-16-le" if utf16 == "UTF-16 LE" else "utf-16-be"
        text = raw[2:].decode(codec, errors="strict")
        if "\x00" in text:
            raise ValueError(f"Binary NUL detected inside {utf16} file.")
        return {"content": text, "size": len(raw), "encoding": utf16.lower(), "has_bom": True}

    if b"\x00" in raw[:8192]:
        raise ValueError("Binary file detected (NUL bytes present).")

    bom = has_utf8_bom(raw)
    body = raw[3:] if bom else raw
    try:
        text = body.decode("utf-8", errors="strict")
        return {"content": text, "size": len(raw), "encoding": "utf-8", "has_bom": bom}
    except UnicodeDecodeError:
        if allow_legacy_encoding:
            try:
                text = body.decode("gb18030", errors="strict")
                return {"content": text, "size": len(raw), "encoding": "gb18030", "has_bom": False}
            except UnicodeDecodeError:
                pass
        raise ValueError("File is not valid UTF-8 (and could not be decoded as GB18030).")


# ---------------------------------------------------------------------------
# Spill-on-overflow manager (spill.ts parity)
# ---------------------------------------------------------------------------

def _get_env_ci(env: dict[str, str], key: str) -> str | None:
    if key in env:
        return env[key]
    if sys.platform == "win32":
        kl = key.lower()
        for k, v in env.items():
            if k.lower() == kl:
                return v
    return None


def resolve_cache_dir(env: dict[str, str] | None = None) -> Path:
    e = env if env is not None else dict(os.environ)
    custom = (_get_env_ci(e, "AGY_FAST_CACHE_DIR") or _get_env_ci(e, "BILLION_CONTEXT_CACHE_DIR") or "").strip()
    if custom and "\x00" not in custom and "\n" not in custom and "\r" not in custom:
        return Path(custom).resolve()
    gh = (_get_env_ci(e, "GEMINI_HOME") or "").strip()
    if gh and "\x00" not in gh:
        return (Path(gh).resolve() / "cache" / "billion-context")
    return Path.home() / ".gemini" / "cache" / "billion-context"


def resolve_spill_dir(env: dict[str, str] | None = None) -> Path:
    return resolve_cache_dir(env) / "spills"


def is_spill_enabled(env: dict[str, str] | None = None) -> bool:
    e = env if env is not None else dict(os.environ)
    for k in ("AGY_FAST_SPILL", "BILLION_CONTEXT_SPILL"):
        raw = (_get_env_ci(e, k) or "").strip().lower()
        if raw:
            return raw not in _DISABLED_VALUES
    cfg_path = resolve_cache_dir(e) / "config.json"
    if cfg_path.is_file() and not cfg_path.is_symlink():
        try:
            data = json.loads(cfg_path.read_text(encoding="utf-8-sig"))
            if isinstance(data, dict) and "spill" in data:
                v = data["spill"]
                if isinstance(v, bool):
                    return v
                if isinstance(v, str):
                    vl = v.strip().lower()
                    if vl in _DISABLED_VALUES:
                        return False
                    if vl in _ENABLED_VALUES:
                        return True
        except Exception:
            pass
    return True


def format_spill_byte_size(n: int) -> str:
    safe = max(0, int(n))
    if safe < 1024:
        return f"{safe} B"
    if safe < 1024 * 1024:
        return f"{safe / 1024:.1f} KB"
    return f"{safe / (1024 * 1024):.2f} MB"


def format_spill_footer(file_path: str | Path, byte_length: int) -> str:
    return (
        f"\n... [Full output saved: {to_posix_path(file_path)} ({format_spill_byte_size(byte_length)}); "
        "inspect with read_file(StartLine, EndLine) or batch_search]"
    )


def _cap_spill_content(raw_content: str, max_bytes: int = SPILL_MAX_FILE_BYTES) -> tuple[str, int, int, bool]:
    orig_bytes = utf8_len(raw_content)
    if orig_bytes <= max_bytes:
        return raw_content, orig_bytes, orig_bytes, False
    note = f"\n... [spill capped at 2 MiB; original {orig_bytes} bytes]\n"
    nb = utf8_len(note)
    if max_bytes <= nb:
        sliced = slice_utf8_bytes(raw_content, max_bytes)
        return sliced, utf8_len(sliced), orig_bytes, True
    sliced = slice_utf8_bytes(raw_content, max_bytes - nb)
    payload = sliced + note
    return payload, utf8_len(payload), orig_bytes, True


def _ensure_safe_spill_dir(spill_dir: Path) -> Path | None:
    try:
        cache_dir = spill_dir.parent
        for d in (cache_dir, spill_dir):
            if d.exists():
                if d.is_symlink() or not d.is_dir():
                    return None
            else:
                d.mkdir(parents=True, exist_ok=True)
                if sys.platform != "win32":
                    try:
                        os.chmod(d, 0o700)
                    except OSError:
                        pass
        real_spill = spill_dir.resolve()
        if real_spill.parent != cache_dir.resolve() or real_spill.name != "spills":
            return None
        return real_spill
    except OSError:
        return None


def rotate_spill_files(
    spill_dir: Path,
    keep_name: str,
    now_ms: int | None = None,
    max_files: int = SPILL_MAX_FILES,
    ttl_ms: int = SPILL_TTL_MS,
) -> None:
    try:
        now = int(time.time() * 1000) if now_ms is None else now_ms
        cutoff_s = (now - ttl_ms) / 1000.0
        survivors: list[tuple[float, str, Path]] = []
        for ent in spill_dir.iterdir():
            if not SPILL_FILENAME_RE.match(ent.name):
                continue
            if ent.is_symlink() or not ent.is_file():
                continue
            try:
                mtime = ent.stat().st_mtime
            except OSError:
                continue
            if ent.name != keep_name and mtime < cutoff_s:
                try:
                    ent.unlink()
                except OSError:
                    pass
                continue
            survivors.append((mtime, ent.name, ent))
        limit = max(1, int(max_files))
        if len(survivors) <= limit:
            return
        survivors.sort(key=lambda item: (item[1] != keep_name, -item[0], item[1]))
        for _, name, fp in survivors[limit:]:
            if name == keep_name:
                continue
            try:
                fp.unlink()
            except OSError:
                pass
    except OSError:
        pass


def write_spill_file(
    tool: str,
    raw_content: str,
    *,
    env: dict[str, str] | None = None,
    now_ms: int | None = None,
    max_file_bytes: int = SPILL_MAX_FILE_BYTES,
    max_files: int = SPILL_MAX_FILES,
    ttl_ms: int = SPILL_TTL_MS,
) -> dict[str, Any] | None:
    """Write full untruncated output to private cache spill file with 2 MiB cap & 20-file FIFO rotation."""
    if not is_spill_enabled(env):
        return None
    spill_dir = resolve_spill_dir(env)
    real_dir = _ensure_safe_spill_dir(spill_dir)
    if real_dir is None:
        return None
    safe_tool = re.sub(r"[^a-z0-9_-]", "_", tool.lower())[:24] or "tool"
    ts = int(time.time() * 1000) if now_ms is None else max(0, int(now_ms))
    payload, nbytes, orig_bytes, capped = _cap_spill_content(raw_content, max_file_bytes)
    for _ in range(3):
        fname = f"spill-{ts}-{safe_tool}-{secrets.token_hex(6)}.txt"
        target = real_dir / fname
        try:
            flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
            if hasattr(os, "O_BINARY"):
                flags |= os.O_BINARY
            fd = os.open(str(target), flags, 0o600)
            try:
                os.write(fd, payload.encode("utf-8"))
                if sys.platform != "win32" and hasattr(os, "fchmod"):
                    try:
                        os.fchmod(fd, 0o600)
                    except OSError:
                        pass
            finally:
                os.close(fd)
            rotate_spill_files(real_dir, fname, ts, max_files=max_files, ttl_ms=ttl_ms)
            fp = spill_dir / fname
            return {
                "file_path": to_posix_path(fp),
                "file_name": fname,
                "bytes": nbytes,
                "original_bytes": orig_bytes,
                "capped": capped,
                "footer": format_spill_footer(fp, nbytes),
            }
        except FileExistsError:
            continue
        except OSError:
            return None
    return None


def get_spill_stats(env: dict[str, str] | None = None) -> dict[str, Any]:
    sdir = resolve_spill_dir(env)
    enabled = is_spill_enabled(env)
    files = 0
    total_bytes = 0
    if sdir.is_dir() and not sdir.is_symlink():
        try:
            for ent in sdir.iterdir():
                if SPILL_FILENAME_RE.match(ent.name) and ent.is_file() and not ent.is_symlink():
                    files += 1
                    try:
                        total_bytes += ent.stat().st_size
                    except OSError:
                        pass
        except OSError:
            pass
    return {
        "enabled": enabled,
        "dir": to_posix_path(sdir),
        "file_count": files,
        "total_bytes": total_bytes,
        "total_display": format_spill_byte_size(total_bytes),
    }


# ---------------------------------------------------------------------------
# Output filter, water-fill budget, signal/crash labels (output-filter.ts parity)
# ---------------------------------------------------------------------------

_ANSI_RE = re.compile(r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\)|[@-Z\\-_])")


def strip_ansi(text: str) -> str:
    return _ANSI_RE.sub("", text)


def normalize_terminal_output(text: str) -> str:
    cleaned = strip_ansi(text).replace("\r\n", "\n")
    # Collapse carriage-return progress overwrites (`foo\rbar` -> `bar`)
    out_lines: list[str] = []
    for ln in cleaned.split("\n"):
        if "\r" in ln:
            parts = [p for p in ln.split("\r") if p]
            out_lines.append(parts[-1] if parts else "")
        else:
            out_lines.append(ln)
    return "\n".join(out_lines)


def compute_water_fill_budgets(demands: list[int], total_budget: int) -> list[int]:
    """Max-min water-fill allocation: short items get full demand; surplus redistributes evenly."""
    n = len(demands)
    if n == 0 or total_budget <= 0:
        return [0] * n
    alloc = [0] * n
    remaining_idx = list(range(n))
    rem_budget = int(total_budget)
    while remaining_idx and rem_budget > 0:
        share = rem_budget // len(remaining_idx)
        if share == 0:
            for i in remaining_idx:
                if rem_budget <= 0:
                    break
                if alloc[i] < demands[i]:
                    alloc[i] += 1
                    rem_budget -= 1
            break
        next_rem: list[int] = []
        progressed = False
        for i in remaining_idx:
            need = demands[i] - alloc[i]
            if need <= share:
                alloc[i] += need
                rem_budget -= need
                progressed = True
            else:
                alloc[i] += share
                rem_budget -= share
                next_rem.append(i)
                progressed = True
        if not progressed:
            break
        remaining_idx = next_rem
    return alloc


def fit_sections_to_byte_budget(
    sections: list[str],
    max_chars: int,
    max_bytes: int = DEFAULT_INLINE_MAX_BYTES,
    sep: str = "\n\n",
) -> tuple[str, bool]:
    if not sections:
        return "", False
    joined = sep.join(sections)
    if len(joined) <= max_chars and utf8_len(joined) <= max_bytes:
        return joined, False
    sep_total_c = len(sep) * (len(sections) - 1)
    sep_total_b = utf8_len(sep) * (len(sections) - 1)
    c_shares = compute_water_fill_budgets([len(s) for s in sections], max(100, max_chars - sep_total_c))
    b_shares = compute_water_fill_budgets([utf8_len(s) for s in sections], max(100, max_bytes - sep_total_b))
    fitted: list[str] = []
    any_trunc = False
    for sec, sc, sb in zip(sections, c_shares, b_shares):
        if len(sec) <= sc and utf8_len(sec) <= sb:
            fitted.append(sec)
        else:
            t, tr = truncate_head_tail_utf8(sec, max(48, sc), max(48, sb))
            fitted.append(t)
            any_trunc = any_trunc or tr
    out = sep.join(fitted)
    if utf8_len(out) > max_bytes:
        out = truncate_utf8_notice(out, max_bytes)
        any_trunc = True
    return out, any_trunc


_POSIX_SIGNAL_LABELS = {
    "SIGKILL": "SIGKILL - possible OOM",
    "SIGSEGV": "SIGSEGV - segmentation fault",
    "SIGABRT": "SIGABRT - process aborted",
    "SIGTERM": "SIGTERM",
    "SIGBUS": "SIGBUS - bus error",
    "SIGFPE": "SIGFPE - floating-point exception",
    "SIGILL": "SIGILL - illegal instruction",
}

_NTSTATUS_LABELS = {
    0xC0000005: "0xC0000005 (STATUS_ACCESS_VIOLATION)",
    0xC00000FD: "0xC00000FD (STATUS_STACK_OVERFLOW)",
    0xC0000409: "0xC0000409 (STATUS_STACK_BUFFER_OVERRUN)",
    0xC000001D: "0xC000001D (STATUS_ILLEGAL_INSTRUCTION)",
    0xC000013A: "0xC000013A (STATUS_CONTROL_C_EXIT)",
}


def describe_fatal_exit_code(exit_code: int | None) -> str | None:
    if exit_code is None:
        return None
    if exit_code < 0:
        sig_num = -exit_code
        try:
            sig_name = signal.Signals(sig_num).name
            return _POSIX_SIGNAL_LABELS.get(sig_name, sig_name)
        except Exception:
            return f"signal {sig_num}"
    if exit_code in (134, 137, 139, 143):
        mapping = {
            134: "exit 134 (SIGABRT - process aborted)",
            137: "exit 137 (SIGKILL - possible OOM)",
            139: "exit 139 (SIGSEGV - segmentation fault)",
            143: "exit 143 (SIGTERM)",
        }
        return mapping[exit_code]
    unsigned = exit_code & 0xFFFFFFFF
    if unsigned in _NTSTATUS_LABELS:
        return f"crash {_NTSTATUS_LABELS[unsigned]}"
    return None


def format_exit_failure_label(exit_code: int | None, sig_name: str | None = None) -> str:
    if sig_name:
        return _POSIX_SIGNAL_LABELS.get(sig_name, sig_name)
    fatal = describe_fatal_exit_code(exit_code)
    if fatal:
        return fatal
    return f"exit {exit_code if exit_code is not None else 'err'}"


_PINO_INFO_RE = re.compile(r'^\s*\{.*"level"\s*:\s*(?:10|20|30|"info"|"debug"|"trace")\b.*\}\s*$')
_MAVEN_NOISE_RE = re.compile(r"^\[INFO\]\s*(?:---+|Downloading|Downloaded|Building|Reactor|Scanning|Total time:|Finished at:)")
_PYTEST_PROGRESS_RE = re.compile(r"^(?:[.\sFEsxX]+)\s*\[\s*\d+%\s*\]\s*$")
_FAIL_HEADER_RE = re.compile(
    r"(?:^\s*(?:not ok\b|[✖✕✘✗×]\s|●\s+(?!Console\b)|FAIL(?:ED)?\b|ERROR\b|FAILED\s)|"
    r"\b(?:Error|Exception|ExceptionGroup|AssertionError|TypeError|SyntaxError|ReferenceError|Panic|panicked)\b|"
    r"error(?:\s+TS\d+|\[\w+\])?:|^\s*Traceback\s+\(most recent call last\):)",
    re.I,
)
_PASS_SUMMARY_RE = re.compile(
    r"(?:\b\d+\s+(?:passed|passing|tests?\s+passed|specs?\s+passed|succeeded|ok)\b|"
    r"\bRan\s+\d+\s+tests?\s+in\s+|"
    r"\bOK(?:\s+\([^)]+\))?\s*$|"
    r"built in \d|compiled successfully|Done in \d|Finished\s+`?\w+`?\s+profile|"
    r"All checks passed|0 errors|Found 0 errors|pass\s+\d+)",
    re.I,
)
_EXIT0_SIGNAL_RE = re.compile(
    r"(?:\b(\d+)\s+warnings?\b|\b(\d+)\s+skipped\b|\b(\d+)\s+xfail(?:ed)?\b|\bdeprecated\b)",
    re.I,
)


def prepare_compact_command_output(
    stdout: str,
    stderr: str,
    exit_code: int | None,
    *,
    timed_out: bool = False,
    error: str | None = None,
    sig_name: str | None = None,
) -> dict[str, Any]:
    """Filter Pino/Bunyan/Maven/pytest noise, extract 1-line pass summaries + exit-0 signals, or keep failing headers."""
    combined = normalize_terminal_output(
        (stdout or "") + ("\n" + stderr if stderr and stdout else (stderr or ""))
    ).strip()
    raw_lines = combined.splitlines() if combined else []
    raw_chars = len(combined)

    if error:
        return {"kind": "error", "body_text": error, "raw_lines": len(raw_lines), "raw_chars": raw_chars}
    if timed_out:
        return {
            "kind": "timeout",
            "body_text": combined or "Command timed out",
            "raw_lines": len(raw_lines),
            "raw_chars": raw_chars,
        }

    passed = exit_code == 0
    if passed:
        if not raw_lines:
            return {"kind": "pass-empty", "body_text": "(no output)", "raw_lines": 0, "raw_chars": 0}
        # Find best trailing summary line (tests/build/lint)
        summary_line = ""
        for ln in reversed(raw_lines):
            s = ln.strip()
            if not s or _PINO_INFO_RE.match(s) or _MAVEN_NOISE_RE.match(s):
                continue
            if _PASS_SUMMARY_RE.search(s):
                summary_line = s
                break
        if not summary_line:
            for ln in reversed(raw_lines):
                s = ln.strip()
                if s and not _PINO_INFO_RE.match(s) and not _MAVEN_NOISE_RE.match(s):
                    summary_line = s
                    break
        if not summary_line:
            summary_line = f"{len(raw_lines)} lines"
        if len(summary_line) > 160:
            summary_line = summary_line[:157] + "..."
        # Detect exit-0 signal hints (warnings / skipped / deprecated)
        warn_hits = sum(1 for ln in raw_lines if re.search(r"\bwarning\b", ln, re.I))
        skip_hits = sum(1 for ln in raw_lines if re.search(r"\bskipped\b|\bxfail", ln, re.I))
        sig_parts: list[str] = []
        if warn_hits > 0 and "warn" not in summary_line.lower():
            sig_parts.append(f"{warn_hits} warning(s)")
        if skip_hits > 0 and "skip" not in summary_line.lower():
            sig_parts.append(f"{skip_hits} skipped")
        sig_tag = f"[signals: {', '.join(sig_parts)}]" if sig_parts else ""
        body = f"{summary_line} {sig_tag}".strip()
        return {
            "kind": "pass-summary",
            "body_text": body,
            "pass_base": summary_line,
            "signal_tag": sig_tag,
            "raw_lines": len(raw_lines),
            "raw_chars": raw_chars,
        }

    # Failing command: collapse noisy progress/info lines while preserving all failure headers & tracebacks
    if not raw_lines:
        return {
            "kind": "fail-empty",
            "body_text": f"({format_exit_failure_label(exit_code, sig_name)}, no output)",
            "raw_lines": 0,
            "raw_chars": 0,
        }

    kept: list[str] = []
    collapsed = 0
    for idx, ln in enumerate(raw_lines):
        s = ln.strip()
        if not s:
            if kept and kept[-1] != "":
                kept.append("")
            continue
        is_important = bool(_FAIL_HEADER_RE.search(ln))
        if not is_important and (
            _PINO_INFO_RE.match(s)
            or _MAVEN_NOISE_RE.match(s)
            or (_PYTEST_PROGRESS_RE.match(s) and "F" not in s and "E" not in s)
        ):
            collapsed += 1
            continue
        kept.append(ln)
    if not kept:
        kept = raw_lines[-30:]
    body_text = "\n".join(kept)
    if collapsed > 0:
        body_text = f"[filtered {collapsed} noise/progress line(s)]\n{body_text}"
    return {
        "kind": "fail-lines",
        "body_text": body_text,
        "collapsed_lines": collapsed,
        "raw_lines": len(raw_lines),
        "raw_chars": raw_chars,
    }


# ---------------------------------------------------------------------------
# Automatic failure source-context hydrator (error-hydrate.ts parity)
# ---------------------------------------------------------------------------

_PAREN_DIAG_RE = re.compile(
    r"^\s*(?:[-*]\s+)?((?:[A-Za-z]:[\\/])?[^():\r\n]+?)\((\d+)(?:,\d+)?\)\s*:\s*(?:fatal\s+)?(error|warning)\b",
    re.I,
)
_COLON_ERR_RE = re.compile(
    r"^\s*(?:[-*]\s+)?((?:[A-Za-z]:[\\/])?[^:\r\n]+?):(\d+)(?::(\d+))?(?::|\s+-\s+)\s*(.+)$"
)
_PY_TRACE_RE = re.compile(r'^\s*File\s+"([^"\r\n]+)",\s*line\s+(\d+)\b')
_PY_TRACE_HDR_RE = re.compile(r"^\s*Traceback\s+\(most recent call last\):", re.I)


def _has_existing_code_frames(text: str) -> bool:
    if re.search(r"^\s*(?:>\s*)?\d+\s*\|\s", text, re.M):
        return True
    if re.search(r"^\s*-->\s+\S+:\d+:\d+", text, re.M) and re.search(r"^\s*\d*\s*\|", text, re.M):
        return True
    if re.search(r"^\s*\d+\s{2,}\S.*\r?\n\s+~{2,}\s*$", text, re.M):
        return True
    return False


def _is_sensitive_hydrate_file(file_path: Path) -> bool:
    base = file_path.name.lower()
    if not base:
        return False
    if (
        base == ".env"
        or base.startswith(".env.")
        or base in (".npmrc", ".netrc")
        or base.startswith(("id_rsa", "id_ed25519"))
    ):
        return True
    return base.endswith((".pem", ".key", ".p12", ".pfx"))


def _is_inside_dir(target: Path, root: Path) -> bool:
    try:
        rel = target.relative_to(root)
        return str(rel) not in ("", ".")
    except ValueError:
        return False


def hydrate_error_context(
    failure_text: str,
    cwd: str | Path,
    max_extra_chars: int = 1200,
    max_extra_bytes: int | None = None,
    max_sites: int = 3,
    context_radius: int = 2,
) -> str | None:
    """Extract failing file:line references from compiler/test logs and attach +-2 source lines."""
    if not failure_text or not cwd or max_extra_chars < 120:
        return None
    byte_cap = max_extra_bytes if max_extra_bytes is not None else max_extra_chars * 2
    if byte_cap < 120:
        return None
    clean = strip_ansi(failure_text) if "\x1b" in failure_text else failure_text
    if _has_existing_code_frames(clean):
        return None
    try:
        cwd_real = Path(cwd).resolve(strict=True)
    except OSError:
        return None

    err_cands: list[tuple[str, int]] = []
    warn_cands: list[tuple[str, int]] = []
    py_frames: list[tuple[str, int]] = []

    def _flush_py() -> None:
        for item in reversed(py_frames):
            err_cands.append(item)
        py_frames.clear()

    for ln in clean.splitlines():
        if not ln.strip():
            continue
        if _PY_TRACE_HDR_RE.match(ln):
            _flush_py()
            continue
        m_py = _PY_TRACE_RE.match(ln)
        if m_py:
            py_frames.append((m_py.group(1).strip(), int(m_py.group(2))))
            continue
        m_pa = _PAREN_DIAG_RE.match(ln)
        if m_pa:
            _flush_py()
            pair = (m_pa.group(1).strip(), int(m_pa.group(2)))
            (warn_cands if m_pa.group(3).lower() == "warning" else err_cands).append(pair)
            continue
        m_co = _COLON_ERR_RE.match(ln)
        if m_co:
            cpath = m_co.group(1).strip()
            msg = m_co.group(4).strip()
            is_err = bool(re.match(r"^(?:(?:fatal|syntax|type|runtime|parse|compile|build)\s+)?error\b|^(?:TS\d{4}|[EF]\d{3,4})\b", msg, re.I))
            is_warn = not is_err and bool(re.match(r"^warning\b|^W\d{3,4}\b", msg, re.I))
            is_go = not is_err and not is_warn and m_co.group(3) is not None and cpath.lower().endswith(".go")
            if is_err or is_warn or is_go:
                _flush_py()
                pair = (cpath, int(m_co.group(2)))
                (warn_cands if is_warn else err_cands).append(pair)
                continue
        if py_frames and not ln[0].isspace():
            _flush_py()
    _flush_py()

    cands = err_cands + warn_cands
    if not cands:
        return None

    seen: set[tuple[str, int]] = set()
    file_cache: dict[Path, list[str] | None] = {}
    snippets: list[str] = []
    prefix = "Source context:\n"
    probes = 0

    for raw_p, line_no in cands:
        if len(snippets) >= max_sites or probes >= 30:
            break
        if not raw_p or "://" in raw_p or "\x00" in raw_p or raw_p.startswith("-") or line_no < 1:
            continue
        cand_path = Path(raw_p)
        abs_cand = cand_path if cand_path.is_absolute() else (cwd_real / cand_path)
        try:
            real_p = abs_cand.resolve(strict=True)
        except OSError:
            probes += 1
            continue
        if not _is_inside_dir(real_p, cwd_real) or _is_sensitive_hydrate_file(real_p):
            probes += 1
            continue
        key = (str(real_p), line_no)
        if key in seen:
            continue
        if real_p not in file_cache:
            try:
                st = real_p.stat()
                if not real_p.is_file() or st.st_size <= 0 or st.st_size > 512 * 1024:
                    file_cache[real_p] = None
                else:
                    raw_b = real_p.read_bytes()
                    if b"\x00" in raw_b or detect_utf16_bom(raw_b):
                        file_cache[real_p] = None
                    else:
                        txt = (raw_b[3:] if has_utf8_bom(raw_b) else raw_b).decode("utf-8", errors="replace").replace("\r\n", "\n")
                        file_cache[real_p] = txt.splitlines()
            except OSError:
                file_cache[real_p] = None
        flines = file_cache[real_p]
        if not flines or line_no > len(flines):
            probes += 1
            continue
        seen.add(key)
        rel = to_posix_path(real_p.relative_to(cwd_real))
        for r in ([context_radius, min(1, context_radius), 0] if not snippets else [context_radius]):
            s_ln = max(1, line_no - r)
            e_ln = min(len(flines), line_no + r)
            w = len(str(e_ln))
            blk = [f"@ {rel}:{s_ln}-{e_ln}"]
            for ln_i in range(s_ln, e_ln + 1):
                mark = "> " if ln_i == line_no else "  "
                content = flines[ln_i - 1]
                if len(content) > 160:
                    content = content[:157] + "..."
                blk.append(f"{mark}{str(ln_i).rjust(w)}: {content}")
            snip = "\n".join(blk)
            trial = prefix + "\n".join(snippets + [snip])
            if len(trial) <= max_extra_chars and utf8_len(trial) <= byte_cap:
                snippets.append(snip)
                break

    if not snippets:
        return None
    out = prefix + "\n".join(snippets)
    return out if len(out) <= max_extra_chars and utf8_len(out) <= byte_cap else None


# ---------------------------------------------------------------------------
# Non-interactive shell execution helpers (exec-utils.ts parity)
# ---------------------------------------------------------------------------

_UNWRAP_PS_RE = re.compile(
    r'^(?:powershell(?:\.exe)?|pwsh(?:\.exe)?)\s+(?:-(?:NoProfile|NonInteractive|NoLogo|ExecutionPolicy\s+\S+)\s+)*-(?:Command|c)\s+["\'](.+)["\']\s*$',
    re.I,
)
_WHITELIST_CLI_HEAD = frozenset(
    {
        "git",
        "npm",
        "npx",
        "pnpm",
        "yarn",
        "bun",
        "node",
        "python",
        "python3",
        "py",
        "pytest",
        "ruff",
        "mypy",
        "flake8",
        "cargo",
        "rustc",
        "go",
        "rg",
        "tsc",
        "eslint",
        "vitest",
        "jest",
        "make",
        "cmake",
        "mvn",
        "gradle",
        "dotnet",
        "flutter",
        "dart",
    }
)
_WATCH_CMD_RE = re.compile(
    r"(?:\bvitest\b(?!.*\brun\b)|\bjest\b.*--watch|\bnext\s+dev\b|\bvite\b(?:\s+dev|\s*$)|\bnpm\s+run\s+dev\b|"
    r"\bnodemon\b|\btsc\b.*(?:-w|--watch)|\bpytest-watch\b|\bwatch\b)",
    re.I,
)


def unwrap_redundant_windows_powershell(command: str) -> str:
    """On Windows, transparently unwrap `powershell -Command "git ..."` for whitelisted CLIs to skip PS startup."""
    if sys.platform != "win32":
        return command
    m = _UNWRAP_PS_RE.match(command.strip())
    if not m:
        return command
    inner = m.group(1).strip()
    if not inner or any(tok in inner for tok in ("$env:", "$_", "|", ";", "`", "Get-", "Set-", "Select-", "ForEach-")):
        return command
    head = inner.split()[0].strip('"\'').lower()
    head_base = Path(head).stem.lower()
    if head_base in _WHITELIST_CLI_HEAD:
        return inner
    return command


_SENSITIVE_ENV_EXACT = frozenset(
    {
        "ANTIGRAVITY_CSRF_TOKEN",
        "CODEIUM_API_KEY",
        "OPENAI_API_KEY",
        "ANTHROPIC_API_KEY",
        "GEMINI_API_KEY",
        "GOOGLE_API_KEY",
        "GITHUB_TOKEN",
        "GH_TOKEN",
        "GITLAB_TOKEN",
        "NPM_TOKEN",
        "PYPI_TOKEN",
        "AWS_SECRET_ACCESS_KEY",
        "AWS_SESSION_TOKEN",
        "AZURE_CLIENT_SECRET",
        "DATABASE_URL",
    }
)
_SENSITIVE_ENV_SUFFIXES = (
    "_API_KEY",
    "_SECRET_KEY",
    "_ACCESS_KEY",
    "_PRIVATE_KEY",
    "_CLIENT_SECRET",
    "_AUTH_TOKEN",
    "_ACCESS_TOKEN",
    "_REFRESH_TOKEN",
    "_PASSWORD",
    "_PASSWD",
)
_SAFE_ENV_PREFIXES = (
    "PATH",
    "PATHEXT",
    "SYSTEM",
    "COMSPEC",
    "WINDIR",
    "HOME",
    "USER",
    "LOGNAME",
    "SHELL",
    "TEMP",
    "TMP",
    "APPDATA",
    "LOCALAPPDATA",
    "PROGRAM",
    "COMMONPROGRAM",
    "NUMBER_OF_PROCESSORS",
    "OS",
    "PROCESSOR_",
    "TERM",
    "LANG",
    "LC_",
    "TZ",
    "CI",
    "NO_COLOR",
    "FORCE_COLOR",
    "PYTHON",
    "VIRTUAL_ENV",
    "CONDA",
    "NODE",
    "NPM_CONFIG_",
    "PNPM_",
    "YARN_",
    "CARGO",
    "RUST",
    "GO",
    "JAVA",
    "DOTNET",
    "GIT_",
    "GCM_",
    "AGY_FAST_",
)


def decode_process_output(raw: bytes) -> str:
    """Decode subprocess bytes: strict UTF-8 first, then Windows GB18030/codepage fallback."""
    if not raw:
        return ""
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        pass
    if sys.platform == "win32":
        for enc in ("gb18030", locale.getpreferredencoding(False) or "cp936"):
            try:
                return raw.decode(enc)
            except Exception:
                continue
    return raw.decode("utf-8", errors="replace")


def build_safe_child_env(
    base_env: dict[str, str] | None = None,
    *,
    allow_passthrough: bool = False,
) -> dict[str, str]:
    """Strip host CSRF tokens and cloud/API secret env vars from child tool subprocesses.

    Set `AGY_FAST_PRESERVE_ENV=1` to opt out when a test suite intentionally reads secrets from env.
    """
    src = dict(os.environ if base_env is None else base_env)
    if allow_passthrough:
        return src
    preserve = str(src.get("AGY_FAST_PRESERVE_ENV") or "").strip().lower()
    if preserve in _ENABLED_VALUES:
        return src
    cleaned: dict[str, str] = {}
    for k, v in src.items():
        ku = k.upper()
        if ku in _SENSITIVE_ENV_EXACT:
            continue
        if any(ku.endswith(sfx) for sfx in _SENSITIVE_ENV_SUFFIXES) and not any(
            ku.startswith(pfx) for pfx in _SAFE_ENV_PREFIXES
        ):
            continue
        cleaned[k] = v
    return cleaned


def build_non_interactive_check_env(base_env: dict[str, str] | None = None) -> dict[str, str]:
    """Default `CI=1` when unset (preventing Vitest/Jest watch hangs), respecting explicit empty `CI=`."""
    env = build_safe_child_env(base_env)
    has_ci = any((k.upper() == "CI" if sys.platform == "win32" else k == "CI") for k in env)
    if not has_ci:
        env["CI"] = "1"
    env.setdefault("NO_COLOR", "1")
    env.setdefault("GIT_TERMINAL_PROMPT", "0")
    env.setdefault("PYTHONIOENCODING", "utf-8")
    env.setdefault("PYTHONUTF8", "1")
    return env


def with_non_interactive_git_env(base_env: dict[str, str] | None = None) -> dict[str, str]:
    env = build_safe_child_env(base_env)
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["GCM_INTERACTIVE"] = "never"
    env["GIT_OPTIONAL_LOCKS"] = "0"
    return env


def detect_watch_mode_hint(command: str) -> str | None:
    if _WATCH_CMD_RE.search(command):
        return "Hint: command appears to run in watch/dev-server mode; pass a one-shot flag (e.g. `vitest run`, `jest --watchAll=false`, `tsc --noEmit`) instead."
    return None


def _kill_process_tree(proc: subprocess.Popen[Any]) -> None:
    try:
        if sys.platform == "win32":
            subprocess.run(
                ["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                capture_output=True,
                timeout=3,
                check=False,
                creationflags=subprocess.CREATE_NO_WINDOW,
            )
        else:
            try:
                os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
            except Exception:
                proc.kill()
    except Exception:
        try:
            proc.kill()
        except Exception:
            pass


def _has_unquoted_semicolon(cmd: str) -> bool:
    in_sq = False
    in_dq = False
    i = 0
    n = len(cmd)
    while i < n:
        ch = cmd[i]
        if ch == "\\" and in_dq and i + 1 < n:
            i += 2
            continue
        if ch == "'" and not in_dq:
            in_sq = not in_sq
        elif ch == '"' and not in_sq:
            in_dq = not in_dq
        elif ch == ";" and not in_sq and not in_dq:
            return True
        i += 1
    return False


def run_shell_command(
    command: str,
    *,
    cwd: str | Path,
    timeout_sec: float = 60.0,
    env: dict[str, str] | None = None,
    abort_event: threading.Event | None = None,
) -> dict[str, Any]:
    """Execute a non-interactive shell command with abort_event support & clean process-tree kill."""
    effective_cmd = unwrap_redundant_windows_powershell(command)
    run_env = build_non_interactive_check_env(env)
    t0 = time.monotonic()
    timeout_s = max(0.1, float(timeout_sec))
    kwargs: dict[str, Any] = {
        "cwd": str(cwd),
        "env": run_env,
        "stdout": subprocess.PIPE,
        "stderr": subprocess.PIPE,
        "stdin": subprocess.DEVNULL,
    }
    if sys.platform == "win32":
        kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW
        # Route Windows PowerShell-specific commands (`$env:`, unquoted `;` chains, bare PS cmdlets)
        # cleanly via -EncodedCommand with explicit PowerShell 5.1 `$LASTEXITCODE` & `$?` propagation.
        needs_ps = (
            "$env:" in effective_cmd
            or _has_unquoted_semicolon(effective_cmd)
            or bool(
                re.match(
                    r"^\s*(?:Get|Set|New|Remove|Select|Where|ForEach|Test|Resolve|Start|Stop|Write|Out|Measure|Compare|ConvertFrom|ConvertTo|Import|Export|Invoke)-[A-Za-z]+\b",
                    effective_cmd,
                    re.I,
                )
            )
        )
        if needs_ps and not re.match(r"^(?:powershell|pwsh)\b", effective_cmd.strip(), re.I):
            ps_exe = shutil.which("powershell") or shutil.which("pwsh") or "powershell"
            ps_script = (
                "$ProgressPreference = 'SilentlyContinue'\n"
                "[Console]::OutputEncoding = [System.Text.Encoding]::UTF8\n"
                "$OutputEncoding = [System.Text.Encoding]::UTF8\n"
                "$LASTEXITCODE = 0\n"
                f"{effective_cmd}\n"
                "if ($LASTEXITCODE -and $LASTEXITCODE -ne 0) { exit $LASTEXITCODE }\n"
                "if (-not $?) { exit 1 }\n"
            )
            encoded = base64.b64encode(ps_script.encode("utf-16-le")).decode("ascii")
            popen_args: Any = [ps_exe, "-NoProfile", "-NonInteractive", "-OutputFormat", "Text", "-EncodedCommand", encoded]
            kwargs["shell"] = False
        else:
            popen_args = effective_cmd
            kwargs["shell"] = True
    else:
        popen_args = effective_cmd
        kwargs["shell"] = True
        kwargs["start_new_session"] = True

    try:
        proc = subprocess.Popen(popen_args, **kwargs)
    except OSError as exc:
        return {
            "stdout": "",
            "stderr": "",
            "exit_code": None,
            "timed_out": False,
            "aborted": False,
            "error": f"Failed to spawn command: {exc}",
            "duration_ms": int((time.monotonic() - t0) * 1000),
        }

    out_chunks: list[bytes] = []
    err_chunks: list[bytes] = []

    def _drain(stream: Any, bucket: list[bytes]) -> None:
        if stream is None:
            return
        total = 0
        cap = 4 * 1024 * 1024
        try:
            while True:
                chunk = stream.read(16384)
                if not chunk:
                    break
                if total < cap:
                    bucket.append(chunk[: cap - total])
                    total += len(chunk)
        except Exception:
            pass

    t_out = threading.Thread(target=_drain, args=(proc.stdout, out_chunks), daemon=True)
    t_err = threading.Thread(target=_drain, args=(proc.stderr, err_chunks), daemon=True)
    t_out.start()
    t_err.start()

    timed_out = False
    aborted = False
    deadline = t0 + timeout_s
    while proc.poll() is None:
        if abort_event is not None and abort_event.is_set():
            aborted = True
            _kill_process_tree(proc)
            break
        if time.monotonic() >= deadline:
            timed_out = True
            _kill_process_tree(proc)
            break
        time.sleep(0.03)

    try:
        proc.wait(timeout=1.5)
    except Exception:
        pass
    t_out.join(timeout=1.0)
    t_err.join(timeout=1.0)
    for strm in (proc.stdout, proc.stderr):
        if strm:
            try:
                strm.close()
            except Exception:
                pass

    stdout_txt = decode_process_output(b"".join(out_chunks))
    stderr_txt = decode_process_output(b"".join(err_chunks))
    # Strip Windows PowerShell CLIXML progress noise if any leaked
    if "#< CLIXML" in stderr_txt:
        stderr_txt = re.sub(r"#<\s*CLIXML\s*<Objs[\s\S]*?</Objs>\s*", "", stderr_txt).strip()

    return {
        "stdout": stdout_txt,
        "stderr": stderr_txt,
        "exit_code": None if (timed_out or aborted) else proc.returncode,
        "timed_out": timed_out,
        "aborted": aborted,
        "error": None,
        "duration_ms": int((time.monotonic() - t0) * 1000),
    }

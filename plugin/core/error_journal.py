"""Bounded thread-safe silent error journal for observability without crashing host hooks."""

from __future__ import annotations

import json
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

_LOCK = threading.Lock()
_DEFAULT_MAX_LINES = 200
_RING: list[dict[str, Any]] = []
_RING_MAX = 64


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def record_silent_error(
    scope: str,
    exc: BaseException | str,
    *,
    data_dir: str | Path | None = None,
    context: dict[str, Any] | None = None,
    max_lines: int = _DEFAULT_MAX_LINES,
) -> dict[str, Any]:
    """Record a caught exception into the bounded in-memory ring and optional JSONL journal.

    Never raises, so hooks/sidecar paths remain safe while making failures visible in `doctor`.
    """
    err_type = type(exc).__name__ if isinstance(exc, BaseException) else "Error"
    err_msg = str(exc).replace("\n", " ").strip()[:240]
    entry: dict[str, Any] = {
        "ts": _utc_now_iso(),
        "scope": str(scope or "unknown")[:80],
        "type": err_type[:64],
        "message": err_msg,
    }
    if context:
        safe_ctx: dict[str, str] = {}
        for k, v in list(context.items())[:6]:
            safe_ctx[str(k)[:32]] = str(v)[:100]
        entry["context"] = safe_ctx

    with _LOCK:
        _RING.append(entry)
        if len(_RING) > _RING_MAX:
            del _RING[:-_RING_MAX]
        if data_dir is not None:
            try:
                p = Path(data_dir) / "silent_errors.jsonl"
                p.parent.mkdir(parents=True, exist_ok=True)
                line = json.dumps(entry, ensure_ascii=False) + "\n"
                with p.open("a", encoding="utf-8") as fh:
                    fh.write(line)
                # Periodically trim file when it grows well past max_lines
                if p.stat().st_size > max(16384, max_lines * 360):
                    lines = p.read_text(encoding="utf-8", errors="replace").splitlines()
                    if len(lines) > max_lines:
                        tmp = p.with_suffix(".jsonl.tmp")
                        tmp.write_text("\n".join(lines[-max_lines:]) + "\n", encoding="utf-8")
                        tmp.replace(p)
            except OSError:
                pass
    return entry


def read_recent_errors(
    *,
    data_dir: str | Path | None = None,
    limit: int = 10,
) -> dict[str, Any]:
    """Return recent silent errors from disk (if provided) or the in-memory ring."""
    lim = max(1, min(100, int(limit or 10)))
    items: list[dict[str, Any]] = []
    source = "memory"
    total = 0
    if data_dir is not None:
        p = Path(data_dir) / "silent_errors.jsonl"
        if p.exists():
            try:
                lines = [ln for ln in p.read_text(encoding="utf-8", errors="replace").splitlines() if ln.strip()]
                total = len(lines)
                for ln in lines[-lim:]:
                    try:
                        obj = json.loads(ln)
                        if isinstance(obj, dict):
                            items.append(obj)
                    except json.JSONDecodeError:
                        continue
                source = "disk"
            except OSError:
                items = []
    if not items and source != "disk":
        with _LOCK:
            total = len(_RING)
            items = list(_RING[-lim:])
    items.reverse()
    return {
        "count": total,
        "returned": len(items),
        "source": source,
        "items": items,
    }


def clear_recent_errors(*, data_dir: str | Path | None = None) -> dict[str, Any]:
    """Clear in-memory ring and optionally truncate `silent_errors.jsonl`."""
    with _LOCK:
        cleared_mem = len(_RING)
        _RING.clear()
        cleared_disk = False
        if data_dir is not None:
            p = Path(data_dir) / "silent_errors.jsonl"
            if p.exists():
                try:
                    p.unlink()
                    cleared_disk = True
                except OSError:
                    pass
    return {"cleared_memory": cleared_mem, "cleared_disk": cleared_disk}

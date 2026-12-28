"""Streaming offline local Antigravity transcript benchmark & diagnostics engine.

Ported from INK-Q/agy-fast v0.3.5 (`src/benchmark-core.ts` & `src/benchmark.ts`):
  - Line-by-line streaming JSONL parser (handles 100MB+ transcripts with minimal memory)
  - Graceful EACCES/EPERM sandbox skip reporting
  - Logical-op normalization & packing ratio (N queries/hunks/checks = N ops)
  - Relative & ISO time windows (`--since`, `--until`, `--days`, `--recent`)
  - Session kind stratification (`main` / `subagent` / `swarm`) & surface compare (`desktop` vs `cli`)
  - Full metrics: turns/10-ops, weighted equivalent quota (1 : 0.1 : 5), prompt cache hit & prefix alignment,
    effectiveTps (timed turns only), >=150k / >=300k context turns, long SSE (>=60s / >=120s),
    multimodal split (tool vs user), run_checks hygiene (full-mode & single-cmd), solo UI turns,
    and dual-condition volume+rate Actionable Diagnostics!
"""

from __future__ import annotations

import json
import os
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from core.acp_store import ACPStore, default_app_data_dir

FAST_TOOL_NAMES = frozenset(
    {
        "batch_search",
        "quick_outline",
        "read_slices",
        "apply_edits",
        "run_checks",
        "compress",
        "ctx_index",
        "ctx_execute",
        "search_context",
    }
)

_IMAGE_EXT_RE = re.compile(r"\.(?:png|jpe?g|webp|gif|bmp|avif)\b", re.I)


def _parse_ts(raw: Any) -> float | None:
    if not raw:
        return None
    if isinstance(raw, (int, float)):
        return float(raw) / 1000.0 if raw > 1e12 else float(raw)
    if isinstance(raw, str):
        s = raw.strip()
        if not s:
            return None
        try:
            dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
            return dt.timestamp()
        except ValueError:
            return None
    return None


def parse_time_filter(raw: str | None, now_ts: float | None = None) -> float | None:
    """Parse ISO timestamp OR relative window like `7d`, `24h`, `30m`."""
    if not raw or not raw.strip():
        return None
    s = raw.strip()
    now = now_ts if now_ts is not None else datetime.now(timezone.utc).timestamp()
    m = re.match(r"^(\d+(?:\.\d+)?)([dhm])$", s, re.I)
    if m:
        val = float(m.group(1))
        unit = m.group(2).lower()
        delta = val * (86400.0 if unit == "d" else (3600.0 if unit == "h" else 60.0))
        return now - delta
    return _parse_ts(s)


def _detect_surface_from_path(p: Path) -> str:
    low = str(p).replace("\\", "/").lower()
    if "/antigravity-cli/" in low:
        return "cli"
    if "/antigravity-ide/" in low:
        return "ide"
    return "desktop"


def _logical_ops_for_tool(name: str, args: Any) -> int:
    if not isinstance(args, dict):
        return 1
    low = name.lower()
    if "batch_search" in low:
        q = args.get("queries")
        return max(1, len(q)) if isinstance(q, list) else 1
    if "apply_edits" in low:
        edits = args.get("edits")
        if isinstance(edits, str):
            try:
                edits = json.loads(edits)
            except Exception:
                edits = []
        ops = 0
        if isinstance(edits, list):
            for e in edits:
                if isinstance(e, dict):
                    h = e.get("hunks")
                    ops += max(1, len(h)) if isinstance(h, list) and h else 1
        if args.get("verify"):
            ops += 1
        return max(1, ops)
    if "quick_outline" in low:
        p = args.get("paths")
        return max(1, len(p)) if isinstance(p, list) else 1
    if "read_slices" in low:
        cnt = 0
        for k in ("outlines", "slices", "lineRanges", "symbols"):
            v = args.get(k)
            if isinstance(v, list):
                cnt += len(v)
        if args.get("repo_map"):
            cnt += 1
        return max(1, cnt)
    if "run_checks" in low:
        c = args.get("commands")
        return max(1, len(c)) if isinstance(c, list) else 1
    return 1


def stream_analyze_transcript(
    transcript_path: Path,
    *,
    since_ts: float | None = None,
    until_ts: float | None = None,
) -> dict[str, Any]:
    """Stream-parse a single Antigravity transcript.jsonl line-by-line with zero full-file buffering."""
    turns = 0
    tool_calls = 0
    fast_calls = 0
    fast_logical_ops = 0
    total_logical_ops = 0
    uncached_in = 0
    cache_read = 0
    cache_write_tok = 0
    output_tok = 0
    timed_output_tok = 0
    timed_duration_s = 0.0
    tool_return_bytes = 0
    high_150k = 0
    high_300k = 0
    long_sse_60 = 0
    long_sse_120 = 0
    sse_errors = 0
    total_errors = 0
    mid_turn_collapses = 0
    pure_mid_turn_collapses = 0
    uncached_rebill_tokens = 0
    turn0_overhead_tokens = 0
    had_real_sys_msg = False
    had_compact = False
    had_err_since = False
    prev_model = ""
    last_model_seen = ""
    usage_events: list[dict[str, Any]] = []
    checkpoint_steps_excluded = 0
    mm_tool_turns = 0
    mm_user_turns = 0
    rc_total = 0
    rc_full = 0
    rc_single = 0
    solo_ui_turns = 0
    prefix_aligned_num = 0
    prefix_aligned_den = 0
    prev_total_ctx = 0
    prev_ts: float | None = None
    first_user_text = ""
    session_kind = "main"

    try:
        with transcript_path.open("r", encoding="utf-8", errors="replace") as fh:
            for raw_line in fh:
                line = raw_line.strip()
                if not line:
                    continue
                try:
                    st = json.loads(line)
                except Exception:
                    continue
                if not isinstance(st, dict):
                    continue
                ts = _parse_ts(st.get("timestamp") or st.get("createdAt") or st.get("created_at"))
                if since_ts is not None and ts is not None and ts < since_ts:
                    continue
                if until_ts is not None and ts is not None and ts > until_ts:
                    continue

                stype = str(st.get("type") or "")
                if stype == "USER_INPUT":
                    txt = str(st.get("text") or st.get("content") or "")
                    if not first_user_text:
                        first_user_text = txt[:400]
                        if "[swarm" in first_user_text.lower() or "swarm worker" in first_user_text.lower():
                            session_kind = "swarm"
                        elif st.get("parentConversationId") or st.get("isSubagent"):
                            session_kind = "subagent"
                    if st.get("images") or st.get("attachments") or _IMAGE_EXT_RE.search(txt):
                        mm_user_turns += 1
                    continue

                if stype == "CHECKPOINT":
                    had_compact = True
                    checkpoint_steps_excluded += 1
                    prev_total_ctx = 0
                    prev_model = ""
                    had_real_sys_msg = False
                    had_err_since = False
                    continue

                if stype == "SYSTEM_MESSAGE":
                    if str(st.get("content") or "").strip():
                        had_real_sys_msg = True
                    continue

                if stype == "ERROR_MESSAGE":
                    total_errors += 1
                    had_err_since = True
                    err_txt = str(st.get("error") or st.get("message") or "").lower()
                    if any(k in err_txt for k in ("eof", "sse", "broken pipe", "stream", "timeout", "disconnect")):
                        sse_errors += 1
                    prev_ts = ts
                    continue

                if stype == "TOOL_RESULT":
                    tool_return_bytes += len(raw_line.encode("utf-8"))
                    continue

                if stype == "PLANNER_RESPONSE":
                    turns += 1
                    in_t = int(st.get("input_tokens") or st.get("inputTokens") or 0)
                    cr_t = int(st.get("cache_read_tokens") or st.get("cacheReadTokens") or 0)
                    out_t = int(st.get("output_tokens") or st.get("outputTokens") or 0)
                    cur_model = str(st.get("model") or "")
                    if cur_model:
                        last_model_seen = cur_model
                    from core.cost_model import parse_billable_usage_step
                    ev = parse_billable_usage_step(st)
                    if ev is not None:
                        usage_events.append(ev)
                        cache_write_tok += int(ev["cache_write_tokens"])
                    uncached_in += in_t
                    cache_read += cr_t
                    output_tok += out_t
                    cur_ctx = in_t + cr_t
                    if turn0_overhead_tokens == 0 and in_t > 0 and cr_t == 0:
                        turn0_overhead_tokens = in_t
                    if cur_ctx >= 150_000:
                        high_150k += 1
                    if cur_ctx >= 300_000:
                        high_300k += 1

                    gap_s = (ts - prev_ts) if (prev_ts is not None and ts is not None) else None
                    if (
                        prev_total_ctx >= 8000
                        and cur_model
                        and cur_model == prev_model
                        and not had_compact
                        and not had_real_sys_msg
                        and (cr_t == 0 or (cur_ctx > 0 and (cr_t / cur_ctx) < 0.05))
                        and (gap_s is None or 0.0 <= gap_s <= 180.0)
                    ):
                        mid_turn_collapses += 1
                        if not had_err_since:
                            pure_mid_turn_collapses += 1
                        uncached_rebill_tokens += min(in_t, prev_total_ctx)

                    if prev_total_ctx >= 10_000 and prev_ts is not None and ts is not None and 0 < (ts - prev_ts) <= 60.0:
                        prefix_aligned_num += min(cr_t, prev_total_ctx)
                        prefix_aligned_den += prev_total_ctx

                    had_compact = False
                    had_real_sys_msg = False
                    had_err_since = False
                    prev_model = cur_model

                    dur = st.get("durationSec") or st.get("duration_sec")
                    if dur is None and prev_ts is not None and ts is not None and 0 < (ts - prev_ts) < 600:
                        dur = ts - prev_ts
                    if isinstance(dur, (int, float)) and dur > 0:
                        timed_output_tok += out_t
                        timed_duration_s += float(dur)
                        if dur >= 60.0:
                            long_sse_60 += 1
                        if dur >= 120.0:
                            long_sse_120 += 1

                    tcalls = st.get("tool_calls") or st.get("toolCalls") or []
                    if isinstance(tcalls, list) and tcalls:
                        t_names = [str(tc.get("name") or tc.get("tool") or "") for tc in tcalls if isinstance(tc, dict)]
                        if t_names and all(n in ("update_steps", "update_focus") for n in t_names):
                            solo_ui_turns += 1
                        saw_img = False
                        for tc in tcalls:
                            if not isinstance(tc, dict):
                                continue
                            tname = str(tc.get("name") or tc.get("tool") or "")
                            targs = tc.get("args") or tc.get("arguments") or {}
                            tool_calls += 1
                            ops = _logical_ops_for_tool(tname, targs)
                            total_logical_ops += ops
                            if any(ft in tname for ft in FAST_TOOL_NAMES):
                                fast_calls += 1
                                fast_logical_ops += ops
                            if "run_checks" in tname and isinstance(targs, dict):
                                rc_total += 1
                                if str(targs.get("outputMode") or "").lower() == "full":
                                    rc_full += 1
                                cmds = targs.get("commands")
                                if isinstance(cmds, list) and len(cmds) == 1:
                                    rc_single += 1
                            if "read_file" in tname and isinstance(targs, dict):
                                p_arg = str(targs.get("Path") or targs.get("path") or "")
                                if _IMAGE_EXT_RE.search(p_arg):
                                    saw_img = True
                        if saw_img:
                            mm_tool_turns += 1

                    prev_total_ctx = cur_ctx
                    prev_ts = ts
                    continue

                if stype == "TOOL_CALL":
                    tname = str(st.get("tool") or st.get("name") or "")
                    targs = st.get("args") or st.get("arguments") or {}
                    tool_calls += 1
                    ops = _logical_ops_for_tool(tname, targs)
                    total_logical_ops += ops
                    if any(ft in tname for ft in FAST_TOOL_NAMES):
                        fast_calls += 1
                        fast_logical_ops += ops
    except PermissionError as exc:
        return {"skipped": True, "reason": f"EACCES/EPERM: {exc}", "path": str(transcript_path)}
    except OSError as exc:
        return {"skipped": True, "reason": str(exc), "path": str(transcript_path)}

    tot_in = uncached_in + cache_read
    hit_pct = round((cache_read / tot_in) * 100.0, 1) if tot_in > 0 else 0.0
    cid = transcript_path.parent.parent.parent.name
    return {
        "skipped": False,
        "conversation_id": cid,
        "path": str(transcript_path),
        "surface": _detect_surface_from_path(transcript_path),
        "kind": session_kind,
        "accelerated": fast_calls > 0,
        "turns": turns,
        "tool_calls": tool_calls,
        "logical_ops": max(total_logical_ops, tool_calls),
        "fast_tool_calls": fast_calls,
        "fast_logical_ops": fast_logical_ops,
        "uncached_input_tokens": uncached_in,
        "cache_read_tokens": cache_read,
        "cache_write_tokens": cache_write_tok,
        "output_tokens": output_tok,
        "core_tokens_excl_cache_write": tot_in + output_tok,
        "cumulative_tokens": tot_in + cache_write_tok + output_tok,
        "model_name": last_model_seen,
        "usage_events": usage_events,
        "checkpoint_steps_excluded": checkpoint_steps_excluded,
        "cache_hit_pct": hit_pct,
        "prefix_aligned_num": prefix_aligned_num,
        "prefix_aligned_den": prefix_aligned_den,
        "timed_output_tokens": timed_output_tok,
        "timed_duration_s": timed_duration_s,
        "tool_return_bytes": tool_return_bytes,
        "high_150k_turns": high_150k,
        "high_300k_turns": high_300k,
        "long_sse_60_turns": long_sse_60,
        "long_sse_120_turns": long_sse_120,
        "sse_errors": sse_errors,
        "total_errors": total_errors,
        "mid_turn_collapses": mid_turn_collapses,
        "pure_mid_turn_collapses": pure_mid_turn_collapses,
        "uncached_rebill_tokens": uncached_rebill_tokens,
        "turn0_overhead_tokens": turn0_overhead_tokens,
        "mm_tool_turns": mm_tool_turns,
        "mm_user_turns": mm_user_turns,
        "rc_total": rc_total,
        "rc_full": rc_full,
        "rc_single": rc_single,
        "solo_ui_turns": solo_ui_turns,
    }


def collect_local_transcripts(store: ACPStore | None = None, limit: int = 50) -> tuple[list[Path], list[dict[str, str]]]:
    """Discover local Antigravity transcripts across Desktop, CLI, IDE, and ACPStore."""
    found: list[tuple[float, Path]] = []
    seen: set[str] = set()
    skipped: list[dict[str, str]] = []

    def _add(p: Path) -> None:
        try:
            key = str(p.resolve())
            if key in seen or not p.is_file():
                return
            seen.add(key)
            found.append((p.stat().st_mtime, p))
        except PermissionError as exc:
            skipped.append({"path": str(p), "reason": f"EACCES/EPERM: {exc}"})
        except OSError:
            pass

    if store is not None:
        try:
            with store._connect() as conn:
                rows = conn.execute("SELECT transcript_path FROM sessions ORDER BY updated_at DESC LIMIT ?", (limit * 2,)).fetchall()
            for r in rows:
                if r["transcript_path"]:
                    _add(Path(r["transcript_path"]))
        except Exception:
            pass

    home = Path.home()
    roots = [
        default_app_data_dir() / "brain",
        home / ".gemini" / "antigravity" / "brain",
        home / ".gemini" / "antigravity-cli" / "brain",
        home / ".gemini" / "antigravity-ide" / "brain",
    ]
    env_ad = os.environ.get("ANTIGRAVITY_APP_DATA_DIR")
    if env_ad:
        roots.insert(0, Path(env_ad) / "brain")

    for r in roots:
        if not r.is_dir():
            continue
        try:
            for tp in r.glob("*/.system_generated/logs/transcript.jsonl"):
                _add(tp)
        except PermissionError as exc:
            skipped.append({"path": str(r), "reason": f"EACCES/EPERM: {exc}"})
        except OSError:
            pass

    found.sort(key=lambda x: -x[0])
    return [p for _, p in found[:limit]], skipped


def aggregate_sessions(rows: list[dict[str, Any]]) -> dict[str, Any]:
    if not rows:
        return {
            "sessions": 0,
            "turns": 0,
            "tool_calls": 0,
            "logical_ops": 0,
            "avg_turns": 0.0,
            "avg_tool_calls": 0.0,
            "avg_cache_hit_pct": 0.0,
            "prefix_alignment_pct": 0.0,
            "avg_tokens_per_turn": 0,
            "turns_per_10_ops": 0.0,
            "packing_ratio": 0.0,
            "weighted_eq_per_op": 0,
            "effective_tps": 0.0,
            "upload_kb_per_op": 0.0,
            "high_150k_turns": 0,
            "high_300k_turns": 0,
            "long_sse_60_turns": 0,
            "long_sse_120_turns": 0,
            "sse_errors": 0,
            "total_errors": 0,
            "mid_turn_collapses": 0,
            "pure_mid_turn_collapses": 0,
            "uncached_rebill_tokens": 0,
            "avg_turn0_overhead_tokens": 0,
            "mm_tool_turns": 0,
            "mm_user_turns": 0,
            "rc_total": 0,
            "rc_full": 0,
            "rc_single": 0,
            "solo_ui_turns": 0,
        }
    n = len(rows)
    turns = sum(r["turns"] for r in rows)
    tcalls = sum(r["tool_calls"] for r in rows)
    lops = sum(r["logical_ops"] for r in rows)
    fcalls = sum(r["fast_tool_calls"] for r in rows)
    flops = sum(r["fast_logical_ops"] for r in rows)
    uncached = sum(r["uncached_input_tokens"] for r in rows)
    cread = sum(r["cache_read_tokens"] for r in rows)
    cwrite = sum(int(r.get("cache_write_tokens") or 0) for r in rows)
    out_t = sum(r["output_tokens"] for r in rows)
    cum_tok = sum(r["cumulative_tokens"] for r in rows)
    p_num = sum(r["prefix_aligned_num"] for r in rows)
    p_den = sum(r["prefix_aligned_den"] for r in rows)
    timed_out = sum(r["timed_output_tokens"] for r in rows)
    timed_s = sum(r["timed_duration_s"] for r in rows)
    up_bytes = sum(r["tool_return_bytes"] for r in rows)
    weighted_eq = uncached + 0.1 * cread + 5.0 * out_t
    return {
        "sessions": n,
        "turns": turns,
        "tool_calls": tcalls,
        "logical_ops": lops,
        "avg_turns": round(turns / n, 1),
        "avg_tool_calls": round(tcalls / n, 1),
        "avg_cache_hit_pct": round((cread / (uncached + cread)) * 100.0, 1) if (uncached + cread) > 0 else 0.0,
        "prefix_alignment_pct": round((p_num / p_den) * 100.0, 1) if p_den > 0 else 0.0,
        "avg_tokens_per_turn": int(round(cum_tok / max(1, turns))),
        "turns_per_10_ops": round((turns / max(1, lops)) * 10.0, 2),
        "packing_ratio": round(flops / fcalls, 2) if fcalls > 0 else 0.0,
        "weighted_eq_per_op": int(round(weighted_eq / max(1, lops))),
        "effective_tps": round(timed_out / timed_s, 1) if timed_s > 0 else 0.0,
        "upload_kb_per_op": round((up_bytes / 1024.0) / max(1, lops), 2),
        "high_150k_turns": sum(r["high_150k_turns"] for r in rows),
        "high_300k_turns": sum(r["high_300k_turns"] for r in rows),
        "long_sse_60_turns": sum(r["long_sse_60_turns"] for r in rows),
        "long_sse_120_turns": sum(r["long_sse_120_turns"] for r in rows),
        "sse_errors": sum(r["sse_errors"] for r in rows),
        "total_errors": sum(r.get("total_errors", 0) for r in rows),
        "mid_turn_collapses": sum(r.get("mid_turn_collapses", 0) for r in rows),
        "pure_mid_turn_collapses": sum(r.get("pure_mid_turn_collapses", 0) for r in rows),
        "uncached_rebill_tokens": sum(r.get("uncached_rebill_tokens", 0) for r in rows),
        "avg_turn0_overhead_tokens": int(
            round(
                sum(r.get("turn0_overhead_tokens", 0) for r in rows if r.get("turn0_overhead_tokens", 0) > 0)
                / max(1, sum(1 for r in rows if r.get("turn0_overhead_tokens", 0) > 0))
            )
        ),
        "mm_tool_turns": sum(r["mm_tool_turns"] for r in rows),
        "mm_user_turns": sum(r["mm_user_turns"] for r in rows),
        "rc_total": sum(r["rc_total"] for r in rows),
        "rc_full": sum(r["rc_full"] for r in rows),
        "rc_single": sum(r["rc_single"] for r in rows),
        "solo_ui_turns": sum(r["solo_ui_turns"] for r in rows),
        "uncached_input_tokens": uncached,
        "cache_read_tokens": cread,
        "cache_write_tokens": cwrite,
        "output_tokens": out_t,
        "core_tokens_excl_cache_write": uncached + cread + out_t,
        "total_tokens": uncached + cread + cwrite + out_t,
    }


def evaluate_actionable_diagnostics(metrics: dict[str, Any]) -> list[str]:
    """Dual-condition volume+rate Actionable Diagnostics (agy-fast #177 parity)."""
    diags: list[str] = []
    turns = max(1, metrics["turns"])
    if metrics["high_300k_turns"] >= 5 and (metrics["high_300k_turns"] / turns) >= 0.10:
        diags.append(
            f"High-context drift: {metrics['high_300k_turns']} turns >=300k tokens ({metrics['high_300k_turns']*100/turns:.1f}%) — trigger manual compress / `/compact` earlier (~150k-200k)."
        )
    if metrics["rc_total"] >= 3 and metrics["rc_full"] >= 2 and (metrics["rc_full"] / metrics["rc_total"]) >= 0.30:
        diags.append(
            f"`run_checks` full-mode overuse: {metrics['rc_full']}/{metrics['rc_total']} calls used outputMode='full' — default to 'compact'."
        )
    if metrics["rc_total"] >= 3 and metrics["rc_single"] >= 3 and (metrics["rc_single"] / metrics["rc_total"]) >= 0.40:
        diags.append(
            f"Single-command `run_checks`: {metrics['rc_single']}/{metrics['rc_total']} calls ran only 1 command — keep single short commands on `run_command`."
        )
    if metrics["solo_ui_turns"] >= 3 and (metrics["solo_ui_turns"] / turns) >= 0.05:
        diags.append(
            f"Solo UI progress turns: {metrics['solo_ui_turns']} turns emitted only `update_steps`/`update_focus` — always call them in parallel with real tool calls."
        )
    if metrics["mm_tool_turns"] >= 3 and metrics["high_150k_turns"] >= 3:
        diags.append(
            f"High-context image reads detected ({metrics['mm_tool_turns']} tool-image turns) — delegate bulk/high-context screenshots to text-only subagents."
        )
    if metrics.get("mid_turn_collapses", 0) >= 2:
        diags.append(
            f"Mid-turn KV cache collapses: {metrics['mid_turn_collapses']} same-model drops to 0 (~{metrics.get('uncached_rebill_tokens', 0):,} uncached re-billed tokens) — keep context <=100K-150K & run `bili.py kv-audit`."
        )
    if metrics.get("total_errors", 0) >= 10:
        diags.append(
            f"High ERROR_MESSAGE retry count: {metrics['total_errors']} error events across scanned sessions — inspect `bili.py kv-audit` for quota drain."
        )
    if metrics.get("avg_turn0_overhead_tokens", 0) >= 35000:
        diags.append(
            f"Heavy Turn-0 prefix overhead (~{metrics['avg_turn0_overhead_tokens']:,} cold input tokens) — run `bili.py audit` to trim unused MCP servers/rules/skills."
        )
    return diags


def run_benchmark_analysis(
    store: ACPStore | None = None,
    *,
    paths: list[Path] | None = None,
    limit: int = 25,
    since: str | None = None,
    until: str | None = None,
    days: float | None = None,
    split_usage: bool = False,
) -> dict[str, Any]:
    since_ts = parse_time_filter(since)
    if days is not None and since_ts is None:
        since_ts = (datetime.now(timezone.utc) - timedelta(days=float(days))).timestamp()
    until_ts = parse_time_filter(until)

    if paths:
        candidates = paths
        skipped: list[dict[str, str]] = []
    else:
        candidates, skipped = collect_local_transcripts(store, limit=limit)

    rows: list[dict[str, Any]] = []
    for p in candidates:
        res = stream_analyze_transcript(p, since_ts=since_ts, until_ts=until_ts)
        if res.get("skipped"):
            skipped.append({"path": str(p), "reason": str(res.get("reason"))})
            continue
        if res["turns"] == 0 and res["cumulative_tokens"] == 0:
            continue
        rows.append(res)

    accel = [r for r in rows if r["accelerated"]]
    baseline = [r for r in rows if not r["accelerated"]]
    overall = aggregate_sessions(rows)
    by_kind = {k: aggregate_sessions([r for r in rows if r["kind"] == k]) for k in ("main", "subagent", "swarm")}
    by_surface = {s: aggregate_sessions([r for r in rows if r["surface"] == s]) for s in ("desktop", "cli", "ide")}
    guard_saved = 0
    if store is not None:
        try:
            guard_saved = int(store.get_guard().get_savings_summary().get("global_guard_saved_tokens", 0))
        except Exception:
            pass

    cost_estimate: dict[str, Any] = {}
    try:
        from core.cost_model import compute_events_cost
        # Resolve registered session fallback models from store (unified fallback order with `bili.py cost`)
        path_to_model: dict[str, str] = {}
        if store is not None:
            try:
                target_paths = [str(r.get("path") or "").strip() for r in rows if str(r.get("path") or "").strip()]
                path_to_model = store.lookup_session_models_by_paths(target_paths)
            except Exception:
                path_to_model = {}
        all_events: list[dict[str, Any]] = []
        total_ckpt_excl = 0
        for r in rows:
            rp = str(r.get("path") or "").strip()
            sess_fb = path_to_model.get(str(Path(rp).resolve()).lower(), "") if rp else ""
            for ev in (r.get("usage_events") or []):
                ev_m = str(ev.get("model") or "").strip()
                if (not ev_m or ev_m.lower() == "auto") and sess_fb:
                    all_events.append({**ev, "model": sess_fb})
                else:
                    all_events.append(ev)
            total_ckpt_excl += int(r.get("checkpoint_steps_excluded") or 0)
        cost_estimate = compute_events_cost(
            all_events,
            guard_saved_tokens=guard_saved,
            checkpoint_steps_excluded=total_ckpt_excl,
        )
    except Exception:
        cost_estimate = {}

    return {
        "sessions_analyzed": len(rows),
        "skipped_files": skipped[:10],
        "overall": overall,
        "accelerated_group": aggregate_sessions(accel),
        "baseline_group": aggregate_sessions(baseline),
        "by_kind": by_kind,
        "by_surface": by_surface,
        "diagnostics": evaluate_actionable_diagnostics(overall),
        "global_guard_saved_tokens": guard_saved,
        "cost_estimate": cost_estimate,
        "split_usage": split_usage,
        "sessions": [
            {
                "conversation_id": r["conversation_id"],
                "surface": r["surface"],
                "kind": r["kind"],
                "accelerated": r["accelerated"],
                "turns": r["turns"],
                "tool_calls": r["tool_calls"],
                "logical_ops": r["logical_ops"],
                "fast_tool_calls": r["fast_tool_calls"],
                "cumulative_tokens": r["cumulative_tokens"],
                "cache_hit_pct": r["cache_hit_pct"],
            }
            for r in rows[:20]
        ],
    }


def format_benchmark_markdown(report: dict[str, Any], version: str) -> str:
    ov = report["overall"]
    acc = report["accelerated_group"]
    base = report["baseline_group"]
    lines = [
        f"=== Billion Context Studio v{version} Offline Benchmark (agy-fast Engine) ===",
        f"Analyzed Sessions   : {report['sessions_analyzed']} (Accelerated={acc['sessions']}, Baseline={base['sessions']})",
        f"Overall             : turns={ov['turns']} | ops={ov['logical_ops']} | turns/10-ops={ov['turns_per_10_ops']} | packing={ov['packing_ratio']}x | eq/op={ov['weighted_eq_per_op']:,} | cache={ov['avg_cache_hit_pct']}% | prefix_align={ov['prefix_alignment_pct']}% | tps={ov['effective_tps']}",
        f"Accelerated Avg     : turns={acc['avg_turns']} | tools={acc['avg_tool_calls']} | turns/10-ops={acc['turns_per_10_ops']} | packing={acc['packing_ratio']}x | cache_hit={acc['avg_cache_hit_pct']}% | tok/turn={acc['avg_tokens_per_turn']:,}",
        f"Baseline Avg        : turns={base['avg_turns']} | tools={base['avg_tool_calls']} | turns/10-ops={base['turns_per_10_ops']} | cache_hit={base['avg_cache_hit_pct']}% | tok/turn={base['avg_tokens_per_turn']:,}",
        f"Context & SSE       : >=150k={ov['high_150k_turns']} | >=300k={ov['high_300k_turns']} | SSE>=60s={ov['long_sse_60_turns']} | SSE>=120s={ov['long_sse_120_turns']} | errors={ov.get('total_errors', ov['sse_errors'])} | collapses={ov.get('mid_turn_collapses', 0)} (rebill={ov.get('uncached_rebill_tokens', 0):,})",
        f"Total Guard Saved   : {report['global_guard_saved_tokens']:,} tokens",
    ]
    ce = report.get("cost_estimate") or {}
    if ce:
        ct = ce.get("tokens") or {}
        lines.append(
            f"Est. Cost (USD)     : actual=${ce.get('actual_usd', 0.0):.6f} | "
            f"cache_saved=${ce.get('cache_saved_usd', 0.0):.6f} | "
            f"compress_saved=${ce.get('compress_saved_usd', 0.0):.6f} | "
            f"tokens={ct.get('input', 0):,}/{ct.get('cached', 0):,}/{ct.get('output', 0):,} ({ce.get('model_key', 'default')})"
        )
    if report.get("diagnostics"):
        lines.append("Actionable Diagnostics:")
        for d in report["diagnostics"]:
            lines.append(f"  - {d}")
    if report.get("skipped_files"):
        lines.append(f"Skipped (EACCES/IO) : {len(report['skipped_files'])} file(s)")
    return "\n".join(lines)

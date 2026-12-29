"""Antigravity 5-Stage Lifecycle Hook Runner for Billion-Context v3.0.

Fuses `billion-context` ACP with `Antigravity-agy-dart` Quota & KV-Cache Guards:
  - SessionStart  : Workspace layout digest, continuity ledger, pins, milestones, HUD auto-start.
  - PreToolUse    : 4-tier file read quota guard + compact symbol outline, duplicate-read dedup,
                    sensitive file blocking, transparent CLI noise trimming (`cli_filter.py`),
                    and Watchdog `TOOL_RUNNING` lease.
  - PostToolUse   : Edit invalidation of `file_reads`, `modified_files` & `last_test_status`
                    tracking for crash rescue, heavy tool telemetry, Watchdog refresh.
  - PreInvocation : Zero-prefix-pollution UI-only alerts (`systemMessage=""` + `user_markdown`)
                    for Loop Watch & Cache Cooling, plus hysteresis-gated ACP fold nudges.
  - Stop          : Watchdog `IDLE` transition & background checkpoint snapshot (`decision="allow"`).

Guaranteed Fail-Open & 0-byte stderr.
"""

from __future__ import annotations

import base64
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

PLUGIN_ROOT = Path(__file__).resolve().parent.parent
if str(PLUGIN_ROOT) not in sys.path:
    sys.path.insert(0, str(PLUGIN_ROOT))

from typing import TYPE_CHECKING
if TYPE_CHECKING:
    from core.acp_store import ACPStore


def _load_plugin_version() -> str:
    try:
        meta = json.loads((PLUGIN_ROOT / "plugin.json").read_text(encoding="utf-8"))
        v = str(meta.get("version") or "").strip()
        if v:
            return v
    except Exception:
        pass
    return "unknown"


PLUGIN_VERSION = _load_plugin_version()


def _make_system_step(text: str) -> dict[str, Any]:
    return {"systemMessage": {"systemMessage": text}}


def _make_ui_only_step(markdown_text: str) -> dict[str, Any]:
    """Zero-prefix-pollution alert: visible to user in UI, 0 tokens sent to LLM!"""
    return {
        "systemMessage": {
            "systemMessage": "",
            "metadata": {"user_markdown": markdown_text},
        }
    }


def _detect_workspace_scripts(root: Path) -> list[str]:
    """Detect common build/test/lint entrypoints in <5ms (pure stdlib)."""
    detected: list[str] = []
    pkg_json = root / "package.json"
    if pkg_json.is_file():
        try:
            data = json.loads(pkg_json.read_text(encoding="utf-8", errors="ignore"))
            scripts = data.get("scripts")
            if isinstance(scripts, dict) and scripts:
                keys = [k for k in ("dev", "build", "test", "lint", "typecheck", "check") if k in scripts]
                if not keys:
                    keys = list(scripts.keys())[:5]
                detected.append("npm:" + ",".join(keys[:6]))
        except Exception:
            pass
    if (root / "pyproject.toml").is_file() or (root / "pytest.ini").is_file():
        detected.append("python:pytest")
    elif (root / "tests").is_dir():
        detected.append("python:unittest")
    if (root / "Cargo.toml").is_file():
        detected.append("cargo:check,test")
    if (root / "go.mod").is_file():
        detected.append("go:test")
    if (root / "Makefile").is_file():
        try:
            mk = (root / "Makefile").read_text(encoding="utf-8", errors="ignore")[:4096]
            targets = []
            for ln in mk.splitlines():
                if ":" in ln and not ln.startswith(("\t", " ", "#", ".")):
                    t = ln.split(":", 1)[0].strip()
                    if t and t.replace("-", "").replace("_", "").isalnum() and t not in targets:
                        targets.append(t)
                        if len(targets) >= 5:
                            break
            if targets:
                detected.append("make:" + ",".join(targets))
        except Exception:
            pass
    return detected


def _scan_workspace_layout(ws_paths: list[str], cwd: str | None) -> str:
    """Fast (<50ms, <=1.5KB) agy-fast v0.3.5 2-level workspace snapshot: tree, manifests, scripts, Env, & git."""
    from core.agy_snapshot import build_workspace_snapshot

    target = ws_paths[0] if ws_paths else (cwd or "")
    if not target:
        return ""
    return build_workspace_snapshot(target, max_bytes=1400)


def handle_session_start(store: ACPStore, payload: dict[str, Any]) -> dict[str, Any]:
    from core.acp_store import normalize_workspace_key
    cid = payload.get("conversationId") or ""
    ws_paths = payload.get("workspacePaths") or []
    cwd = payload.get("cwd")
    if not cid:
        return {}

    guard = store.get_guard()

    sess = store.register_session(
        conversation_id=cid,
        transcript_path=payload.get("transcriptPath"),
        artifact_dir=payload.get("artifactDirectoryPath"),
        workspace_paths=ws_paths,
        cwd=cwd,
        model_name=payload.get("modelName"),
    )

    ws_key = normalize_workspace_key(ws_paths, cwd)
    guard.update_lease(cid, phase="IDLE", workspace_key=ws_key, reset_keepalive_count=True)

    from core.agy_compat import format_session_start_compat_notice, resolve_host_compat, resolve_session_workspace_dir
    from core.agy_snapshot import detect_oversized_workspace_rule_files, format_rule_limit_notice

    resolved_ws = resolve_session_workspace_dir(payload, PLUGIN_ROOT)
    eff_ws_paths = ws_paths or ([str(resolved_ws)] if resolved_ws else [])
    eff_cwd = str(resolved_ws) if resolved_ws else cwd

    pins = store.list_pins(conversation_id=cid, workspace_key=ws_key)
    milestones = [
        b for b in store.get_active_blocks(cid, include_workspace_milestones=True)
        if int(b.get("tier", 1)) >= 2
    ]
    latest_cp = store.get_latest_checkpoint(workspace_key=ws_key) if ws_key else None
    ws_ledger = store.get_workspace_ledger(ws_key, cid)
    layout_str = _scan_workspace_layout(eff_ws_paths, eff_cwd)
    oversized_rules = detect_oversized_workspace_rule_files(resolved_ws) if resolved_ws else []
    rule_notice = format_rule_limit_notice(oversized_rules)
    compat = resolve_host_compat(
        transcript_path=payload.get("transcriptPath"),
        artifact_dir=payload.get("artifactDirectoryPath"),
        model_name=payload.get("modelName"),
    )
    compat_notice = format_session_start_compat_notice(compat)

    settings = guard.get_settings()
    lines = [
        f"<acp-session conversation_id=\"{cid}\" parent=\"{sess.get('parent_conversation_id') or 'root'}\">",
        f"Billion-Context V{PLUGIN_VERSION.split('.')[0]} active (Extreme Auto-Compression Closed Loop: 18-Lang Skeleton Read Guard + Burst Cap + Idle Foreground Auto-/compact + One-Click Manual Checkpoint & /compact + Full agy-fast v0.3.5 Acceleration + Zero-LLM LSM T1/T2/T3 + Orchestrator-Aware KV-Cache Guard + Atomic WAL apply_edits + Crash Rescue). "
        "Core tools: `acp_status`, `compress`, `decompress`, `search_context`, `batch_search`, `quick_outline`, `read_slices`, "
        "`apply_edits`, `run_checks`, `ctx_index`, `ctx_execute`, `ctx_rescue`, `context_estimator_ui`.",
    ]
    if settings.get("extreme_auto_compress", False):
        bud_val = int(settings.get("target_context_budget") or 0)
        bud_str = f"{bud_val // 1000}K budget" if bud_val >= 32000 else "adaptive budget"
        lines.append(
            f"Extreme Auto-Compress Active ({bud_str}, 12KB+burst 18-lang skeleton guard, 2.4KB CLI cap, idle foreground auto-/compact): "
            "prefer `quick_outline(mode='skeleton')`, `read_slices(symbols=...)`, and delegate multi-file scans to a `research` subagent."
        )
    if layout_str:
        lines.append(f"Workspace Layout: {layout_str}")
    if rule_notice:
        lines.append(rule_notice)
    if compat_notice:
        lines.append(compat_notice)
    if ws_ledger["workspace_sessions_count"] > 1 or ws_ledger["workspace_cumulative_tokens"] > 0:
        lines.append(
            f"Workspace Continuity Ledger: {ws_ledger['workspace_sessions_count']} session(s), "
            f"{ws_ledger['workspace_cumulative_tokens']:,} cumulative tokens, "
            f"{ws_ledger['workspace_active_blocks']} active LSM block(s)."
        )
    if pins:
        pin_list = "; ".join(
            f"[{p['pin_id']}:{p['category']}] {p['title']}: {p['content'][:150]}"
            for p in pins[:8]
        )
        lines.append(f"Active Workspace Pins ({len(pins)}): {pin_list}")
    if milestones:
        ms_list = "; ".join(f"[{m['block_id']}|T{m['tier']}] {m['title']}" for m in milestones[:5])
        lines.append(f"Workspace Milestone/Epoch Blocks: {ms_list}.")
    if latest_cp and latest_cp.get("conversation_id") != cid:
        goal_hint = f" (goal: {latest_cp['current_goal'][:100]})" if latest_cp.get("current_goal") else ""
        lines.append(
            f"Prior workspace continuation checkpoint available: `{latest_cp['checkpoint_id']}` "
            f"from `{latest_cp['conversation_id']}`{goal_hint}. "
            "Call `handoff_checkpoint(action='latest')` or `ctx_rescue` if resuming earlier work."
        )
    recent_lessons = guard.list_auto_lessons(workspace_key=ws_key, limit=3) if settings.get("auto_lessons", True) else []
    if recent_lessons:
        from core.continuity import setting
        muted = setting(store, "continuity.muted."+ws_key, [])
        recent_lessons = [l for l in recent_lessons if ws_key and l["workspace_key"] == ws_key
                          and l["lesson_id"] not in muted and l["updated_at"][:10] >=
                          time.strftime("%Y-%m-%d", time.gmtime(time.time()-180*86400))]
    if recent_lessons:
        lsn_txt = "; ".join(f"{l['symptom'][:60]} -> {l['fix_hint'][:60]}" for l in recent_lessons)
        lines.append(f"Auto-Lessons (recent fixes): {lsn_txt}")
    lines.append("</acp-session>")
    return {"injectSteps": [_make_system_step("\n".join(lines))]}


def _ps_quote(val: str) -> str:
    """Single-quote a string safely for Windows PowerShell (no $ interpolation or space splitting)."""
    return "'" + str(val).replace("'", "''") + "'"


def _build_cli_filter_command(
    py_exe: str,
    filter_script: Path,
    cid: str,
    data_dir: Path,
    cmd_line: str,
    max_bytes: int = 6144,
) -> str:
    """Build a shell-safe Base64 `cli_filter.py` invocation (PowerShell `& '...'` on Windows, `shlex.quote` on POSIX)."""
    cmd_b64 = base64.b64encode(cmd_line.encode("utf-8")).decode("ascii")
    if sys.platform == "win32":
        return (
            f"& {_ps_quote(py_exe)} {_ps_quote(str(filter_script))} "
            f"--cid {_ps_quote(cid)} --data-dir {_ps_quote(str(data_dir))} "
            f"--max-bytes {int(max_bytes)} --cmd-b64 {_ps_quote(cmd_b64)}"
        )
    import shlex

    return (
        f"{shlex.quote(py_exe)} {shlex.quote(str(filter_script))} "
        f"--cid {shlex.quote(cid)} --data-dir {shlex.quote(str(data_dir))} "
        f"--max-bytes {int(max_bytes)} --cmd-b64 {shlex.quote(cmd_b64)}"
    )


def _compute_adaptive_cli_max_bytes(store: ACPStore, cid: str, settings: dict[str, Any]) -> int:
    """Tighten CLI output inline ceiling: 2.4KB in extreme mode, 3.6KB under 100K/high-pressure, 6KB normal."""
    if settings.get("extreme_auto_compress", False):
        return 2400
    cfg_budget = int(settings.get("target_context_budget") or 0)
    if 32000 <= cfg_budget <= 128000:
        return 3600
    if cid:
        try:
            with store._connect() as conn:
                row = conn.execute(
                    "SELECT last_input_tokens, last_cache_read_tokens, physical_window FROM sessions WHERE conversation_id = ?",
                    (cid,),
                ).fetchone()
            if row:
                cur_tok = int(row["last_input_tokens"] or 0) + int(row["last_cache_read_tokens"] or 0)
                phys_w = max(1, int(row["physical_window"] or 512_000))
                eff_w = min(phys_w, cfg_budget) if cfg_budget >= 32000 else phys_w
                if cur_tok / max(1, eff_w) >= 0.72:
                    return 3600
        except Exception:
            pass
    return 6144


def handle_pre_tool_use(store: ACPStore, payload: dict[str, Any]) -> dict[str, Any]:
    from core.acp_store import normalize_workspace_key
    cid = payload.get("conversationId") or ""
    tc = payload.get("toolCall") or {}
    tname = str(tc.get("name") or "")
    targs = tc.get("args") or {}
    if not isinstance(targs, dict):
        return {"decision": "allow"}

    guard = store.get_guard()
    ws_key = normalize_workspace_key(payload.get("workspacePaths") or [], payload.get("cwd"))
    if cid:
        guard.update_lease(cid, phase="TOOL_RUNNING", detail=tname, workspace_key=ws_key)

    if tname in ("read_file", "view_file") and cid:
        res = guard.evaluate_pre_read(cid, targs)
        if isinstance(res, dict) and res.get("image_highwater") and res.get("warning"):
            try:
                now_iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
                with store._connect() as conn:
                    conn.execute(
                        """
                        INSERT INTO plugin_settings (key, value_json, updated_at)
                        VALUES (?, ?, ?)
                        ON CONFLICT(key) DO UPDATE SET value_json = excluded.value_json, updated_at = excluded.updated_at
                        """,
                        (
                            f"_img_warn_{cid}",
                            json.dumps({"ts": time.time(), "msg": str(res["warning"])}, ensure_ascii=False),
                            now_iso,
                        ),
                    )
            except Exception:
                pass
            return {"decision": "allow"}
        return res

    if tname == "run_command":
        settings = guard.get_settings()
        cmd_line = str(targs.get("CommandLine") or "")
        is_daemon = bool(targs.get("IsDaemon", False))
        from core.guard_engine import is_safe_filterable_command
        if settings.get("cli_noise_filter", True) and not is_daemon and is_safe_filterable_command(cmd_line):
            filter_script = PLUGIN_ROOT / "scripts" / "cli_filter.py"
            if filter_script.exists():
                max_b = _compute_adaptive_cli_max_bytes(store, cid, settings)
                rewritten = _build_cli_filter_command(
                    sys.executable, filter_script, cid, store.data_dir, cmd_line, max_bytes=max_b
                )
                return {
                    "decision": "allow",
                    "overwrite": {"CommandLine": rewritten},
                }

    return {"decision": "allow"}


def handle_post_tool_use(store: ACPStore, payload: dict[str, Any]) -> dict[str, Any]:
    from core.acp_store import normalize_workspace_key, estimate_tokens
    cid = payload.get("conversationId") or ""
    if not cid:
        return {}

    store.register_session(
        conversation_id=cid,
        transcript_path=payload.get("transcriptPath"),
        artifact_dir=payload.get("artifactDirectoryPath"),
        workspace_paths=payload.get("workspacePaths") or [],
        cwd=payload.get("cwd"),
        model_name=payload.get("modelName"),
    )
    guard = store.get_guard()
    tc = payload.get("toolCall") or {}
    tool_name = str(tc.get("name") or "unknown")
    targs = tc.get("args") or {}
    err_str = str(payload.get("error") or "")

    mod_file: str | None = None
    test_status: str | None = None
    if isinstance(targs, dict) and tool_name in (
        "edit_file", "write_file", "replace_file_content", "multi_replace_file_content", "write_to_file"
    ):
        mod_file = str(targs.get("Path") or targs.get("TargetFile") or "") or None
        if mod_file:
            guard.invalidate_file_read(cid, mod_file)

    if tool_name == "run_command" and isinstance(targs, dict):
        cmd_s = str(targs.get("CommandLine") or "")
        if any(k in cmd_s for k in ("pytest", "unittest", "npm test", "cargo test", "go test")):
            test_status = f"FAIL ({err_str[:60]})" if err_str else "PASS"
        # Auto-Lesson capture: remember fail -> edit -> exit 0 loops (zero LLM)
        if guard.get_settings().get("auto_lessons", True):
            ws_key_l = normalize_workspace_key(payload.get("workspacePaths") or [], payload.get("cwd"))
            p_key = f"_pending_fail_{cid}"
            try:
                with store._connect() as conn_l:
                    prow = conn_l.execute("SELECT value_json FROM plugin_settings WHERE key = ?", (p_key,)).fetchone()
                if err_str:
                    with store._connect() as conn_l:
                        conn_l.execute(
                            """
                            INSERT INTO plugin_settings (key, value_json, updated_at)
                            VALUES (?, ?, ?)
                            ON CONFLICT(key) DO UPDATE SET value_json = excluded.value_json, updated_at = excluded.updated_at
                            """,
                            (
                                p_key,
                                json.dumps({"cmd": cmd_s[:100], "err": err_str[:120], "file": mod_file or "", "ts": time.time()}, ensure_ascii=False),
                                time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                            ),
                        )
                elif prow:
                    prev_fail = json.loads(prow["value_json"])
                    if isinstance(prev_fail, dict) and (time.time() - float(prev_fail.get("ts") or 0)) <= 1800:
                        guard.record_auto_lesson(
                            conversation_id=cid,
                            workspace_key=ws_key_l,
                            symptom=f"{prev_fail.get('cmd', '')} 报错: {prev_fail.get('err', '')}",
                            fix_hint=f"修复后运行 `{cmd_s[:80]}` 通过",
                            file_hint=str(prev_fail.get("file") or ""),
                        )
                    with store._connect() as conn_l:
                        conn_l.execute("DELETE FROM plugin_settings WHERE key = ?", (p_key,))
            except Exception:
                pass
    elif mod_file and guard.get_settings().get("auto_lessons", True):
        # Attach last modified file hint onto any pending command failure
        p_key = f"_pending_fail_{cid}"
        try:
            with store._connect() as conn_l:
                prow = conn_l.execute("SELECT value_json FROM plugin_settings WHERE key = ?", (p_key,)).fetchone()
                if prow:
                    prev_fail = json.loads(prow["value_json"])
                    if isinstance(prev_fail, dict):
                        prev_fail["file"] = mod_file
                        conn_l.execute(
                            "UPDATE plugin_settings SET value_json = ? WHERE key = ?",
                            (json.dumps(prev_fail, ensure_ascii=False), p_key),
                        )
        except Exception:
            pass

    guard.update_lease(
        cid,
        phase="LLM_INFLIGHT",
        detail=f"done:{tool_name}",
        modified_file=mod_file,
        last_test_status=test_status,
    )

    step_idx = payload.get("stepIdx")
    args_json = json.dumps(targs if isinstance(targs, dict) else {}, ensure_ascii=False)
    approx = estimate_tokens(args_json)
    if step_idx is not None:
        steps = store.read_transcript_steps(
            payload.get("transcriptPath"),
            start_step=int(step_idx),
            end_step=int(step_idx),
            prefer_full=False,
        )
        if steps:
            approx = max(approx, estimate_tokens(json.dumps(steps[0], ensure_ascii=False)))
    try:
        from core.continuity import log_tool
        log_tool(store, cid, tool_name, args_json, err_str, approx, test_status, mod_file)
    except Exception as exc:
        from core.error_journal import record_silent_error
        record_silent_error("continuity.events", exc, data_dir=store.data_dir)
    if approx >= 180:
        store.record_tool_telemetry(
            conversation_id=cid,
            step_index=int(step_idx) if step_idx is not None else None,
            tool_name=tool_name,
            approx_tokens=approx,
            summary=args_json[:200],
        )
    return {}


def handle_pre_invocation(store: ACPStore, payload: dict[str, Any]) -> dict[str, Any]:
    from core.acp_store import normalize_workspace_key
    cid = payload.get("conversationId") or ""
    if not cid:
        return {}

    ws_paths = payload.get("workspacePaths") or []
    cwd = payload.get("cwd")
    store.register_session(
        conversation_id=cid,
        transcript_path=payload.get("transcriptPath"),
        artifact_dir=payload.get("artifactDirectoryPath"),
        workspace_paths=ws_paths,
        cwd=cwd,
        model_name=payload.get("modelName"),
    )
    guard = store.get_guard()
    settings = guard.get_settings()
    raw_user_in = str(payload.get("lastUserInput") or "").strip()
    inv_num = int(payload["invocationNum"]) if payload.get("invocationNum") is not None else 0
    tx_path = payload.get("transcriptPath")
    stats = store.parse_transcript_stats(tx_path) if tx_path else None

    # Distinguish a genuinely NEW user message from stale `payload.lastUserInput`
    # carried over by Antigravity on system/keepalive wakeups (`Reply with OK only.`).
    now_wall = time.time()
    last_ka_ts = 0.0
    prev_user_step: int | None = None
    prev_user_text: str | None = None
    ut_key = f"_last_user_turn_{cid}"
    try:
        with store._connect() as conn:
            krow = conn.execute(
                "SELECT last_keepalive_ts FROM watchdog_leases WHERE conversation_id = ?",
                (cid,),
            ).fetchone()
            if krow and krow["last_keepalive_ts"]:
                last_ka_ts = float(krow["last_keepalive_ts"])
            urow = conn.execute(
                "SELECT value_json FROM plugin_settings WHERE key = ?",
                (ut_key,),
            ).fetchone()
            if urow and urow["value_json"]:
                uobj = json.loads(urow["value_json"])
                if isinstance(uobj, dict):
                    if uobj.get("step") is not None:
                        prev_user_step = int(uobj["step"])
                    if isinstance(uobj.get("text"), str):
                        prev_user_text = uobj["text"]
    except Exception:
        pass

    is_recent_keepalive = bool(last_ka_ts > 0.0 and 0.0 <= (now_wall - last_ka_ts) <= 90.0)
    last_user_step_idx = stats.user_turn_steps[-1] if (stats and stats.user_turn_steps) else None
    is_keepalive_step_in_tx = False
    if tx_path and Path(tx_path).is_file():
        try:
            tx_file_obj = Path(tx_path)
            fsize = tx_file_obj.stat().st_size
            with tx_file_obj.open("rb") as fh:
                if fsize > 16384:
                    fh.seek(fsize - 16384)
                tail_bytes = fh.read()
            tail_lines = tail_bytes.decode("utf-8", errors="replace").splitlines()
            for tln in reversed(tail_lines[-8:]):
                if not tln.strip().startswith("{"):
                    continue
                tobj = json.loads(tln)
                ttype = str(tobj.get("type") or "").upper()
                if ttype == "USER_INPUT":
                    break
                if ttype == "SYSTEM_MESSAGE" and "Reply with OK only." in str(tobj.get("content") or ""):
                    is_keepalive_step_in_tx = True
                    break
        except Exception:
            pass

    if is_keepalive_step_in_tx or (
        is_recent_keepalive
        and (
            last_user_step_idx is None
            or prev_user_step is None
            or last_user_step_idx <= prev_user_step
        )
    ):
        has_new_user_input = False
        is_keepalive_wakeup = True
    elif last_user_step_idx is not None:
        is_keepalive_wakeup = False
        if prev_user_step is None:
            has_new_user_input = bool(raw_user_in)
        elif last_user_step_idx > prev_user_step:
            has_new_user_input = True
        else:
            # Same USER_INPUT step: only treat as new if user text genuinely changed (10ms flush lag guard)
            has_new_user_input = bool(raw_user_in) and prev_user_text is not None and raw_user_in[:120] != prev_user_text
        if has_new_user_input and inv_num == 0:
            try:
                with store._connect() as conn:
                    conn.execute(
                        "INSERT INTO plugin_settings (key, value_json, updated_at) VALUES (?, ?, ?) "
                        "ON CONFLICT(key) DO UPDATE SET value_json = excluded.value_json, updated_at = excluded.updated_at",
                        (
                            ut_key,
                            json.dumps({"step": last_user_step_idx, "text": raw_user_in[:120]}, ensure_ascii=False),
                            str(now_wall),
                        ),
                    )
            except Exception:
                pass
    else:
        is_keepalive_wakeup = False
        has_new_user_input = bool(raw_user_in) and not (prev_user_text is not None and raw_user_in[:120] == prev_user_text and inv_num > 0)

    guard.update_lease(
        cid,
        phase="LLM_INFLIGHT",
        detail="keepalive_ping" if is_keepalive_wakeup else "thinking",
        workspace_key=normalize_workspace_key(ws_paths, cwd),
        reset_keepalive_count=has_new_user_input,
    )

    if is_keepalive_wakeup:
        # Never rehydrate, purge, auto-fold, or reset keepalive_count during an `OK` keepalive ping!
        return {}

    is_manual_compact = bool(
        inv_num == 0
        and has_new_user_input
        and (raw_user_in == "/compact" or raw_user_in.startswith("/compact "))
    )
    if is_manual_compact:
        guard.ctx_purge(scope="transient", conversation_id=cid)
    status = store.get_status(conversation_id=cid, detail="compact")
    tel = status.get("telemetry", {})
    lsm = status.get("lsm_memory", {})
    level = tel.get("pressure_level", "OK")
    unfolded_tokens = int(lsm.get("unfolded_compressible_tokens") or 0)
    phys_tokens = int(tel.get("physical_prompt_tokens") or 0)
    phys_win = max(1, int(tel.get("physical_window_tokens") or 512_000))
    cfg_budget = int(settings.get("target_context_budget") or 0)
    active_cap = min(phys_win, cfg_budget) if cfg_budget >= 32000 else phys_win
    occ_pct = (phys_tokens / max(1, active_cap)) * 100.0
    thresh_pct = max(55, min(95, int(settings.get("auto_compact_threshold_pct") or 82)))
    phys_compact = bool(tel.get("physical_compact_needed", False) or (phys_tokens >= 16000 and occ_pct >= float(thresh_pct)))

    injected: list[dict[str, Any]] = []

    try:
        from core.continuity import hints
        request = raw_user_in if has_new_user_input else ""
        if inv_num == 0 and not raw_user_in and tx_path and prev_user_step is None:
            # Some host builds expose the initial API prompt only in the transcript.
            for step in store.read_transcript_steps(tx_path, prefer_full=False)[:8]:
                content = str(step.get("content") or "").strip()
                if step.get("type") in ("USER_INPUT", "SYSTEM_MESSAGE") and content.startswith("BC-RESUME-"):
                    request = content
                    break
        tips = hints(store, cid, normalize_workspace_key(ws_paths, cwd), request)
        if request.startswith("BC-RESUME-"):
            return {"injectSteps": [_make_system_step(tips[0])]}
        if tips:
            injected.append(_make_system_step("\n".join(tips)))
    except Exception as exc:
        from core.error_journal import record_silent_error
        record_silent_error("continuity.hints", exc, data_dir=store.data_dir)

    # Bulletproof Post-Compaction Lossless LSM Memory & Pins Rehydration:
    # Triggers on `/compact`, ANY uncommitted `CHECKPOINT` in transcript.jsonl (survives API EOF retries
    # and works at <60K in 100K small-window mode!), or >=35% physical drop.
    rehydration_xml = store.check_and_record_compaction_rehydration(
        cid,
        phys_tokens,
        force_compact=is_manual_compact,
        stats=stats,
    )
    if rehydration_xml:
        guard.ctx_purge(scope="transient", conversation_id=cid)
        injected.append(_make_system_step(rehydration_xml))
        if inv_num == 0 and settings.get("zero_prefix_alerts", True):
            st_after = store.get_status(conversation_id=cid, detail="compact")
            lsm_after = st_after.get("lsm_memory", {})
            cmp_n = int(st_after.get("telemetry", {}).get("compaction_count") or 1)
            cov_tok = int(lsm_after.get("raw_tokens_folded") or 0)
            injected.append(
                _make_ui_only_step(
                    f"> ♻️ **Billion-Context 无损记忆已自动回注**（第 {cmp_n} 次压缩）：已恢复 "
                    f"**{lsm_after.get('pins_count', 0)} 条工作区 Pins**、**{lsm_after.get('active_blocks', 0)} 块 LSM 分层记忆**"
                    + (f"（覆盖约 `{cov_tok:,}` 历史 Token）" if cov_tok > 0 else "")
                    + "与修改账本；模型现可随时通过 `decompress` / `search_context` 精确还原压缩前原文。"
                )
            )

    # Automatic zero-LLM 3-tier LSM folding (runs proactively when unfolded >= 8K on turn start, or on pressure!)
    if (
        settings.get("auto_compress", True)
        and not is_manual_compact
        and (
            (inv_num == 0 and unfolded_tokens >= 8000)
            or (unfolded_tokens >= 6000 and (level in ("SOFT", "RECOMMEND", "URGENT") or phys_compact))
        )
    ):
        try:
            sw = store.auto_compress_sweep(
                cid,
                max_folds=4,
                create_checkpoint=phys_compact,
                include_prior_epochs=True,
                reason="auto_pre_invocation",
            )
            if sw.get("status") == "COMPRESSED":
                status = store.get_status(conversation_id=cid, detail="compact")
                tel = status.get("telemetry", {})
                lsm = status.get("lsm_memory", {})
                level = tel.get("pressure_level", "OK")
                unfolded_tokens = int(lsm.get("unfolded_compressible_tokens") or 0)
                parts = []
                if sw["folded_t1_count"]:
                    parts.append(f"折叠 {sw['folded_t1_count']} 块 T1")
                if sw["distilled_t2_count"]:
                    parts.append(f"蒸馏 {sw['distilled_t2_count']} 块 T2")
                if sw["condensed_t3_count"]:
                    parts.append(f"浓缩 {sw['condensed_t3_count']} 块 T3")
                folded_tok_cnt = int(sw.get("total_raw_tokens_folded") or 0)
                tok_note = f"（归档 `{folded_tok_cnt:,}` Token，0 消耗）" if folded_tok_cnt > 0 else "（0 Token 消耗）"
                if parts:
                    injected.append(
                        _make_ui_only_step(
                            f"> ⚡ **Billion-Context 自动压缩**：已零耗完成 {' · '.join(parts)}{tok_note}，随时可用 `decompress` 无损还原。"
                        )
                    )
        except Exception:
            pass

    # Threshold Pre-Compact Auto-Seal notice (zero-prefix-pollution UI card when crossing 75%/82%/88% of target budget)
    if (
        inv_num == 0
        and not is_manual_compact
        and settings.get("auto_compact", True)
        and settings.get("zero_prefix_alerts", True)
        and phys_tokens >= 16000
        and occ_pct >= float(thresh_pct)
    ):
        try:
            now_wall = time.time()
            with store._connect() as conn:
                lrow = conn.execute(
                    "SELECT last_auto_compact_ts FROM watchdog_leases WHERE conversation_id = ?",
                    (cid,),
                ).fetchone()
            last_seal_ts = float(lrow["last_auto_compact_ts"] or 0.0) if lrow else 0.0
            if (now_wall - last_seal_ts) >= 600.0:
                store.auto_compress_sweep(
                    cid,
                    max_folds=6,
                    create_checkpoint=True,
                    include_prior_epochs=True,
                    reason="auto_threshold_pre_seal",
                )
                with store._connect() as conn:
                    conn.execute(
                        "UPDATE watchdog_leases SET last_auto_compact_ts = ?, auto_compact_count = auto_compact_count + 1 WHERE conversation_id = ?",
                        (now_wall, cid),
                    )
                cap_lbl = f"{int(round(active_cap / 1000))}K"
                gs = guard.get_savings_summary(cid).get("session_guard_saved_tokens", 0)
                cfg_idle = max(8, min(120, int(settings.get("auto_compact_idle_sec") or 10)))
                eff_idle = min(cfg_idle, 8) if occ_pct >= 88.0 else cfg_idle
                auto_dispatch_note = (
                    f"。已开启空闲自动压缩（UIA 直聚输入框，不发 Ctrl+L）：对话空闲 {eff_idle} 秒且面板展开时将自动触发 `/compact` 并无损回注。"
                    if settings.get("auto_compact_dispatch", True)
                    else "。发送 `/compact` 即可立刻释放物理窗口并自动无损回注。"
                )
                injected.append(
                    _make_ui_only_step(
                        f"> 🗜️ **Billion-Context 阈值封存就绪（`{occ_pct:.1f}%` / `{cap_lbl}`）**：已自动零耗归档全部 LSM 记忆块并更新 `acp_handoff.md`"
                        + (f"（本会话源头护栏已实省 `{gs:,}` Token）" if gs > 0 else "")
                        + auto_dispatch_note
                    )
                )
        except Exception:
            pass

    # Check pending high-water (>150k) image read warning (UI-only, zero prefix pollution)
    if settings.get("image_highwater_warn", True) and cid:
        try:
            w_key = f"_img_warn_{cid}"
            with store._connect() as conn:
                w_row = conn.execute("SELECT value_json FROM plugin_settings WHERE key = ?", (w_key,)).fetchone()
                if w_row:
                    conn.execute("DELETE FROM plugin_settings WHERE key = ?", (w_key,))
                    w_obj = json.loads(w_row["value_json"])
                    if isinstance(w_obj, dict) and w_obj.get("msg") and (time.time() - float(w_obj.get("ts") or 0)) <= 600:
                        injected.append(_make_ui_only_step(f"> 🖼️ {w_obj['msg']}（仅用户可见，零上下文污染）"))
        except Exception:
            pass

    # Check Loop Watch & Mid-Turn KV-Cache Collapse / Error-Retry Storm via UI-only zero-prefix-pollution alert
    # Strictly on turn start `inv_num == 0` so we never mutate prompt mid-turn!
    cw: dict[str, Any] = {}
    if settings.get("zero_prefix_alerts", True) and inv_num == 0:
        raw_steps = store.read_transcript_steps(tx_path, prefer_full=False)
        kv = guard.analyze_session_kv_cache(raw_steps, payload.get("modelName"))
        lw = kv.get("loop_watch", {})
        cw = kv.get("collapse_watch", {}) or {}
        if lw.get("oscillation_detected"):
            files_list = [Path(str(f).strip().strip('"')).name for f in lw.get("repeated_edit_files", []) if str(f).strip()]
            files_str = ", ".join(dict.fromkeys(files_list))
            if files_str:
                alert_sig = f"{int(lw.get('recent_command_failures') or 0)}:{files_str}"
                alert_key = f"last_loop_alert:{cid}"
                now_wall = time.time()
                should_emit_loop = True
                try:
                    with store._connect() as conn:
                        arow = conn.execute("SELECT value_json FROM plugin_settings WHERE key = ?", (alert_key,)).fetchone()
                        if arow:
                            prev_alert = json.loads(arow["value_json"])
                            if prev_alert.get("sig") == alert_sig and (now_wall - float(prev_alert.get("ts") or 0)) < 600.0:
                                should_emit_loop = False
                        if should_emit_loop:
                            conn.execute(
                                "INSERT INTO plugin_settings (key, value_json, updated_at) VALUES (?, ?, ?) "
                                "ON CONFLICT(key) DO UPDATE SET value_json = excluded.value_json, updated_at = excluded.updated_at",
                                (alert_key, json.dumps({"sig": alert_sig, "ts": now_wall}), str(now_wall)),
                            )
                except Exception:
                    pass
                if should_emit_loop:
                    injected.append(
                        _make_ui_only_step(
                            f"> ⚠️ **Billion-Context 振荡检测**：检测到连续命令失败并反复修改 `{files_str}`（此提示仅用户可见，零上下文污染）。"
                        )
                    )

        if not is_manual_compact and cw.get("collapse_detected") and phys_tokens >= 16000:
            col_cnt = int(cw.get("epoch_collapse_count", cw.get("mid_turn_collapse_count")) or 0)
            err_cnt = int(cw.get("epoch_error_events_total", cw.get("error_events_total")) or 0)
            wasted_tok = int(cw.get("epoch_wasted_uncached_tokens", cw.get("wasted_uncached_tokens")) or 0)
            is_severe = bool(cw.get("severe_collapse_mode"))
            recent_collapses = cw.get("recent_collapses") or []
            last_col_step = recent_collapses[-1].get("step_index") if recent_collapses else -1
            ep_cp_count = sum(1 for s in raw_steps if str(s.get("type") or "").upper() == "CHECKPOINT")
            recent_turns = kv.get("recent_15_turns") or []
            latest_hit = float(recent_turns[-1].get("hit_ratio") or 0.0) if recent_turns else 0.0
            is_recovered_single = (not is_severe) and col_cnt == 1 and err_cnt < 3 and latest_hit >= 0.70
            host_ver = cw.get("host_ls_version") or ""
            col_sig = f"ep={ep_cp_count}:c={col_cnt}:e={err_cnt // 3}:last={last_col_step}"
            col_key = f"last_collapse_alert:{cid}"
            now_wall = time.time()
            should_emit_col = True
            try:
                with store._connect() as conn:
                    crow = conn.execute("SELECT value_json FROM plugin_settings WHERE key = ?", (col_key,)).fetchone()
                    if crow:
                        prev_c = json.loads(crow["value_json"])
                        # Alert ONCE per unique collapse/retry signature within an epoch (never nag every 10m!)
                        if prev_c.get("sig") == col_sig:
                            should_emit_col = False
                        # Legacy signature compatibility (`c=1:e=0` emitted before ep=/last= was added)
                        elif prev_c.get("sig") == f"c={col_cnt}:e={err_cnt // 3}" and ep_cp_count == 0:
                            should_emit_col = False
                    if should_emit_col:
                        conn.execute(
                            "INSERT INTO plugin_settings (key, value_json, updated_at) VALUES (?, ?, ?) "
                            "ON CONFLICT(key) DO UPDATE SET value_json = excluded.value_json, updated_at = excluded.updated_at",
                            (col_key, json.dumps({"sig": col_sig, "ts": now_wall}), str(now_wall)),
                        )
            except Exception:
                pass
            if should_emit_col:
                ver_tag = f"（客户端 `{host_ver}`）" if host_ver else ""
                parts_c: list[str] = []
                if col_cnt > 0:
                    parts_c.append(f"本轮周期同模型中途 KV 缓存掉零 **{col_cnt} 次**（多计费约 `{wasted_tok:,}` uncached tokens）")
                if err_cnt >= 3:
                    parts_c.append(f"`ERROR_MESSAGE` 重试 **{err_cnt} 次**")
                if is_recovered_single:
                    injected.append(
                        _make_ui_only_step(
                            f"> ℹ️ **Billion-Context 缓存波动提示**{ver_tag}：{' · '.join(parts_c)}，"
                            f"后续已恢复至 `{latest_hit * 100:.1f}%` 命中（当前窗口 `{occ_pct:.1f}%`，无需 `/compact`；此事件仅提示一次，零上下文污染）。"
                        )
                    )
                else:
                    compact_advise_pct = 55.0 if is_severe else max(65.0, float(thresh_pct) - 10.0)
                    advice_c = (
                        "建议执行 `/compact` 或切换 `100K` 小窗模式以降低每次掉缓存时的全量重计费损失；"
                        if (phys_tokens >= 32000 and occ_pct >= compact_advise_pct)
                        else f"当前窗口仅 `{occ_pct:.1f}%`，暂无需执行 `/compact`；"
                    )
                    injected.append(
                        _make_ui_only_step(
                            f"> 🚨 **Billion-Context 异常额度消耗告警**{ver_tag}：检测到{' · '.join(parts_c)}。"
                            f"{advice_c}运行 `python bili.py kv-audit` 可导出排查报告（零上下文污染）。"
                        )
                    )

    should_nudge, urgent_count = store.check_and_update_nudge(
        cid,
        level,
        unfolded_tokens=unfolded_tokens,
        physical_compact_needed=phys_compact,
    )
    if not should_nudge:
        return {"injectSteps": injected} if injected else {}

    unfolded = status.get("unfolded_compressible_ranges", [])
    range_hint = ""
    if unfolded:
        r0 = unfolded[0]
        preview = f" — \"{r0['episode_preview'][:55]}\"" if r0.get("episode_preview") else ""
        range_hint = (
            f" Next episode candidate: `{r0['range_ref']}` "
            f"(steps {r0['start_step']}..{r0['end_step']}, ~{r0['estimated_tokens']} tokens{preview})."
        )
    tier_hints = [h for h in (status.get("hints") or []) if h.startswith(("[distill -> T2]", "[condense -> T3]"))]
    tier_note = (" " + " ".join(tier_hints)) if tier_hints else ""

    auto_dispatch_on = bool(settings.get("auto_compact_dispatch", True))
    auto_seal_only = bool(settings.get("auto_compact", True) and settings.get("extreme_auto_compress", False))
    hard_ceiling_pct = max(92.0, float(thresh_pct) + 10.0)
    need_manual_advise = (not auto_dispatch_on and not auto_seal_only) or (occ_pct >= hard_ceiling_pct)

    phys_note = ""
    if phys_compact and need_manual_advise:
        phys_note = (
            f" Physical trajectory window is at {tel.get('physical_pressure_percent')} "
            f"({tel.get('physical_prompt_tokens')}/{tel.get('physical_window_tokens')}); "
            "prepare `handoff_checkpoint(action='create')` and advise `/compact` or session rotation."
        )

    # For SOFT tier when zero_prefix_alerts is enabled, show a silent UI badge without mutating LLM prompt!
    if level == "SOFT" and settings.get("zero_prefix_alerts", True) and not (phys_compact and need_manual_advise):
        win_lbl = tel.get("window_label", "512K")
        injected.append(
            _make_ui_only_step(
                f"> 💡 **Billion-Context 窗口提示**：当前上下文 `{tel.get('pressure_percent')}`（`{tel.get('logical_working_tokens'):,}` / `{win_lbl}`），可在下个自然边界折叠历史步骤（此提示零前缀消耗）。"
            )
        )
        return {"injectSteps": injected}

    if not settings.get("model_compress_nudge", True):
        return {"injectSteps": injected} if injected else {}

    # Protect active KV-cache prefix: never inject dynamic SYSTEM_MESSAGE nudges mid-turn (`inv_num > 0`) when zero_prefix_alerts is active!
    if inv_num > 0 and settings.get("zero_prefix_alerts", True):
        return {"injectSteps": injected} if injected else {}

    if level == "SOFT":
        msg = (
            f"[ACP Telemetry SOFT | Logical {tel.get('pressure_percent')} of {tel.get('effective_budget_tokens')} budget "
            f"({tel.get('logical_working_tokens')} active tokens)]{range_hint}{phys_note} "
            "At the next natural task boundary, fold completed episodes with `compress(operation='capture', ...)` "
            "and pin key invariants with `pin_context`."
        )
    elif level == "RECOMMEND":
        msg = (
            f"[ACP Pressure RECOMMEND | Logical {tel.get('pressure_percent')} ({tel.get('logical_working_tokens')} tokens)]{range_hint}{tier_note}{phys_note} "
            "Please fold completed episode ranges via `compress` and pin critical invariants via `pin_context`."
        )
    elif level == "URGENT" and unfolded_tokens > 0:
        msg = (
            f"[ACP Pressure URGENT #{urgent_count} | Logical {tel.get('pressure_percent')} ({tel.get('logical_working_tokens')} tokens)]{range_hint}{tier_note}{phys_note} "
            "Unfolded working context exceeds budget. Call `compress` on completed episodes now"
            + (" (and `handoff_checkpoint(action='create')` before `/compact` if reclaiming physical window)." if need_manual_advise else ".")
        )
    elif phys_note:
        msg = f"[ACP Physical Window Notice]{phys_note}"
    else:
        return {"injectSteps": injected} if injected else {}

    injected.append(_make_system_step(msg.strip()))
    return {"injectSteps": injected}


def handle_stop(store: ACPStore, payload: dict[str, Any]) -> dict[str, Any]:
    cid = payload.get("conversationId") or ""
    if not cid:
        return {"decision": "allow"}
    store.register_session(
        conversation_id=cid,
        transcript_path=payload.get("transcriptPath"),
        artifact_dir=payload.get("artifactDirectoryPath"),
        workspace_paths=payload.get("workspacePaths") or [],
        cwd=payload.get("cwd"),
        model_name=payload.get("modelName"),
    )
    guard = store.get_guard()
    term_reason = str(payload.get("terminationReason") or "NO_TOOL_CALL")
    if payload.get("continuationActive"):
        guard.update_lease(cid, phase="TOOL_RUNNING", detail=f"continuation_active:{term_reason}")
    else:
        guard.update_lease(cid, phase="IDLE", detail=f"stopped:{term_reason}",
                           workspace_key=(store.resolve_session(cid) or {}).get("workspace_key", ""))

    status = store.get_status(conversation_id=cid, detail="compact")
    tel = status.get("telemetry", {})
    lsm = status.get("lsm_memory", {})
    level = tel.get("pressure_level", "OK")
    phys_compact = bool(tel.get("physical_compact_needed", False))
    settings = guard.get_settings()

    if not payload.get("continuationActive"):
        severe_collapse = False
        if settings.get("collapse_auto_shrink", True):
            try:
                raw_steps = store.read_transcript_steps(payload.get("transcriptPath"), prefer_full=False)
                kv_stop = guard.analyze_session_kv_cache(raw_steps, payload.get("modelName"))
                severe_collapse = bool((kv_stop.get("collapse_watch") or {}).get("severe_collapse_mode"))
            except Exception:
                severe_collapse = False

        unfolded_tok_stop = int(lsm.get("unfolded_compressible_tokens") or 0)
        fold_min_tok = 2000 if severe_collapse else 4000
        need_ckpt_stop = bool(level in ("RECOMMEND", "URGENT") or phys_compact or severe_collapse)

        # Automatic zero-LLM T1->T2->T3 LSM sweep on idle turn completion (0 Token, <20ms)
        if settings.get("auto_compress", True) and unfolded_tok_stop >= fold_min_tok:
            try:
                store.auto_compress_sweep(
                    conversation_id=cid,
                    max_folds=4,
                    create_checkpoint=need_ckpt_stop,
                    include_prior_epochs=True,
                    reason=f"auto_stop_{'collapse' if severe_collapse else level.lower()}",
                )
            except Exception as exc:
                from core.error_journal import record_silent_error
                record_silent_error("hook_runner.stop_auto_sweep", exc, data_dir=store.data_dir, context={"cid": str(cid)})
        elif need_ckpt_stop:
            try:
                store.create_checkpoint(
                    conversation_id=cid,
                    reason=f"auto_stop_{'collapse' if severe_collapse else level.lower()}",
                    write_artifact=True,
                )
            except Exception as exc:
                from core.error_journal import record_silent_error
                record_silent_error("hook_runner.stop_checkpoint", exc, data_dir=store.data_dir, context={"cid": str(cid)})
        if settings.get("auto_handoff", True) and term_reason == "NO_TOOL_CALL":
            try:
                from core.continuity import auto_handoff
                auto_handoff(store, cid, tel, settings)
            except Exception as exc:
                from core.error_journal import record_silent_error
                record_silent_error("continuity.auto_handoff", exc, data_dir=store.data_dir)
    return {"decision": "allow"}


_POST_TOOL_ALLOWLIST = frozenset({
    "read_file",
    "view_file",
    "edit_file",
    "write_file",
    "replace_file_content",
    "write_to_file",
    "multi_replace_file_content",
    "run_command",
    "batch_search",
    "apply_edits",
    "run_checks",
    "quick_outline",
    "read_slices",
    "compress",
    "decompress",
    "ctx_index",
    "ctx_execute",
    "ctx_rescue",
})


def _extract_tool_name(payload: dict[str, Any]) -> str:
    tc = payload.get("toolCall")
    if isinstance(tc, dict) and tc.get("name"):
        return str(tc.get("name"))
    return str(payload.get("toolName") or payload.get("tool_name") or "")


def _is_fast_skip_post_tool(payload: dict[str, Any]) -> bool:
    if payload.get("hookEventName") != "PostToolUse" and payload.get("hook_event_name") != "PostToolUse":
        return False
    tn = _extract_tool_name(payload)
    # Strip MCP server prefix if present (e.g. `billion-context_acp_batch_search` -> `batch_search`)
    if not tn:
        return True
    if tn in _POST_TOOL_ALLOWLIST:
        return False
    short = tn.rsplit("_", 1)[-1] if tn.startswith("mcp_") else tn
    if short in _POST_TOOL_ALLOWLIST:
        return False
    return not any(tn.endswith(f"_{k}") for k in _POST_TOOL_ALLOWLIST)


def process_hook(payload: dict[str, Any], data_dir: str | Path | None = None) -> dict[str, Any]:
    if _is_fast_skip_post_tool(payload):
        return {}
    from core.acp_store import ACPStore  # noqa: E402

    store = ACPStore(data_dir=data_dir)
    event = payload.get("hookEventName", "")
    if event == "SessionStart":
        return handle_session_start(store, payload)
    if event == "PreToolUse":
        return handle_pre_tool_use(store, payload)
    if event == "PostToolUse":
        return handle_post_tool_use(store, payload)
    if event == "PreInvocation":
        return handle_pre_invocation(store, payload)
    if event == "Stop":
        return handle_stop(store, payload)
    return {}


def main() -> None:
    raw = sys.stdin.buffer.read().decode("utf-8", errors="replace").strip()
    if not raw:
        sys.stdout.write("{}")
        return
    try:
        payload = json.loads(raw)
        if _is_fast_skip_post_tool(payload):
            sys.stdout.buffer.write(b"{}\n")
            sys.stdout.buffer.flush()
            return
        out = process_hook(payload)
    except Exception as exc:
        try:
            from core.error_journal import record_silent_error
            from core.acp_store import default_data_dir
            record_silent_error("hook.main", type(exc).__name__, data_dir=default_data_dir())
        except Exception:
            pass
        # Strict 0-byte stderr & Fail-Open invariant
        event = ""
        try:
            event = json.loads(raw).get("hookEventName", "")
        except Exception:
            pass
        out = {"decision": "allow"} if event in ("PreToolUse", "Stop") else {}
    sys.stdout.buffer.write((json.dumps(out, ensure_ascii=False) + "\n").encode("utf-8"))
    sys.stdout.buffer.flush()


if __name__ == "__main__":
    main()

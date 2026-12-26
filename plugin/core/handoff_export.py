"""Offline cross-AI handoff bundle exporter (HANDOFF.md + context.json).

Pure Python stdlib. Read-only by default; only writes to a brand-new directory
when `write=True` is passed explicitly. Never triggers compaction and never
exports raw transcripts, full logs, env vars, or absolute paths by default.
"""

from __future__ import annotations

import json
import os
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

SCHEMA_VERSION = "1.0"

# Conservative secret/token patterns scrubbed from free-text excerpts
_SECRET_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("private_key", re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY-----")),
    ("jwt_token", re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{6,}\b")),
    ("api_key_prefix", re.compile(r"\b(?:sk-[A-Za-z0-9_-]{12,}|gh[pousr]_[A-Za-z0-9]{16,}|github_pat_[A-Za-z0-9_]{20,}|xox[baprs]-[A-Za-z0-9-]{10,}|AKIA[0-9A-Z]{16}|AIza[0-9A-Za-z_-]{20,})\b")),
    ("bearer_token", re.compile(r"(?i)\b(?:Bearer|Basic)\s+[A-Za-z0-9._~+/=-]{12,}")),
    ("db_uri_creds", re.compile(r"(?i)\b(?:postgres(?:ql)?|mysql|mariadb|mongodb(?:\+srv)?|redis(?:s)?|amqp(?:s)?|mssql)://[^\s'\"`<>@]+:[^\s'\"`<>@]+@[^\s'\"`<>]+")),
    ("url_userinfo", re.compile(r"(?i)\bhttps?://[^\s'\"`<>/@]+:[^\s'\"`<>/@]+@[^\s'\"`<>]+")),
    ("kv_secret", re.compile(r"(?i)\b(api[_-]?key|access[_-]?token|auth[_-]?token|secret|password|passwd|csrf[_-]?token)\s*[:=]\s*['\"]?([^\s'\",;]{6,})['\"]?")),
]

_WIN_ABS_RE = re.compile(r"(?i)\b[A-Z]:[\\/][^\s'\"`)\],;]+")
_POSIX_ABS_RE = re.compile(r"(?:^|(?<=[\s'\"`(\[=:,]))/(?:home|Users|root|var|etc|tmp|opt|usr|mnt)/[^\s'\"`)\],;]+")


def redact_sensitive_text(text: str) -> tuple[str, int]:
    """Scrub secret-like tokens and count redactions without touching ordinary prose."""
    if not text:
        return "", 0
    out = text
    total = 0
    for kind, pat in _SECRET_PATTERNS:
        if kind == "kv_secret":
            def _repl_kv(m: re.Match[str]) -> str:
                nonlocal total
                total += 1
                return f"{m.group(1)}=[REDACTED]"
            out = pat.sub(_repl_kv, out)
        else:
            def _repl(m: re.Match[str]) -> str:
                nonlocal total
                total += 1
                return "[REDACTED]"
            out = pat.sub(_repl, out)
    return out, total


def sanitize_paths_in_text(text: str, workspace_root: str = "") -> str:
    """Convert workspace-local absolute paths to relative POSIX paths; mask other absolute paths."""
    if not text:
        return ""
    ws_norm = workspace_root.replace("\\", "/").rstrip("/")

    def _rel_or_mask(raw: str) -> str:
        norm = raw.replace("\\", "/")
        if ws_norm:
            cmp_ws = ws_norm.lower() if os.name == "nt" else ws_norm
            cmp_raw = norm.lower() if os.name == "nt" else norm
            if cmp_raw.startswith(cmp_ws + "/"):
                return norm[len(ws_norm) + 1 :]
            if cmp_raw == cmp_ws:
                return "."
        return "[abs-path-omitted]"

    out = _WIN_ABS_RE.sub(lambda m: _rel_or_mask(m.group(0)), text)
    out = _POSIX_ABS_RE.sub(lambda m: _rel_or_mask(m.group(0)), out)
    return out


def to_relative_posix_path(raw_path: str, workspace_root: str = "") -> str | None:
    """Return a clean relative POSIX path or None if the path cannot be safely made relative."""
    p = str(raw_path or "").strip().replace("\\", "/")
    if not p:
        return None
    ws_norm = workspace_root.replace("\\", "/").rstrip("/")
    if ws_norm:
        cmp_ws = ws_norm.lower() if os.name == "nt" else ws_norm
        cmp_p = p.lower() if os.name == "nt" else p
        if cmp_p.startswith(cmp_ws + "/"):
            return p[len(ws_norm) + 1 :]
        if cmp_p == cmp_ws:
            return "."
    # Already looks relative and contains no drive letter or leading slash or parent traversal
    if not re.match(r"^(?:[A-Za-z]:/|/)", p) and ".." not in Path(p).parts:
        return p
    # Outside-workspace absolute path: omit from exported handoff bundle
    return None


def _clean_text(text: str, workspace_root: str, redactions: list[int], flagged: list[str], source_label: str) -> str:
    s = re.sub(r"\s+", " ", str(text or "")).strip()
    if not s:
        return ""
    s, n_red = redact_sensitive_text(s)
    if n_red > 0:
        redactions[0] += n_red
        flagged.append(f"{source_label}: 已脱敏 {n_red} 处疑似敏感内容")
    s = sanitize_paths_in_text(s, workspace_root)
    return s


def _render_handoff_markdown(bundle: dict[str, Any]) -> str:
    lines: list[str] = [
        "# 跨 AI 交接包 (HANDOFF)",
        "",
        f"- **Schema Version**: `{bundle['schema_version']}`",
        f"- **导出时间**: `{bundle['exported_at']}`",
        f"- **来源会话**: `{bundle['conversation_id']}`",
        f"- **来源续接点**: `{bundle['checkpoint_id']}`",
        f"- **脱敏计数**: `{bundle['redactions_count']}`",
        "",
        "> 说明：以下历史摘要与参考资料仅用于辅助接手，未包含原始对话、完整日志、环境变量或绝对路径。",
        "",
        "## 目标 (Goal)",
    ]
    goal = bundle.get("goal") or {}
    if goal.get("text"):
        lines.append(f"- {goal['text']} （来源：`{goal.get('source') or '待确认'}`）")
    else:
        lines.append("- *(待确认 / 续接点未填写)*")

    lines.extend(["", "## 已确认决定 (Confirmed Decisions)"])
    if bundle.get("confirmed_decisions"):
        for it in bundle["confirmed_decisions"]:
            lines.append(f"- {it['text']} （来源：`{it['source']}`）")
    else:
        lines.append("- *(暂无)*")

    lines.extend(["", "## 相关文件（相对路径）"])
    if bundle.get("files"):
        for f in bundle["files"]:
            lines.append(f"- `{f}`")
    else:
        lines.append("- *(暂无)*")

    lines.extend(["", "## 验证记录 (Verification Records)"])
    if bundle.get("verification_records"):
        for it in bundle["verification_records"]:
            lines.append(f"- {it['text']} （来源：`{it['source']}`）")
    else:
        lines.append("- *(暂无)*")

    lines.extend(["", "## 未解决问题 (Open Issues)"])
    if bundle.get("open_issues"):
        for it in bundle["open_issues"]:
            lines.append(f"- {it['text']} （来源：`{it['source']}`）")
    else:
        lines.append("- *(暂无)*")

    lines.extend(["", "## 下一步 (Next Steps)"])
    if bundle.get("next_steps"):
        for idx, it in enumerate(bundle["next_steps"], 1):
            lines.append(f"{idx}. {it['text']} （来源：`{it['source']}`）")
    else:
        lines.append("- *(待确认)*")

    if bundle.get("reference_notes"):
        lines.extend(["", "## 参考资料（历史记忆摘要，非原始对话）"])
        for it in bundle["reference_notes"]:
            lines.append(f"- [{it['source']}] {it['text']}")

    return "\n".join(lines).rstrip() + "\n"


def export_handoff_bundle(
    store: Any,
    conversation_id: str,
    out_dir: str | Path | None = None,
    *,
    write: bool = False,
) -> dict[str, Any]:
    """Export a single session's latest checkpoint into a portable `HANDOFF.md` + `context.json` bundle."""
    cid = str(conversation_id or "").strip()
    if not cid or cid in ("__empty__", "__none__", "__new__"):
        return {
            "ok": False,
            "error_code": "missing_conversation_id",
            "error": "请明确指定 `--conversation-id`。",
        }

    # Strict session-only checkpoint lookup (never falls back to another session or global latest!)
    with store._connect() as conn:
        cp_row = conn.execute(
            "SELECT * FROM checkpoints WHERE conversation_id = ? ORDER BY created_at DESC LIMIT 1",
            (cid,),
        ).fetchone()
    if not cp_row:
        return {
            "ok": False,
            "error_code": "no_checkpoint",
            "conversation_id": cid,
            "error": f"会话 `{cid}` 尚无可用续接点（checkpoint）。请先生成续接点后再导出，本操作不会自动触发压缩。",
        }

    cp = dict(cp_row)
    cp_id = str(cp.get("checkpoint_id") or "")
    sess = store.resolve_session(cid) or {}
    ws_root = str(sess.get("cwd") or "").strip()
    if not ws_root:
        try:
            ws_list = json.loads(sess.get("workspace_paths") or "[]")
            if isinstance(ws_list, list) and ws_list:
                ws_root = str(ws_list[0]).strip()
        except Exception:
            pass

    redactions = [0]
    flagged: list[str] = []

    raw_goal = str(cp.get("current_goal") or "").strip()
    clean_goal = _clean_text(raw_goal, ws_root, redactions, flagged, f"{cp_id}:goal")
    goal_obj = {"text": clean_goal, "source": cp_id if clean_goal else "待确认"}

    try:
        raw_ns = json.loads(cp.get("next_steps") or "[]")
        if not isinstance(raw_ns, list):
            raw_ns = []
    except Exception:
        raw_ns = []
    next_steps = []
    for idx, ns in enumerate(raw_ns, 1):
        txt = _clean_text(str(ns), ws_root, redactions, flagged, f"{cp_id}:next_step_{idx}")
        if txt:
            next_steps.append({"text": txt, "source": f"{cp_id}#next-{idx}"})

    # Collect session-scoped pins, blocks, and watchdog live state (read-only)
    pins = [p for p in store.list_pins(conversation_id=cid, workspace_key=str(sess.get("workspace_key") or "")) if str(p.get("conversation_id") or "") == cid or str(p.get("scope") or "") == "workspace"]
    blocks = [b for b in store.get_active_blocks(cid, include_workspace_milestones=False) if str(b.get("conversation_id") or "") == cid]

    confirmed_decisions: list[dict[str, str]] = []
    open_issues: list[dict[str, str]] = []
    reference_notes: list[dict[str, str]] = []
    files_set: set[str] = set()

    for p in pins[:12]:
        txt = _clean_text(f"{p.get('title', '')}: {p.get('content', '')}", ws_root, redactions, flagged, str(p.get("pin_id") or "pin"))
        if txt:
            confirmed_decisions.append({"text": txt[:260], "source": str(p.get("pin_id") or "pin")})

    for b in blocks[:12]:
        bid = str(b.get("block_id") or "")
        for d in (b.get("decisions") or [])[:4]:
            dt = _clean_text(str(d), ws_root, redactions, flagged, f"{bid}:decision")
            if dt:
                confirmed_decisions.append({"text": dt[:220], "source": bid})
        for q in (b.get("open_questions") or [])[:4]:
            qt = _clean_text(str(q), ws_root, redactions, flagged, f"{bid}:open_question")
            if qt:
                open_issues.append({"text": qt[:220], "source": bid})
        for ent in (b.get("entities") or [])[:15]:
            rel = to_relative_posix_path(str(ent), ws_root)
            if rel:
                files_set.add(rel)
        summ = _clean_text(str(b.get("summary") or ""), ws_root, redactions, flagged, f"{bid}:summary")
        if summ:
            reference_notes.append({"text": f"{b.get('title', '')}: {summ[:240]}", "source": f"{bid} (参考资料)"})

    verification_records: list[dict[str, str]] = []
    try:
        for w in store.get_guard().list_watchdog_sessions():
            if w.get("conversation_id") == cid:
                for mf in (w.get("modified_files") or []):
                    rel = to_relative_posix_path(str(mf), ws_root)
                    if rel:
                        files_set.add(rel)
                lts = _clean_text(str(w.get("last_test_status") or ""), ws_root, redactions, flagged, "watchdog:last_test")
                if lts:
                    verification_records.append({"text": f"最近验证状态: {lts}", "source": "watchdog"})
                break
    except Exception:
        pass

    bundle: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "exported_at": datetime.now(timezone.utc).replace(microsecond=0).isoformat(),
        "conversation_id": cid,
        "checkpoint_id": cp_id,
        "checkpoint_created_at": str(cp.get("created_at") or ""),
        "goal": goal_obj,
        "confirmed_decisions": confirmed_decisions,
        "files": sorted(files_set),
        "verification_records": verification_records,
        "open_issues": open_issues,
        "next_steps": next_steps,
        "reference_notes": reference_notes,
        "redactions_count": redactions[0],
        "flagged_items": flagged,
    }

    md = _render_handoff_markdown(bundle)
    if not write:
        return {
            "ok": True,
            "mode": "preview",
            "written": False,
            "bundle": bundle,
            "markdown_preview": md,
        }

    if not out_dir:
        return {
            "ok": False,
            "error_code": "missing_out_dir",
            "error": "写入交接包必须提供 `--out DIR`。",
        }

    target = Path(os.path.expanduser(str(out_dir)))
    if target.exists():
        if not target.is_dir():
            return {
                "ok": False,
                "error_code": "output_exists",
                "error": f"输出路径已存在且不是目录：{target}",
            }
        existing_entries = list(target.iterdir())
        if existing_entries:
            return {
                "ok": False,
                "error_code": "output_exists",
                "error": f"输出目录已存在且非空，拒绝覆盖已有交接包：{target}",
            }

    target.mkdir(parents=True, exist_ok=True)
    md_path = target / "HANDOFF.md"
    json_path = target / "context.json"
    md_path.write_text(md, encoding="utf-8")
    json_path.write_text(json.dumps(bundle, indent=2, ensure_ascii=False), encoding="utf-8")

    return {
        "ok": True,
        "mode": "written",
        "written": True,
        "out_dir": str(target),
        "files_written": [str(md_path), str(json_path)],
        "bundle": bundle,
    }

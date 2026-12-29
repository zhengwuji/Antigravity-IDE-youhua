"""Pure-stdlib MCP (Model Context Protocol) Stdio Server for Billion-Context v3.0.

Fuses `ranxianglei/billion-context` (ACP LSM Tree) + `zou172866/Antigravity-agy-dart`
(KV-Cache Warmth & Auto-Keepalive, Quota Guards, Fast Batch Tools, FTS5 Vault, & Crash Rescue).

Invariants:
  - 0 external dependencies (Python 3.12 stdlib only)
  - 0-byte stderr pollution
  - Canonical sorted `tools/list` for 100% deterministic Turn-0 prefix fingerprint
  - All model-facing tool text responses strictly `<= 8.8 KB` UTF-8 safe
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlparse

PLUGIN_ROOT = Path(__file__).resolve().parent.parent
if str(PLUGIN_ROOT) not in sys.path:
    sys.path.insert(0, str(PLUGIN_ROOT))

from core.acp_store import ACPStore  # noqa: E402
from core.agy_compat import (  # noqa: E402
    detect_non_workspace_cwd,
    detect_plugin_install_dir,
    infer_cwd_from_all_absolute_tool_args,
    is_explicit_absolute_or_home_path,
    parse_schema_compat_mode,
    parse_tool_filter,
    resolve_host_compat,
    sanitize_schema_to_minimal_subset,
)
from core.agy_utils import MCP_CALL_BUDGET_SEC  # noqa: E402
from core.guard_engine import MAX_INLINE_UTF8_BYTES, truncate_utf8_safe  # noqa: E402

def _load_plugin_version() -> str:
    try:
        meta = json.loads((PLUGIN_ROOT / "plugin.json").read_text(encoding="utf-8"))
        v = str(meta.get("version") or "").strip()
        if v:
            return v
    except Exception:
        pass
    return "1.0.0"


PLUGIN_VERSION = _load_plugin_version()
SUPPORTED_PROTOCOL_VERSIONS = ("2025-06-18", "2025-03-26", "2024-11-05")
APP_URI = "ui://billion-context/dashboard.html"
UI_FILE = PLUGIN_ROOT / "ui" / "dashboard.html"
LEGACY_UI_FILE = PLUGIN_ROOT / "ui" / "context_estimator.html"
UI_MIME_TYPE = "text/html;profile=mcp-app"

_RAW_TOOLS_SPEC: list[dict[str, Any]] = [
    {
        "name": "acp_status",
        "description": (
            "Inspect current Antigravity session 512K context telemetry, KV-cache warmth & TTL countdown, "
            "prompt cache hit rate, guard token savings, LSM memory blocks (T1/T2/T3), pinned invariants, "
            "and semantic episode ranges ready to compress."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "conversation_id": {"type": "string", "description": "Optional conversation ID."},
                "detail": {"type": "string", "enum": ["compact", "full"], "default": "compact"},
            },
        },
    },
    {
        "name": "compress",
        "description": (
            "Active Context Pruning (ranxianglei/billion-context acp-kernel + Zero-LLM extractive pipeline): "
            "fold older steps into T1 Capture (`capture` or zero-LLM `auto_fold`), merge 2+ blocks into T2 Milestone / "
            "T3 Epoch (`distill`/`auto_distill`/`condense`/`auto_condense`), or run a full 3-tier sweep (`auto_sweep`)."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "conversation_id": {"type": "string"},
                "operation": {
                    "type": "string",
                    "enum": ["capture", "auto_fold", "distill", "auto_distill", "condense", "auto_condense", "auto_sweep"],
                },
                "mode": {"type": "string", "enum": ["steps", "blocks"], "default": "steps"},
                "range_ref": {"type": "string", "description": "e.g. 's00000..s00025'"},
                "start_step": {"type": "integer"},
                "end_step": {"type": "integer"},
                "block_ids": {"type": "array", "items": {"type": "string"}},
                "title": {"type": "string"},
                "summary": {"type": "string"},
                "entities": {"type": "array", "items": {"type": "string"}},
                "decisions": {"type": "array", "items": {"type": "string"}},
                "open_questions": {"type": "array", "items": {"type": "string"}},
            },
        },
    },
    {
        "name": "decompress",
        "description": (
            "Reversibly restore child block summaries (depth='children') or verbatim steps from "
            "transcript_full.jsonl (depth='raw') for any compressed block_id across the workspace."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "conversation_id": {"type": "string"},
                "block_id": {"type": "string"},
                "range_ref": {"type": "string"},
                "start_step": {"type": "integer"},
                "end_step": {"type": "integer"},
                "depth": {"type": "string", "enum": ["raw", "children"], "default": "raw"},
                "offset_step": {"type": "integer"},
                "include_thinking": {"type": "boolean", "default": False},
                "max_chars": {"type": "integer", "default": 8000},
            },
        },
    },
    {
        "name": "search_context",
        "description": (
            "Search across compressed LSM blocks (T1/T2/T3), pinned invariants, indexed FTS5 vault docs/logs, "
            "and full transcripts across the workspace by keywords or regex."
        ),
        "inputSchema": {
            "type": "object",
            "required": ["query"],
            "properties": {
                "query": {"type": "string"},
                "conversation_id": {"type": "string"},
                "scope": {"type": "string", "enum": ["all", "blocks", "transcript", "pins", "vault"], "default": "all"},
                "workspace_wide": {"type": "boolean", "default": True},
                "limit": {"type": "integer", "default": 10},
            },
        },
    },
    {
        "name": "pin_context",
        "description": "Pin, update (deduplicated by title), unpin, or list protected invariants across compression and handoffs.",
        "inputSchema": {
            "type": "object",
            "required": ["action"],
            "properties": {
                "action": {"type": "string", "enum": ["pin", "unpin", "list"]},
                "conversation_id": {"type": "string"},
                "scope": {"type": "string", "enum": ["conversation", "workspace"], "default": "conversation"},
                "category": {"type": "string", "enum": ["invariant", "decision", "architecture", "file", "todo", "note"], "default": "invariant"},
                "title": {"type": "string"},
                "content": {"type": "string"},
                "pin_id": {"type": "string"},
                "step_ref": {"type": "integer"},
            },
        },
    },
    {
        "name": "handoff_checkpoint",
        "description": "Create or retrieve a lossless Session Continuation Packet for /compact or fresh session resumption.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": ["create", "latest", "list"], "default": "create"},
                "conversation_id": {"type": "string"},
                "current_goal": {"type": "string"},
                "next_steps": {"type": "array", "items": {"type": "string"}},
                "write_artifact": {"type": "boolean", "default": True},
            },
        },
    },
    {
        "name": "apply_edits",
        "description": (
            "Atomic or bestEffort multi-file edits across up to 50 workspace files in one turn, or atomic WAL undo via `rollback_id`. "
            "Supports hunks (target/replacement + startLine/endLine with unique <=50-line drift auto-recovery + replaceAll), "
            "`create` XOR `hunks` + `overwrite`, `dryRun`, `bestEffort`, `diff` (+-2 lines), JSON-string edits compat, "
            "and inline `verify` (CI=1, error hydration, spill, <=150s)."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "edits": {
                    "type": "array",
                    "minItems": 1,
                    "maxItems": 50,
                    "items": {
                        "type": "object",
                        "required": ["path"],
                        "properties": {
                            "path": {"type": "string"},
                            "hunks": {
                                "type": "array",
                                "items": {
                                    "type": "object",
                                    "required": ["target", "replacement"],
                                    "properties": {
                                        "target": {"type": "string"},
                                        "replacement": {"type": "string"},
                                        "startLine": {"type": "integer", "minimum": 1},
                                        "endLine": {"type": "integer", "minimum": 1},
                                        "replaceAll": {"type": "boolean"},
                                        "replace_all": {"type": "boolean"},
                                    },
                                },
                            },
                            "create": {"type": "string"},
                            "overwrite": {"type": "boolean"},
                            "target": {"type": "string"},
                            "replacement": {"type": "string"},
                            "replaceAll": {"type": "boolean"},
                            "replace_all": {"type": "boolean"},
                        },
                    },
                },
                "rollback_id": {"type": "string", "description": "Optional WAL rollback_id from a prior apply_edits call to atomically undo it."},
                "cwd": {"type": "string"},
                "dryRun": {"type": "boolean"},
                "dry_run": {"type": "boolean"},
                "bestEffort": {"type": "boolean"},
                "best_effort": {"type": "boolean"},
                "diff": {"type": "boolean"},
                "verify": {"type": "string", "description": "Optional short test/build command run after atomic write (CI=1)."},
                "verifyTimeoutSec": {"type": "integer", "minimum": 1, "maximum": MCP_CALL_BUDGET_SEC},
                "verify_timeout_sec": {"type": "integer", "minimum": 1, "maximum": MCP_CALL_BUDGET_SEC},
                "maxVerifyChars": {"type": "integer", "minimum": 300, "maximum": 7500},
                "conversation_id": {"type": "string"},
            },
        },
    },
    {
        "name": "batch_search",
        "description": (
            "Parallel search (1-20 queries): text, regex, symbol (def-first), related (imports/tests/co-change), "
            "glob (*/{a,b}), fuzzy, and 16 read-only git subcommands. Supports per-query path, glob, fileType, multiline, "
            "enclosing=true (expands fn/class), outputMode (content|files_with_matches|count), sortBy (path|mtime), "
            "contextLines (0..20), maxResults (1..200), auto-skipping lockfiles/*.min.*/*.map, <=8.8KB with spill + FTS5 vault."
        ),
        "inputSchema": {
            "type": "object",
            "required": ["queries"],
            "properties": {
                "queries": {
                    "type": "array",
                    "minItems": 1,
                    "maxItems": 20,
                    "items": {
                        "type": "object",
                        "required": ["pattern"],
                        "properties": {
                            "type": {"type": "string", "enum": ["text", "regex", "symbol", "related", "glob", "fuzzy", "git"], "default": "text"},
                            "pattern": {"type": "string"},
                            "path": {"type": "string"},
                            "glob": {"type": "string"},
                            "fileType": {"type": "string"},
                            "multiline": {"type": "boolean"},
                            "enclosing": {"type": "boolean"},
                            "outputMode": {"type": "string", "enum": ["content", "files_with_matches", "count"]},
                            "sortBy": {"type": "string", "enum": ["path", "mtime"]},
                            "caseSensitive": {"type": "boolean"},
                            "case_insensitive": {"type": "boolean"},
                            "contextLines": {"type": "integer", "minimum": 0, "maximum": 20},
                            "maxResults": {"type": "integer", "minimum": 1, "maximum": 200},
                            "max_results": {"type": "integer", "minimum": 1, "maximum": 200},
                        },
                    },
                },
                "cwd": {"type": "string"},
                "maxChars": {"type": "integer", "minimum": 500, "maximum": 8800},
                "conversation_id": {"type": "string"},
            },
        },
    },
    {
        "name": "quick_outline",
        "description": (
            "Fast symbol/section outlines or signatures-only skeleton (mode='skeleton') for up to 40 files "
            "(18+ languages: TS/JS/HTML/Vue/Svelte/Astro/CSS/Py/GDScript/Go/Rust/Java/Kotlin/C#/Swift/C++/Dart/Shell/MD/JSON/YAML/SQL/Dockerfile/Proto/GraphQL/Terraform) "
            "before ranged read_file. maxChars default 8500; 8800B UTF-8 max."
        ),
        "inputSchema": {
            "type": "object",
            "required": ["paths"],
            "properties": {
                "cwd": {"type": "string"},
                "paths": {"type": "array", "minItems": 1, "maxItems": 40, "items": {"type": "string"}},
                "mode": {"type": "string", "enum": ["outline", "skeleton"]},
                "maxChars": {"type": "integer", "minimum": 1000, "maximum": 8800},
                "conversation_id": {"type": "string"},
            },
        },
    },
    {
        "name": "read_slices",
        "description": (
            "Batch-extract a PageRank architectural repo map (`repo_map=True`), 18-language symbol outlines (up to 40 `outlines`), "
            "direct symbol bodies (`symbols`: 'path::sym1,Cls.m', up to 30), and/or targeted line slices (`slices` or `lineRanges`: 'path:s-e,s2-e2') "
            "in one turn (<=8.8KB, overflow auto-archived to FTS5 vault)."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "repo_map": {"type": "boolean", "default": False, "description": "Generate a PageRank dependency-ranked workspace Repo Map."},
                "max_files": {"type": "integer", "default": 15, "description": "Max ranked files to include when repo_map=True (1-40)."},
                "focus_query": {"type": "string", "description": "Optional keywords to boost relevant files in repo_map."},
                "outlines": {"type": "array", "maxItems": 40, "items": {"type": "string"}, "description": "File paths to outline."},
                "symbols": {"type": "array", "maxItems": 30, "items": {"type": "string"}, "description": "Symbol bodies: 'path::sym1,Cls.m' or 'path#sym'."},
                "slices": {
                    "type": "array",
                    "maxItems": 30,
                    "items": {
                        "type": "object",
                        "required": ["path", "ranges"],
                        "properties": {
                            "path": {"type": "string"},
                            "ranges": {"type": "array", "items": {"type": "array", "items": {"type": "integer"}}},
                        },
                    },
                },
                "lineRanges": {"type": "array", "maxItems": 30, "items": {"type": "string"}, "description": "Shorthand 'path:start-end,s2-e2'."},
                "maxChars": {"type": "integer", "minimum": 1000, "maximum": 8800},
                "cwd": {"type": "string"},
                "conversation_id": {"type": "string"},
            },
        },
    },
    {
        "name": "run_checks",
        "description": (
            f"Run up to 12 independent non-interactive shell commands concurrently (concurrency 1..8, shared {MCP_CALL_BUDGET_SEC}s budget, CI=1 default). "
            "outputMode='compact' (default) folds passing items to 1-line summaries and preserves failing root causes + error hydration + spill file; "
            "failFast=true aborts remaining commands on first failure."
        ),
        "inputSchema": {
            "type": "object",
            "required": ["commands"],
            "properties": {
                "commands": {
                    "type": "array",
                    "minItems": 1,
                    "maxItems": 12,
                    "items": {
                        "type": "object",
                        "required": ["command"],
                        "properties": {
                            "name": {"type": "string"},
                            "command": {"type": "string"},
                            "cwd": {"type": "string"},
                            "timeoutSec": {"type": "integer", "minimum": 1, "maximum": MCP_CALL_BUDGET_SEC},
                        },
                    },
                },
                "concurrency": {"type": "integer", "minimum": 1, "maximum": 8},
                "timeoutSec": {"type": "integer", "minimum": 1, "maximum": MCP_CALL_BUDGET_SEC},
                "outputMode": {"type": "string", "enum": ["compact", "full"]},
                "failFast": {"type": "boolean"},
                "maxChars": {"type": "integer", "minimum": 500, "maximum": 8800},
                "cwd": {"type": "string"},
                "conversation_id": {"type": "string"},
            },
        },
    },
    {
        "name": "ctx_index",
        "description": "Index long Markdown/docs/logs (`path` or `text`) or SSRF-guarded public `url` by section into local FTS5 vault.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "path": {"type": "string"},
                "url": {"type": "string"},
                "text": {"type": "string"},
                "label": {"type": "string", "default": "doc"},
                "conversation_id": {"type": "string"},
            },
        },
    },
    {
        "name": "ctx_execute",
        "description": "Execute a short local Python or PowerShell filter script on huge logs/JSON/CSVs, returning only <=8.8KB summary.",
        "inputSchema": {
            "type": "object",
            "required": ["code"],
            "properties": {
                "intent": {"type": "string"},
                "language": {"type": "string", "enum": ["python", "powershell"], "default": "python"},
                "code": {"type": "string"},
                "cwd": {"type": "string"},
                "timeoutSec": {"type": "integer", "default": 30},
                "conversation_id": {"type": "string"},
            },
        },
    },
    {
        "name": "ctx_rescue",
        "description": "Generate a redacted Crash/Stall Session Rescue Brief (modified files, git status, last test status, pins, LSM blocks) to resume after a hang or /compact.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "conversation_id": {"type": "string"},
            },
        },
    },
    {
        "name": "ctx_purge",
        "description": "Purge indexed FTS5 vault chunks and duplicate-read caches ('stale', 'session', or 'all').",
        "inputSchema": {
            "type": "object",
            "properties": {
                "scope": {"type": "string", "enum": ["stale", "session", "all"], "default": "stale"},
                "conversation_id": {"type": "string"},
            },
        },
    },
    {
        "name": "context_estimator_ui",
        "title": "Billion Context 控制台",
        "description": (
            "Open the Billion-Context Studio plugin control center (上下文估算 · 缓存续温 · 崩溃抢救 · 记忆树 · 护栏配置) "
            "inline in chat, in the side panel, or full-page from the global sidebar."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "conversation_id": {"type": "string"},
            },
        },
        "_meta": {
            "ui": {"resourceUri": APP_URI},
            "com.google.antigravity/ui": {
                "entrypoints": [
                    {"type": "global", "title": "Billion Context Studio"},
                ]
            },
        },
    },
    # App-only interactive UI tools
    {
        "name": "app_refresh_estimator",
        "description": "App-only: refresh full plugin dashboard & estimator state.",
        "inputSchema": {"type": "object", "properties": {"conversation_id": {"type": "string"}}},
        "_meta": {"ui": {"visibility": ["app"]}},
    },
    {
        "name": "app_update_settings",
        "description": "App-only: update persistent quota guard & keepalive settings.",
        "inputSchema": {"type": "object", "properties": {"settings": {"type": "object"}, "conversation_id": {"type": "string"}}},
        "_meta": {"ui": {"visibility": ["app"]}},
    },
    {
        "name": "app_set_keepalive",
        "description": "App-only: set per-session or global cache keepalive schedule.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "conversation_id": {"type": "string"},
                "mode": {"type": "string"},
                "max_pings": {"type": "integer"},
            },
        },
        "_meta": {"ui": {"visibility": ["app"]}},
    },
    {
        "name": "app_create_checkpoint",
        "description": "App-only: create a lossless ACP handoff checkpoint.",
        "inputSchema": {"type": "object", "properties": {"conversation_id": {"type": "string"}}},
        "_meta": {"ui": {"visibility": ["app"]}},
    },
    {
        "name": "app_build_rescue",
        "description": "App-only: build a 1-click Crash/Stall Rescue Brief.",
        "inputSchema": {"type": "object", "properties": {"conversation_id": {"type": "string"}}},
        "_meta": {"ui": {"visibility": ["app"]}},
    },
    {
        "name": "app_search_context",
        "description": "App-only: unified search across blocks, pins, vault, and transcripts.",
        "inputSchema": {"type": "object", "required": ["query"], "properties": {"query": {"type": "string"}, "conversation_id": {"type": "string"}}},
        "_meta": {"ui": {"visibility": ["app"]}},
    },
    {
        "name": "app_purge_vault",
        "description": "App-only: purge stale/session/all vault caches.",
        "inputSchema": {"type": "object", "properties": {"scope": {"type": "string"}, "conversation_id": {"type": "string"}}},
        "_meta": {"ui": {"visibility": ["app"]}},
    },
    {
        "name": "app_audit_prefix",
        "description": "App-only: audit Turn-0 MCP tool prefix budget & Skills frontmatter tax.",
        "inputSchema": {"type": "object", "properties": {"conversation_id": {"type": "string"}}},
        "_meta": {"ui": {"visibility": ["app"]}},
    },
    {
        "name": "app_auto_fold",
        "description": "App-only: zero-LLM deterministic extractive episode fold with observation masking.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "conversation_id": {"type": "string"},
                "range_ref": {"type": "string"},
            },
        },
        "_meta": {"ui": {"visibility": ["app"]}},
    },
    {
        "name": "app_auto_distill",
        "description": "App-only: zero-LLM deterministic T1->T2 block distillation.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "conversation_id": {"type": "string"},
                "block_ids": {"type": "array", "items": {"type": "string"}},
            },
        },
        "_meta": {"ui": {"visibility": ["app"]}},
    },
    {
        "name": "app_manual_compress",
        "description": "App-only: run a manual full 3-tier zero-LLM LSM compression sweep, guarantee a fresh continuation checkpoint, and optionally dispatch /compact to Antigravity composer.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "conversation_id": {"type": "string"},
                "trigger_compact": {"type": "boolean", "default": False},
                "dispatch_compact": {"type": "boolean", "default": False},
            },
        },
        "_meta": {"ui": {"visibility": ["app"]}},
    },
    {
        "name": "app_continuity",
        "description": "App-only: local continuity dashboard.",
        "inputSchema": {"type": "object", "required": ["conversation_id"],
                        "properties": {k: {"type": "string"} for k in ("conversation_id", "op", "value", "before", "after")}},
        "_meta": {"ui": {"visibility": ["app"]}},
    },
    {
        "name": "app_preview_compact",
        "description": "App-only: read-only preview of what pack_memory will retain/omit after compaction.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "conversation_id": {"type": "string"},
                "max_chars": {"type": "integer"},
            },
        },
        "_meta": {"ui": {"visibility": ["app"]}},
    },
    {
        "name": "app_resolve_pin_conflict",
        "description": "App-only: resolve a suspected superseded Pin conflict (keep_invariant / archive / mark_historical).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "conversation_id": {"type": "string"},
                "pin_id": {"type": "string"},
                "resolution": {"type": "string", "enum": ["keep_invariant", "archive", "mark_historical"]},
            },
            "required": ["pin_id", "resolution"],
        },
        "_meta": {"ui": {"visibility": ["app"]}},
    },
    {
        "name": "app_preview_rollback",
        "description": "App-only: read-only WAL rollback preview verifying session scope and post-edit conflicts.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "conversation_id": {"type": "string"},
                "wal_id": {"type": "string"},
                "workspace_root": {"type": "string"},
            },
        },
        "_meta": {"ui": {"visibility": ["app"]}},
    },
    {
        "name": "app_save_rollback_copy",
        "description": "App-only: safely save original WAL snapshot files to a backup folder without overwriting live files.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "conversation_id": {"type": "string"},
                "wal_id": {"type": "string"},
                "workspace_root": {"type": "string"},
            },
        },
        "_meta": {"ui": {"visibility": ["app"]}},
    },
    {
        "name": "app_rollback_edit",
        "description": "App-only: rollback a verified session-scoped apply_edits WAL snapshot.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "conversation_id": {"type": "string"},
                "wal_id": {"type": "string"},
                "workspace_root": {"type": "string"},
            },
        },
        "_meta": {"ui": {"visibility": ["app"]}},
    },
    {
        "name": "app_add_skeleton_rule",
        "description": "App-only: add a file path/suffix to force_skeleton_paths.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "conversation_id": {"type": "string"},
                "path": {"type": "string"},
            },
        },
        "_meta": {"ui": {"visibility": ["app"]}},
    },
    {
        "name": "app_remove_skeleton_rule",
        "description": "App-only: remove a file path/suffix from force_skeleton_paths.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "conversation_id": {"type": "string"},
                "path": {"type": "string"},
            },
        },
        "_meta": {"ui": {"visibility": ["app"]}},
    },
]

# Canonical alphabetical sort by tool name for 100% deterministic Turn-0 prefix hash
TOOLS_SPEC: list[dict[str, Any]] = sorted(_RAW_TOOLS_SPEC, key=lambda t: t["name"])


def _write_message(msg: dict[str, Any]) -> None:
    payload = (json.dumps(msg, ensure_ascii=False) + "\n").encode("utf-8")
    sys.stdout.buffer.write(payload)
    sys.stdout.buffer.flush()


def _success(req_id: Any, result: dict[str, Any]) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": req_id, "result": result}


def _error(req_id: Any, code: int, message: str) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": req_id, "error": {"code": code, "message": message}}


def _clean_payload(obj: Any) -> Any:
    """Strip None values recursively to slash MCP JSON token overhead (mcp-context-cleaner style)."""
    if isinstance(obj, dict):
        return {k: _clean_payload(v) for k, v in obj.items() if v is not None}
    if isinstance(obj, list):
        return [_clean_payload(x) for x in obj]
    return obj


def _compact_json(obj: Any) -> str:
    return json.dumps(_clean_payload(obj), separators=(",", ":"), ensure_ascii=False)


def _text_result(text: str) -> dict[str, Any]:
    return {
        "content": [{"type": "text", "text": truncate_utf8_safe(text, max_bytes=MAX_INLINE_UTF8_BYTES)}],
        "isError": False,
    }


def _handle_tool_call(store: ACPStore, name: str, args: dict[str, Any]) -> dict[str, Any]:
    guard = store.get_guard()

    if name == "acp_status":
        snap = store.get_estimator_snapshot(conversation_id=args.get("conversation_id"))
        st = store.get_status(conversation_id=args.get("conversation_id"), detail=args.get("detail", "compact"))
        st["kv_cache"] = {
            "warmth": snap["kv_cache"]["warmth"],
            "ttl_display": snap["kv_cache"]["ttl_display"],
            "estimated_cache_usd_saved": snap["kv_cache"]["estimated_cache_usd_saved"],
        }
        st["guard_savings"] = snap["guard"]["savings"]
        return _text_result(_compact_json(st))

    if name == "compress":
        op = (args.get("operation") or "").strip().lower()
        mode = args.get("mode", "steps")
        if op == "auto_fold":
            res = store.auto_fold_episode(
                conversation_id=args.get("conversation_id"),
                range_ref=args.get("range_ref"),
                start_step=int(args["start_step"]) if args.get("start_step") is not None else None,
                end_step=int(args["end_step"]) if args.get("end_step") is not None else None,
            )
        elif op == "auto_distill":
            res = store.auto_distill_blocks(
                conversation_id=args.get("conversation_id"),
                block_ids=args.get("block_ids"),
                target_tier=2,
            )
        elif op == "auto_condense":
            res = store.auto_distill_blocks(
                conversation_id=args.get("conversation_id"),
                block_ids=args.get("block_ids"),
                target_tier=3,
            )
        elif op == "auto_sweep":
            res = store.auto_compress_sweep(
                conversation_id=args.get("conversation_id"),
                create_checkpoint=True,
                reason="mcp_auto_sweep",
            )
        elif op in ("distill", "condense") or mode == "blocks" or args.get("block_ids"):
            res = store.compress_blocks(
                conversation_id=args.get("conversation_id"),
                block_ids=args.get("block_ids") or [],
                title=args.get("title", ""),
                summary=args.get("summary", ""),
                entities=args.get("entities"),
                decisions=args.get("decisions"),
                open_questions=args.get("open_questions"),
                operation=op if op in ("distill", "condense") else None,
            )
        else:
            res = store.compress_steps(
                conversation_id=args.get("conversation_id"),
                start_step=int(args["start_step"]) if args.get("start_step") is not None else None,
                end_step=int(args["end_step"]) if args.get("end_step") is not None else None,
                range_ref=args.get("range_ref"),
                title=args.get("title", ""),
                summary=args.get("summary", ""),
                entities=args.get("entities"),
                decisions=args.get("decisions"),
                open_questions=args.get("open_questions"),
            )
        return _text_result(json.dumps(res, indent=2, ensure_ascii=False))

    if name == "decompress":
        res = store.decompress(
            conversation_id=args.get("conversation_id"),
            block_id=args.get("block_id"),
            range_ref=args.get("range_ref"),
            start_step=int(args["start_step"]) if args.get("start_step") is not None else None,
            end_step=int(args["end_step"]) if args.get("end_step") is not None else None,
            depth=str(args.get("depth", "raw")),
            offset_step=int(args["offset_step"]) if args.get("offset_step") is not None else None,
            include_thinking=bool(args.get("include_thinking", False)),
            max_chars=min(8000, int(args.get("max_chars", 8000))),
        )
        return _text_result(json.dumps(res, indent=2, ensure_ascii=False))

    if name == "search_context":
        scope = str(args.get("scope", "all"))
        q = str(args.get("query") or "")
        limit = int(args.get("limit", 10))
        if scope == "vault":
            vhits = guard.ctx_vault_search(q, limit=limit)
            return _text_result(json.dumps({"query": q, "total_hits": len(vhits), "hits": vhits}, indent=2, ensure_ascii=False))
        res = store.search_context(
            query=q,
            conversation_id=args.get("conversation_id"),
            scope=scope,
            workspace_wide=bool(args.get("workspace_wide", True)),
            limit=limit,
        )
        if scope == "all":
            vhits = guard.ctx_vault_search(q, limit=4)
            for vh in vhits:
                res["hits"].append(
                    {
                        "source": "vault",
                        "ref": vh["source_id"],
                        "title": f"{vh['label']} · {vh['heading']}",
                        "snippet": vh["snippet"][:380],
                        "score": 70,
                    }
                )
            res["total_hits"] = len(res["hits"])
        return _text_result(json.dumps(res, indent=2, ensure_ascii=False))

    if name == "pin_context":
        action = args.get("action", "list")
        if action == "pin":
            if not args.get("title") or not args.get("content"):
                raise ValueError("title and content are required when action='pin'")
            res = store.pin(
                title=str(args["title"]),
                content=str(args["content"]),
                conversation_id=args.get("conversation_id"),
                scope=args.get("scope", "conversation"),
                category=args.get("category", "invariant"),
                step_ref=int(args["step_ref"]) if args.get("step_ref") is not None else None,
            )
        elif action == "unpin":
            if not args.get("pin_id"):
                raise ValueError("pin_id is required when action='unpin'")
            res = store.unpin(str(args["pin_id"]))
        else:
            cid = args.get("conversation_id")
            sess = store.resolve_session(cid)
            res = {
                "conversation_id": sess["conversation_id"] if sess else cid,
                "pins": store.list_pins(
                    conversation_id=sess["conversation_id"] if sess else cid,
                    workspace_key=sess.get("workspace_key") if sess else None,
                ),
            }
        return _text_result(json.dumps(res, indent=2, ensure_ascii=False))

    if name == "handoff_checkpoint":
        action = args.get("action", "create")
        sess = store.resolve_session(args.get("conversation_id"))
        cid = sess["conversation_id"] if sess else args.get("conversation_id")
        ws_key = sess.get("workspace_key") if sess else None
        if action == "create":
            res = store.create_checkpoint(
                conversation_id=cid,
                current_goal=str(args.get("current_goal") or ""),
                next_steps=args.get("next_steps") or [],
                reason="manual",
                write_artifact=bool(args.get("write_artifact", True)),
            )
        elif action == "latest":
            cp = store.get_latest_checkpoint(conversation_id=cid, workspace_key=ws_key)
            res = cp if cp else {"status": "NONE", "message": "No checkpoints recorded yet."}
        else:
            res = {"checkpoints": store.list_checkpoints(workspace_key=ws_key)}
        return _text_result(json.dumps(res, indent=2, ensure_ascii=False))

    if name == "apply_edits":
        sess = store.resolve_session(args.get("conversation_id"))
        eff_cwd = _resolve_fast_cwd("apply_edits", args, sess)
        res = guard.apply_edits(
            edits=args.get("edits"),
            cwd=eff_cwd,
            dry_run=bool(args.get("dryRun", args.get("dry_run", False))),
            best_effort=bool(args.get("bestEffort", args.get("best_effort", False))),
            diff=bool(args.get("diff", False)),
            verify=args.get("verify"),
            verify_timeout_sec=int(args.get("verifyTimeoutSec", args.get("verify_timeout_sec", 60)) or 60),
            max_verify_chars=int(args.get("maxVerifyChars", 4000) or 4000),
            conversation_id=sess["conversation_id"] if sess else args.get("conversation_id"),
            rollback_id=args.get("rollback_id"),
        )
        return _text_result(_compact_json(res))

    if name == "batch_search":
        sess = store.resolve_session(args.get("conversation_id"))
        eff_cwd = _resolve_fast_cwd("batch_search", args, sess)
        out = guard.batch_search(
            queries=args.get("queries"),
            cwd=eff_cwd,
            conversation_id=sess["conversation_id"] if sess else args.get("conversation_id"),
            max_chars=int(args.get("maxChars", 8500) or 8500),
        )
        if out.get("is_error"):
            return {"content": [{"type": "text", "text": out["formatted"]}], "isError": True}
        return _text_result(out["formatted"])

    if name == "quick_outline":
        sess = store.resolve_session(args.get("conversation_id"))
        eff_cwd = _resolve_fast_cwd("quick_outline", args, sess)
        out = guard.quick_outline(
            paths=args.get("paths"),
            mode=str(args.get("mode") or "outline"),
            cwd=eff_cwd,
            max_chars=int(args.get("maxChars", 8500) or 8500),
            conversation_id=sess["conversation_id"] if sess else args.get("conversation_id"),
        )
        return {"content": [{"type": "text", "text": truncate_utf8_safe(out["text"], max_bytes=MAX_INLINE_UTF8_BYTES)}], "isError": bool(out.get("is_error"))}

    if name == "read_slices":
        sess = store.resolve_session(args.get("conversation_id"))
        eff_cwd = _resolve_fast_cwd("read_slices", args, sess)
        text = guard.read_slices(
            outlines=args.get("outlines"),
            symbols=args.get("symbols"),
            slices=args.get("slices"),
            line_ranges=args.get("lineRanges"),
            cwd=eff_cwd,
            conversation_id=sess["conversation_id"] if sess else args.get("conversation_id"),
            repo_map=bool(args.get("repo_map", False)),
            max_files=int(args.get("max_files", 15)),
            focus_query=str(args.get("focus_query") or ""),
            max_chars=int(args.get("maxChars", 8500) or 8500),
        )
        return _text_result(text)

    if name == "run_checks":
        sess = store.resolve_session(args.get("conversation_id"))
        eff_cwd = _resolve_fast_cwd("run_checks", args, sess)
        text = guard.run_checks(
            commands=args.get("commands"),
            cwd=eff_cwd,
            conversation_id=sess["conversation_id"] if sess else args.get("conversation_id"),
            concurrency=int(args.get("concurrency", 4) or 4),
            timeout_sec=int(args.get("timeoutSec", 60) or 60),
            output_mode=str(args.get("outputMode") or "compact"),
            fail_fast=bool(args.get("failFast", False)),
            max_chars=int(args.get("maxChars", 8000) or 8000),
        )
        return _text_result(text)

    if name == "ctx_index":
        sess = store.resolve_session(args.get("conversation_id"))
        res = guard.ctx_index(
            path=args.get("path"),
            url=args.get("url"),
            text=args.get("text"),
            label=str(args.get("label") or "doc"),
            conversation_id=sess["conversation_id"] if sess else args.get("conversation_id"),
            workspace_key=(sess.get("workspace_key") or "") if sess else "",
        )
        return _text_result(json.dumps(res, indent=2, ensure_ascii=False))

    if name == "ctx_execute":
        sess = store.resolve_session(args.get("conversation_id"))
        res = guard.ctx_execute(
            code=str(args.get("code") or ""),
            language=str(args.get("language") or "python"),
            cwd=args.get("cwd") or (sess.get("cwd") if sess else None),
            timeout_sec=int(args.get("timeoutSec", 30)),
            intent=str(args.get("intent") or ""),
            conversation_id=sess["conversation_id"] if sess else args.get("conversation_id"),
        )
        return _text_result(json.dumps(res, indent=2, ensure_ascii=False))

    if name == "ctx_rescue":
        res = guard.build_rescue_brief(conversation_id=args.get("conversation_id"))
        return _text_result(res["rescue_markdown"])

    if name == "ctx_purge":
        res = guard.ctx_purge(
            scope=str(args.get("scope") or "stale"),
            conversation_id=args.get("conversation_id"),
        )
        return _text_result(json.dumps(res, indent=2, ensure_ascii=False))

    if name in ("context_estimator_ui", "app_refresh_estimator"):
        snap = store.get_estimator_snapshot(conversation_id=args.get("conversation_id"))
        est = snap["estimator"]
        kv = snap["kv_cache"]
        summary_text = (
            f"Billion Context 控制台 | 占用/容量: {est['usage_display']} | 模型: {est['sample_model_display']} | "
            f"缓存: {est['cache_hit_percent']} ({kv['warmth']} · {kv['ttl_display']}) | 已省: {snap['guard']['combined_saved_display']}"
        )
        return {
            "content": [{"type": "text", "text": summary_text}],
            "structuredContent": snap,
            "isError": False,
        }

    if name == "app_update_settings":
        updated = guard.update_settings(args.get("settings") or {})
        snap = store.get_estimator_snapshot(conversation_id=args.get("conversation_id"))
        return {
            "content": [{"type": "text", "text": json.dumps({"settings": updated}, ensure_ascii=False)}],
            "structuredContent": snap,
            "isError": False,
        }

    if name == "app_set_keepalive":
        cid = args.get("conversation_id")
        mode = str(args.get("mode") or "off")
        if args.get("max_pings") is not None:
            guard.update_settings({"keepalive_max_pings": int(args["max_pings"])})
        if cid:
            guard.set_session_keepalive_mode(cid, mode)
        else:
            guard.update_settings({"keepalive_mode": mode})
        snap = store.get_estimator_snapshot(conversation_id=cid)
        return {
            "content": [{"type": "text", "text": json.dumps({"keepalive_mode": mode}, ensure_ascii=False)}],
            "structuredContent": snap,
            "isError": False,
        }

    if name == "app_create_checkpoint":
        cp = store.create_checkpoint(
            conversation_id=args.get("conversation_id"),
            reason="plugin_dashboard",
            write_artifact=True,
        )
        return {
            "content": [{"type": "text", "text": json.dumps({"checkpoint_id": cp["checkpoint_id"]}, ensure_ascii=False)}],
            "structuredContent": {"checkpoint_id": cp["checkpoint_id"], "artifact_path": cp.get("artifact_path")},
            "isError": False,
        }

    if name == "app_auto_fold":
        cid = args.get("conversation_id")
        fold_res = store.auto_fold_episode(conversation_id=cid, range_ref=args.get("range_ref") or None)
        snap = store.get_estimator_snapshot(conversation_id=cid)
        snap["action_result"] = fold_res
        return {
            "content": [{"type": "text", "text": json.dumps(fold_res, ensure_ascii=False)}],
            "structuredContent": snap,
            "isError": False,
        }

    if name == "app_auto_distill":
        cid = args.get("conversation_id")
        dist_res = store.auto_distill_blocks(conversation_id=cid, block_ids=args.get("block_ids") or None)
        snap = store.get_estimator_snapshot(conversation_id=cid)
        snap["action_result"] = dist_res
        return {
            "content": [{"type": "text", "text": json.dumps(dist_res, ensure_ascii=False)}],
            "structuredContent": snap,
            "isError": False,
        }

    if name == "app_manual_compress":
        cid = args.get("conversation_id")
        sess = store.resolve_session(cid) if cid and cid != "__empty__" else None
        tx_path = sess.get("transcript_path") if sess else None
        pre_tok = 0
        if sess:
            try:
                pre_tok = int((store.get_status(cid, detail="compact").get("telemetry") or {}).get("physical_prompt_tokens") or 0)
            except Exception:
                pre_tok = 0
        sw_res = store.auto_compress_sweep(
            conversation_id=cid,
            max_folds=8,
            create_checkpoint=True,
            include_prior_epochs=True,
            reason="manual_dashboard_compress",
        )
        if not sw_res.get("checkpoint_id"):
            cp = store.create_checkpoint(
                conversation_id=cid,
                reason="manual_dashboard_compress",
                write_artifact=True,
            )
            sw_res["checkpoint_id"] = cp.get("checkpoint_id")
            sw_res["artifact_path"] = cp.get("artifact_path")
            sw_res["checkpoint_created"] = bool(sw_res["checkpoint_id"])
        audit = store.preview_compact(cid).get("audit", {})
        sw_res["audit"] = audit
        sw_res["rehydration_ready"] = bool(audit.get("safe"))
        sw_res["compact_command"] = "/compact"
        if not sw_res["rehydration_ready"]:
            sw_res["compact_dispatch"] = {"dispatched": False, "reason": "恢复包未通过完整性检查"}
        elif bool(args.get("dispatch_compact", False)):
            from core.composer_dispatch import dispatch_composer_compact

            sw_res["compact_dispatch"] = dispatch_composer_compact(
                "/compact",
                allow_hotkey_fallback=False,
                transcript_path=tx_path,
                verify_checkpoint_sec=float(args.get("verify_checkpoint_sec") or 0.0),
            )
        else:
            sw_res["compact_dispatch"] = {"dispatched": False, "method": "skipped", "reason": "未请求自动发送"}
        if cid and cid != "__empty__":
            try:
                att = guard.record_compact_attempt(
                    conversation_id=cid,
                    source="manual",
                    pre_tokens=pre_tok,
                    checkpoint_id=str(sw_res.get("checkpoint_id") or ""),
                    transcript_path=tx_path,
                    dispatched=bool((sw_res.get("compact_dispatch") or {}).get("dispatched")),
                    dispatch_result=sw_res.get("compact_dispatch"),
                )
                sw_res["attempt_id"] = att.get("attempt_id")
                sw_res["compact_attempt"] = att
            except Exception:
                pass
        snap = store.get_estimator_snapshot(conversation_id=cid)
        snap["action_result"] = sw_res
        return {
            "content": [{"type": "text", "text": json.dumps(sw_res, ensure_ascii=False)}],
            "structuredContent": snap,
            "isError": False,
        }

    if name == "app_continuity":
        from core.continuity import studio
        data = studio(store, args.get("conversation_id"), args)
        return {"content": [{"type": "text", "text": "Continuity"}],
                "structuredContent": {"action_result": data}, "isError": False}

    if name == "app_preview_compact":
        cid = args.get("conversation_id")
        max_c = int(args.get("max_chars") or 6000)
        pv = store.preview_compact(conversation_id=cid or "__empty__", max_chars=max_c)
        snap = store.get_estimator_snapshot(conversation_id=cid)
        snap["action_result"] = pv
        return {
            "content": [{"type": "text", "text": json.dumps(pv, ensure_ascii=False)}],
            "structuredContent": snap,
            "isError": False,
        }

    if name == "app_resolve_pin_conflict":
        cid = args.get("conversation_id")
        pin_id = str(args.get("pin_id") or "").strip()
        resolution = str(args.get("resolution") or "").strip()
        res = store.resolve_pin_conflict(pin_id=pin_id, resolution=resolution)
        snap = store.get_estimator_snapshot(conversation_id=cid)
        snap["action_result"] = res
        return {
            "content": [{"type": "text", "text": json.dumps(res, ensure_ascii=False)}],
            "structuredContent": snap,
            "isError": False,
        }

    if name == "app_preview_rollback":
        cid = args.get("conversation_id")
        wal_id = args.get("wal_id") or None
        ws_root = args.get("workspace_root") or None
        pv = guard.preview_rollback_apply_edits(
            wal_id=wal_id,
            conversation_id=None if not cid or cid == "__empty__" else cid,
            workspace_root=ws_root,
            require_scope=True,
        )
        snap = store.get_estimator_snapshot(conversation_id=cid)
        snap["action_result"] = pv
        return {
            "content": [{"type": "text", "text": json.dumps(pv, ensure_ascii=False)}],
            "structuredContent": snap,
            "isError": False,
        }

    if name == "app_save_rollback_copy":
        cid = args.get("conversation_id")
        wal_id = str(args.get("wal_id") or "").strip()
        ws_root = args.get("workspace_root") or None
        res_copy = guard.save_rollback_copy(
            wal_id=wal_id,
            conversation_id=None if not cid or cid == "__empty__" else cid,
            workspace_root=ws_root,
            require_scope=True,
        )
        snap = store.get_estimator_snapshot(conversation_id=cid)
        snap["action_result"] = res_copy
        return {
            "content": [{"type": "text", "text": json.dumps(res_copy, ensure_ascii=False)}],
            "structuredContent": snap,
            "isError": False,
        }

    if name == "app_rollback_edit":
        cid = args.get("conversation_id")
        wal_id = args.get("wal_id") or None
        ws_root = args.get("workspace_root") or None
        rb_res = guard.rollback_apply_edits(
            wal_id=wal_id,
            conversation_id=None if not cid or cid == "__empty__" else cid,
            workspace_root=ws_root,
            require_scope=True,
        )
        snap = store.get_estimator_snapshot(conversation_id=cid)
        snap["action_result"] = rb_res
        return {
            "content": [{"type": "text", "text": json.dumps(rb_res, ensure_ascii=False)}],
            "structuredContent": snap,
            "isError": False,
        }

    if name == "app_add_skeleton_rule":
        cid = args.get("conversation_id")
        raw_path = str(args.get("path") or "").strip()
        if not raw_path:
            raise ValueError("Missing path for app_add_skeleton_rule")
        rule_res = guard.add_force_skeleton_path(raw_path)
        snap = store.get_estimator_snapshot(conversation_id=cid)
        snap["action_result"] = rule_res
        return {
            "content": [{"type": "text", "text": json.dumps(rule_res, ensure_ascii=False)}],
            "structuredContent": snap,
            "isError": False,
        }

    if name == "app_remove_skeleton_rule":
        cid = args.get("conversation_id")
        raw_path = str(args.get("path") or "").strip()
        rule_res = guard.remove_force_skeleton_path(raw_path)
        snap = store.get_estimator_snapshot(conversation_id=cid)
        snap["action_result"] = rule_res
        return {
            "content": [{"type": "text", "text": json.dumps(rule_res, ensure_ascii=False)}],
            "structuredContent": snap,
            "isError": False,
        }

    if name == "app_build_rescue":
        rb = guard.build_rescue_brief(conversation_id=args.get("conversation_id"))
        return {
            "content": [{"type": "text", "text": "Rescue brief generated"}],
            "structuredContent": rb,
            "isError": False,
        }

    if name == "app_search_context":
        q = str(args.get("query") or "")
        hits = store.search_context(
            query=q,
            conversation_id=args.get("conversation_id"),
            scope="all",
            workspace_wide=True,
            limit=10,
        )
        for vh in guard.ctx_vault_search(q, limit=5):
            hits["hits"].append(
                {
                    "source": "vault",
                    "ref": vh["source_id"],
                    "title": f"{vh['label']} · {vh['heading']}",
                    "snippet": vh["snippet"][:360],
                }
            )
        hits["total_hits"] = len(hits["hits"])
        return {
            "content": [{"type": "text", "text": json.dumps({"total_hits": hits["total_hits"]}, ensure_ascii=False)}],
            "structuredContent": hits,
            "isError": False,
        }

    if name == "app_purge_vault":
        res = guard.ctx_purge(scope=str(args.get("scope") or "stale"), conversation_id=args.get("conversation_id"))
        snap = store.get_estimator_snapshot(conversation_id=args.get("conversation_id"))
        return {
            "content": [{"type": "text", "text": json.dumps(res, ensure_ascii=False)}],
            "structuredContent": snap,
            "isError": False,
        }

    if name == "app_audit_prefix":
        cid_arg = args.get("conversation_id")
        sess = store.resolve_session(cid_arg)
        ws_dir = sess.get("cwd") if sess else None
        audit = guard.audit_prefix_and_skills(workspace_dir=ws_dir, conversation_id=sess.get("conversation_id") if sess else cid_arg)
        return {
            "content": [{"type": "text", "text": json.dumps(audit, ensure_ascii=False)}],
            "structuredContent": audit,
            "isError": False,
        }

    if name == "app_kv_audit":
        cid_arg = args.get("conversation_id")
        lim = int(args.get("limit") or 12)
        ka = guard.build_kv_quota_audit(conversation_id=cid_arg, limit=lim)
        return {
            "content": [{"type": "text", "text": json.dumps(ka, ensure_ascii=False)}],
            "structuredContent": ka,
            "isError": False,
        }

    raise ValueError(f"Unknown tool: {name}")


def _read_ui_html() -> str:
    if UI_FILE.exists():
        return UI_FILE.read_text(encoding="utf-8")
    if LEGACY_UI_FILE.exists():
        return LEGACY_UI_FILE.read_text(encoding="utf-8")
    raise FileNotFoundError(f"UI resource file not found: {UI_FILE}")


_SERVER_STATE: dict[str, Any] = {
    "default_cwd": None,
    "client_supports_roots": False,
    "roots_fetched": False,
    "next_server_req_id": 900_000,
    "host_compat": resolve_host_compat(),
    "schema_compat": parse_schema_compat_mode(os.environ.get("AGY_FAST_SCHEMA_COMPAT")) or "standard",
    "allowed_tools": None,
}


def _file_uri_to_path(uri: str) -> str | None:
    if not uri or not uri.startswith("file://"):
        return None
    parsed = urlparse(uri)
    raw_path = unquote(parsed.path or "")
    if sys.platform == "win32":
        if parsed.netloc:
            return f"\\\\{parsed.netloc}{raw_path.replace('/', chr(92))}"
        if raw_path.startswith("/") and len(raw_path) >= 3 and raw_path[2] == ":":
            raw_path = raw_path[1:]
        return raw_path.replace("/", "\\")
    return raw_path


def _resolve_fast_cwd(tool_name: str, args: dict[str, Any], sess: dict[str, Any] | None) -> str | None:
    """Resolve safe workspace cwd: explicit arg -> MCP roots/list -> session cwd -> all-absolute inference."""
    raw_cwd = args.get("cwd")
    if raw_cwd is not None and not isinstance(raw_cwd, str):
        raise ValueError(f"'cwd' must be a string path (received {type(raw_cwd).__name__}).")
    trimmed = (raw_cwd or "").strip()
    default_root = _SERVER_STATE.get("default_cwd") or (sess.get("cwd") if sess else None)

    if trimmed:
        if is_explicit_absolute_or_home_path(trimmed):
            return os.path.expanduser(trimmed)
        if default_root:
            return str((Path(default_root) / trimmed).resolve())
        plugin_dir = detect_plugin_install_dir(os.getcwd(), PLUGIN_ROOT)
        if plugin_dir:
            raise ValueError(
                f"'cwd' must be an absolute workspace path because MCP server started inside plugin directory ({plugin_dir})."
            )
        non_ws = detect_non_workspace_cwd(os.getcwd())
        if non_ws:
            raise ValueError(
                f"'cwd' must be an absolute workspace path because MCP server started in {non_ws['place']} ({non_ws['dir']})."
            )
        return str(Path(trimmed).resolve())

    if default_root:
        return str(default_root)

    plugin_dir = detect_plugin_install_dir(os.getcwd(), PLUGIN_ROOT)
    non_ws = detect_non_workspace_cwd(os.getcwd())
    if plugin_dir or non_ws:
        inferred = infer_cwd_from_all_absolute_tool_args(tool_name, args)
        if inferred:
            return inferred
        where = f"the plugin directory ({plugin_dir})" if plugin_dir else f"{non_ws['place']} ({non_ws['dir']})"  # type: ignore[index]
        raise ValueError(
            f"'cwd' is required because this host did not report workspace roots via MCP roots/list and the server started in {where}. Pass the active workspace root explicitly in 'cwd'."
        )
    return None


def _get_effective_tools_spec() -> list[dict[str, Any]]:
    allowed = _SERVER_STATE.get("allowed_tools")
    compat = _SERVER_STATE.get("host_compat") or resolve_host_compat()
    schema_mode = _SERVER_STATE.get("schema_compat") or "standard"
    prefer_str_edits = compat.get("edits_format") == "string"
    out: list[dict[str, Any]] = []
    for spec in TOOLS_SPEC:
        if allowed is not None and spec["name"] not in allowed:
            continue
        item = json.loads(json.dumps(spec))
        if item["name"] == "apply_edits" and prefer_str_edits:
            item["inputSchema"]["properties"]["edits"] = {
                "type": "string",
                "description": 'JSON array string (1-50 files): [{"path","hunks"?:[{"target","replacement","startLine"?,"endLine"?,"replaceAll"?}],"create"?,"overwrite"?}].',
            }
        if schema_mode == "minimal":
            item["inputSchema"] = sanitize_schema_to_minimal_subset(item["inputSchema"])
        out.append(item)
    return out


def dispatch_request(store: ACPStore, msg: dict[str, Any]) -> dict[str, Any] | None:
    req_id = msg.get("id")
    method = msg.get("method", "")
    params = msg.get("params") or {}

    if method == "initialize":
        client_ver = params.get("protocolVersion")
        ver = client_ver if client_ver in SUPPORTED_PROTOCOL_VERSIONS else SUPPORTED_PROTOCOL_VERSIONS[-1]
        caps = params.get("capabilities") or {}
        _SERVER_STATE["client_supports_roots"] = isinstance(caps, dict) and "roots" in caps
        _SERVER_STATE["host_compat"] = resolve_host_compat(client_info=params.get("clientInfo"))
        return _success(
            req_id,
            {
                "protocolVersion": ver,
                "capabilities": {
                    "tools": {"listChanged": False},
                    "resources": {"subscribe": False, "listChanged": False},
                },
                "serverInfo": {"name": "billion-context-acp", "version": PLUGIN_VERSION},
            },
        )
    if method == "notifications/roots/list_changed":
        _SERVER_STATE["roots_fetched"] = False
        return None
    if method.startswith("notifications/"):
        return None
    if method == "ping":
        return _success(req_id, {})
    if method == "resources/list":
        return _success(
            req_id,
            {
                "resources": [
                    {
                        "uri": APP_URI,
                        "name": "Billion Context Studio",
                        "description": f"Billion Context Studio V{PLUGIN_VERSION.split('.')[0]} Plugin Dashboard (上下文窗口 · 缓存续温 · 崩溃抢救 · 记忆树 · 护栏配置).",
                        "mimeType": UI_MIME_TYPE,
                        "_meta": {"ui": {"prefersBorder": False}},
                    }
                ]
            },
        )
    if method == "resources/read":
        uri = params.get("uri", "")
        if uri not in (APP_URI, "ui://billion-context/context-estimator.html"):
            return _error(req_id, -32602, f"Unknown resource URI: {uri}")
        try:
            html = _read_ui_html()
        except Exception as exc:
            return _error(req_id, -32603, str(exc))
        return _success(
            req_id,
            {
                "contents": [
                    {
                        "uri": uri,
                        "mimeType": UI_MIME_TYPE,
                        "text": html,
                        "_meta": {"ui": {"prefersBorder": False}},
                    }
                ]
            },
        )
    if method == "tools/list":
        return _success(req_id, {"tools": _get_effective_tools_spec()})
    if method == "tools/call":
        tool_name = params.get("name", "")
        allowed = _SERVER_STATE.get("allowed_tools")
        if allowed is not None and tool_name not in allowed:
            return _error(req_id, -32602, f"Tool '{tool_name}' is not enabled in current --tools filter.")
        tool_args = dict(params.get("arguments") or {})
        # Extract host-injected conversation ID from _meta if caller didn't pass one
        if not tool_args.get("conversation_id"):
            meta = params.get("_meta")
            if isinstance(meta, dict):
                for key in ("conversationId", "conversation_id", "cascadeId", "sessionId"):
                    val = meta.get(key)
                    if isinstance(val, str) and val.strip():
                        tool_args["conversation_id"] = val.strip()
                        break
                if not tool_args.get("conversation_id"):
                    for mk, mv in meta.items():
                        if isinstance(mv, dict):
                            for key in ("conversationId", "conversation_id", "cascadeId"):
                                val = mv.get(key)
                                if isinstance(val, str) and val.strip():
                                    tool_args["conversation_id"] = val.strip()
                                    break
                            if tool_args.get("conversation_id"):
                                break
        try:
            return _success(req_id, _handle_tool_call(store, tool_name, tool_args))
        except Exception as exc:
            return _success(
                req_id,
                {
                    "content": [{"type": "text", "text": f"ACP tool error ({tool_name}): {exc}"}],
                    "isError": True,
                },
            )
    if req_id is not None:
        return _error(req_id, -32601, f"Method not found: {method}")
    return None


def _maybe_request_roots_sync(stdin_stream: Any, msg: dict[str, Any], buffered_msgs: list[dict[str, Any]]) -> None:
    """When host declares `roots` capability and a fast tool omits/relativizes cwd, query `roots/list`."""
    if not _SERVER_STATE.get("client_supports_roots") or _SERVER_STATE.get("roots_fetched"):
        return
    if msg.get("method") != "tools/call":
        return
    params = msg.get("params") or {}
    tname = params.get("name", "")
    if tname not in ("batch_search", "apply_edits", "read_slices", "quick_outline", "run_checks"):
        return
    targs = params.get("arguments") or {}
    raw_cwd = targs.get("cwd")
    if isinstance(raw_cwd, str) and is_explicit_absolute_or_home_path(raw_cwd):
        return
    _SERVER_STATE["roots_fetched"] = True
    rid = _SERVER_STATE["next_server_req_id"]
    _SERVER_STATE["next_server_req_id"] = rid + 1
    _write_message({"jsonrpc": "2.0", "id": rid, "method": "roots/list", "params": {}})
    # Read responses until we get our roots/list reply (buffering any interleaved client requests)
    for _ in range(16):
        raw_line = stdin_stream.readline()
        if not raw_line:
            break
        line = raw_line.decode("utf-8", errors="replace").strip()
        if not line:
            continue
        try:
            reply = json.loads(line)
        except json.JSONDecodeError:
            continue
        if reply.get("id") == rid and ("result" in reply or "error" in reply):
            roots = (reply.get("result") or {}).get("roots") or []
            for r in roots:
                if isinstance(r, dict) and isinstance(r.get("uri"), str):
                    p = _file_uri_to_path(r["uri"])
                    if p and Path(p).is_dir():
                        _SERVER_STATE["default_cwd"] = p
                        return
            return
        buffered_msgs.append(reply)


def _start_watchdog_fallback_thread(
    store: ACPStore,
    *,
    interval_sec: float = 20.0,
    initial_delay_sec: float = 2.0,
    stale_sec: float = 45.0,
) -> tuple[Any, Any] | None:
    """Keep background Watchdog alive via always-on MCP server when UI Sidecar pane wasn't opened.

    Uses a per-`data_dir` OS non-blocking lock (`.watchdog_fallback.lock`) so at most ONE
    MCP server process acts as leader for a given `data_dir`, and yields immediately whenever
    the primary `sidecar:watchdog` heartbeat is fresh (`< stale_sec`).
    """
    if os.environ.get("BILLION_CONTEXT_DISABLE_MCP_WATCHDOG") == "1":
        return None
    import threading
    from core.guard_engine import acquire_nonblocking_file_lock, release_nonblocking_file_lock

    stop_event = threading.Event()
    lock_path = Path(store.data_dir) / ".watchdog_fallback.lock"
    proc_lock = threading.Lock()
    lock_holder: dict[str, Any] = {"fh": None}

    def _loop() -> None:
        try:
            if stop_event.wait(max(0.1, initial_delay_sec)):
                return
            while not stop_event.is_set():
                try:
                    with proc_lock:
                        if lock_holder["fh"] is None:
                            lock_holder["fh"] = acquire_nonblocking_file_lock(lock_path)
                        fh = lock_holder["fh"]
                    if fh is not None:
                        store.get_guard().run_watchdog_fallback_tick(
                            stale_sec=stale_sec,
                            worker_id="mcp:watchdog",
                        )
                except Exception:
                    pass
                stop_event.wait(max(5.0, interval_sec))
        finally:
            with proc_lock:
                release_nonblocking_file_lock(lock_holder.get("fh"))
                lock_holder["fh"] = None

    thread = threading.Thread(target=_loop, name="acp-watchdog-fallback", daemon=True)
    thread.start()
    return stop_event, thread


def main(argv: list[str] | None = None) -> None:
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    # Direct CLI passthrough mode (`--cli <search|outline|slice|edit|check> ...`) for Subagents & Swarm workers
    if "--cli" in raw_argv:
        idx = raw_argv.index("--cli")
        from core.agy_cli import run_agy_fast_cli

        rc = run_agy_fast_cli(raw_argv[idx + 1 :])
        raise SystemExit(rc)

    parser = argparse.ArgumentParser(description=f"Billion-Context V{PLUGIN_VERSION.split('.')[0]} MCP Stdio Server")
    parser.add_argument("--data-dir", default=None, help="Persistent ACP data directory")
    parser.add_argument("--tools", default=None, help="Comma-separated subset of MCP tools to expose")
    parser.add_argument("--schema-compat", choices=["standard", "minimal"], default=None, help="JSON Schema compatibility profile")
    args, _ = parser.parse_known_args(raw_argv)

    all_names = {t["name"] for t in TOOLS_SPEC}
    raw_tools = args.tools or os.environ.get("BILLION_CONTEXT_TOOLS") or os.environ.get("AGY_FAST_TOOLS")
    if raw_tools and raw_tools.strip():
        _SERVER_STATE["allowed_tools"] = parse_tool_filter(raw_tools.strip(), all_names, "--tools")
    else:
        _SERVER_STATE["allowed_tools"] = None

    if args.schema_compat:
        _SERVER_STATE["schema_compat"] = args.schema_compat
    else:
        _SERVER_STATE["schema_compat"] = parse_schema_compat_mode(os.environ.get("AGY_FAST_SCHEMA_COMPAT")) or "standard"

    store = ACPStore(data_dir=args.data_dir)
    wd_handle = _start_watchdog_fallback_thread(store)
    stdin_stream = sys.stdin.buffer
    buffered: list[dict[str, Any]] = []

    try:
        while True:
            if buffered:
                msg = buffered.pop(0)
            else:
                raw_line = stdin_stream.readline()
                if not raw_line:
                    break
                line = raw_line.decode("utf-8", errors="replace").strip()
                if not line:
                    continue
                try:
                    msg = json.loads(line)
                except json.JSONDecodeError as exc:
                    _write_message(_error(None, -32700, f"Parse error: {exc}"))
                    continue
            _maybe_request_roots_sync(stdin_stream, msg, buffered)
            resp = dispatch_request(store, msg)
            if resp is not None:
                _write_message(resp)
    finally:
        if wd_handle is not None:
            stop_ev, wd_thread = wd_handle
            stop_ev.set()
            wd_thread.join(timeout=1.5)


if __name__ == "__main__":
    main()

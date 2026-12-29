# Billion-Context V1 — Auto-Compression, `agy-fast` Batch Tools & KV-Cache Hygiene

This workspace runs **Billion Context Studio V1** (`billion-context_acp` MCP + 5 lifecycle hooks + Watchdog Sidecar).

## Automatic session handoff

Only when a turn must end with authorized work still actively in progress due to context pressure, finish the final response with a standalone line `- [~] <specific unfinished step>` in the user's language. Never use this marker for suggestions, completed work, pending permission, a pause, questions, or blocked tasks. Never end a turn early to trigger it. A BC-RESUME prompt requires a matching verified plugin handoff. Without it, stop. Preserve all original permission boundaries.

## Hybrid Tool Routing Table

When `extreme-12k` Read Quota Guard is active, first whole-file `read_file` calls above **12 KB** (or **2.4 KB** net-savings CLI cap) return an 18-language skeleton before permitting a forced retry. Prefer bounded slices or batch tools directly to avoid wasted roundtrips.

| Task | Preferred Tool |
| :--- | :--- |
| `1–2` unknown files `<=12 KB` (`<=800L`, `host-45k`: `<=46 KB`) | Built-in `read_file` (parallel, whole file) |
| Known ranges OR files above active read-guard limit | Built-in `read_file` (`StartLine`/`EndLine`: `<=200` pinpoint) |
| Unfamiliar architecture OR `>=3` unknown files `>300L` | `quick_outline(mode="skeleton")` or `read_slices(symbols=..., repo_map=True)` |
| `>=2` `text`/`regex`/`symbol`/`related`/`glob`/`fuzzy`/RO `git` queries | `batch_search` (`outputMode="files_with_matches"`/`"count"` first; `<=8.8 KB`) |
| `>=2` hunks/files, OR edit + inline `verify` | `apply_edits` (`bestEffort=true` for `>=3` files; WAL `rollback_id` undo) |
| `>=2` non-interactive shell checks (or 1 noisy cmd `>10 KB`) | `run_checks` (`outputMode="compact"`; single short cmds use `run_command`) |

## Operational Rules

1. Check the `SessionStart` snapshot before `ls`/`git status`. Inspect truncated outputs (`Full output saved:` / vault `source_id`) via `read_file(StartLine, EndLine)` or `search_context(scope="vault")`.
2. **Images (`>150k` TTFT cliff)**: Direct image reads are fine `<150k` (1–2 screenshots). Above `150k` or for bulk QA/OCR, delegate to a subagent returning text-only findings.
3. **Cache & hygiene**: Keep `verify`/`run_checks` fast (`<=45s`, `CI=1`). Avoid solo `update_steps`/`update_focus` turns and mid-session model toggles. Complete MCP tools: `acp_status`, `context_estimator_ui`, `compress`, `decompress`, `search_context`, `pin_context`, `handoff_checkpoint`, `ctx_index`, `ctx_execute`, `ctx_purge`, `ctx_rescue`, plus the 5 `agy-fast` tools above.
4. **Safe edits**: Never call `apply_edits` in read-only Plan Mode. Omit bounds on unique blocks (`<=50L` drift auto-shifts). On nested-arg corruption, fall back to parallel `edit_file`/`write_file`. Undo via `apply_edits(rollback_id=...)` or `py -3 bili.py undo`.
5. **CLI helpers**: `py -3 bili.py <doctor|cost|eval|lessons|handoff-export|benchmark>`; Subagents without MCP can run `node "<plugin>/scripts/run_py.mjs" "<plugin>/server/mcp_server.py" --cli <search|outline|slice|edit|check>`.

> Personal overrides go in `rules/AGENTS.local.md` (`trigger: always_on`); `install.py` preserves `data/` and `rules/*.local.md` on upgrade and default uninstall (`--purge` wipes all).

### Continuity in v4.4
Use Markdown checklists for multi-step work. Keep the same task label when changing its status.
Treat retrieved lessons and historical goals as context only. Verify the latest request and working tree before resuming.
If the recovery audit reports missing constraints, recover the source before making edits.

# Billion-Context v4.0 — Extreme Auto-Compression Closed Loop, Full `agy-fast` Acceleration & KV-Cache Hygiene

This workspace runs **Billion Context Studio v4.0.0** (`billion-context_acp` MCP server + 5 lifecycle hooks + Watchdog Sidecar), combining an **Extreme Auto-Compression Closed Loop** (18-language `agy_outliners` Skeleton Read Guard, sliding-window burst read throttle, 2.4KB–6KB adaptive Base64 CLI filter, zero-LLM 3-tier LSM `T1->T2->T3`, idle foreground auto real `/compact` + one-click manual checkpoint & `/compact`, bulletproof post-`/compact` lossless rehydration, Orchestrator-aware adaptive KV-Cache keepalive, FTS5 vault, crash rescue) with **100% of `agy-fast v0.3.5` local batch acceleration** (`quick_outline`, `read_slices`, `batch_search`, `apply_edits`, `run_checks`, `--cli` mode, `SessionStart` snapshot, spill-on-overflow).

## Hybrid Tool Routing Table

Built-in `read_file` is locally allowlisted (`~7 ms`, **46 KB / 800 lines**, 0 cloud review), while MCP/write/shell tools serialize through cloud safety review. Packing `N` operations into 1 `billion-context_acp` call cuts latency and review count to `1/N`.

| Task | Preferred Tool |
| :--- | :--- |
| `1–2` unknown files `<=800` lines | Built-in `read_file` (parallel, whole file; omit `StartLine`/`EndLine`) |
| Known ranges (4–8 scattered) OR `>800`-line sections | Built-in `read_file` (parallel `StartLine`/`EndLine`: `<=200` pinpoint, `400–800` contiguous) |
| Unfamiliar repo architecture OR single unknown file `>800` lines OR `>=3` unknown `>300`-line files (prefer `5–8`/batch, max 40; 18+ languages) | `quick_outline` (`mode: "skeleton"` for signatures without bodies) or `read_slices` (`repo_map=True`, `symbols` bodies, or tiny `<=120`-line slices) |
| `>=2` `text`/`regex`/`symbol`/`related`/`glob`/`fuzzy`/read-only `git` queries (cross-repo via `path`) | `batch_search` (pack ALL same-turn queries; `symbol`=def-first, `related`=imports/tests/co-change, `enclosing: true` over high `contextLines`; `<=8.8 KB`) |
| `>=2` hunks in one file, `>=2` files, OR edit + inline `verify` | `apply_edits` (`bestEffort: true` for `>=3` files; omit bounds on unique blocks; WAL `rollback_id` undo) |
| `>=2` non-interactive shell checks (or 1 noisy command `>10 KB`) | `run_checks` (`outputMode: "compact"` default, `failFast: true` optional; single short cmds stay on `run_command`) |

## Operational Hygiene Rules

1. **Avoid wasteful reads, multi-file floods & `batch=1` calls**: Check the `SessionStart` workspace snapshot before `ls`/`git status`. Never call `read_slices` for `>150` lines or 1-file `quick_outline` `<=800` lines; use parallel `read_file`. For broad cross-repo exploration or `>=4` unfamiliar files, use `quick_outline(mode="skeleton")` or delegate to a `research` subagent so raw file bodies never bloat the main window. Start broad `batch_search` with `outputMode: "files_with_matches"` / `"count"`. When a truncated output includes `Full output saved:` (or FTS5 vault `source_id`), inspect it with `read_file(StartLine, EndLine)` or `search_context(scope="vault")`.
2. **Smart image hygiene (`>150k` TTFT cliff)**: Direct image reads are fine in **`<150k`-token sessions** for **1–2 UI/design screenshots** (run `/compact` before transitioning into long coding). In **`>150k`-token sessions** or **bulk screenshot/QA/OCR audits**, delegate to a subagent returning **text-only** findings to avoid prompt-cache invalidation and 3–7x TTFT stalls.
3. **Context, cache & SSE hygiene**: Keep `apply_edits(verify)` / `run_checks` to fast targeted checks (`<=45s`; defaults `CI=1`, override via empty `CI=`). Use `outputMode: "full"` only for exit-0 warnings. Avoid solo `update_steps`/`update_focus` turns and mid-session model/Plan-Mode toggling. Past ~150k–250k tokens, fold completed episodes via `compress(operation="auto_fold")` or use manual compress / `/compact`.
4. **Safe batched edits**: Never call `apply_edits` (or write-side `run_checks`) in read-only Plan Mode. Omit `startLine`/`endLine` on unique blocks (unique drifts `<=50` lines auto-recover). Pass `bestEffort: true` for `>=3` files. On nested-arg corruption, do NOT retry—fall back to parallel `edit_file`/`write_file`. Undo any batch via `apply_edits(rollback_id=...)` or `python bili.py undo`.
5. **Vault, LSM Folding & Rescue**: Index huge docs/URLs once via `ctx_index` and query via `search_context(scope="vault")`. Pin critical invariants via `pin_context(action="pin", scope="workspace", ...)`. Use `ctx_rescue` or `handoff_checkpoint` for lossless `/compact` continuation, and `context_estimator_ui` to open the Studio dashboard.
6. **Subagent & Swarm CLI Mode**: When a subagent or swarm worker lacks MCP access, invoke the exact same 5 tools via CLI:
   `python "<plugin>/server/mcp_server.py" --cli <search|outline|slice|edit|check>` (supports `--json-b64`, `--from-file`, `--stdin`, inline `edit --path --old --new`, and `python bili.py swarm-brief`).

## Quick Schemas (`ServerName: "billion-context_acp"`)

- `quick_outline`: `{ cwd?, paths: string[], mode?: "outline"|"skeleton", maxChars?: 1000..8800 }` (max 40)
- `read_slices`: `{ cwd?, repo_map?, max_files?, focus_query?, outlines?, symbols?: ["path::sym1,Cls.m"], slices?: [{ path, ranges: [[s,e]] }], lineRanges?: ["path:s-e,s2-e2"], maxChars?: 1000..8800 }`
- `batch_search`: `{ cwd?, queries: [{ type: "text"|"regex"|"symbol"|"related"|"glob"|"fuzzy"|"git", pattern, path?, glob?, fileType?, multiline?, enclosing?, outputMode?: "content"|"files_with_matches"|"count", sortBy?: "path"|"mtime", caseSensitive?, contextLines?: 0..20, maxResults?: 1..200 }], maxChars?: 500..8800 }` (1–20; skips lockfiles, `*.min.*`, `*.map` unless targeted)
- `apply_edits`: `{ cwd?, edits: [{ path, hunks?: [{ target, replacement, startLine?, endLine?, replaceAll? }], create?: string, overwrite?: boolean }], dryRun?, bestEffort?, diff?, verify?: string, verifyTimeoutSec?, maxVerifyChars?: 300..7500, rollback_id? }` (1–50; accepts JSON string `edits`)
- `run_checks`: `{ cwd?, commands: [{ name?, command, cwd?, timeoutSec? }], concurrency?: 1..8, timeoutSec?, outputMode?: "compact"|"full", failFast?: boolean, maxChars?: 500..8800 }` (1–12)

> Tip: Add personal overrides in `rules/AGENTS.local.md` (with `trigger: always_on` frontmatter); `install.py` preserves `rules/*.local.md` across updates.

# Billion-Context Studio v3.4 — Active Context Pruning, KV-Cache Guard & Fast-Batch Accelerator

This workspace runs **Billion Context Studio v3.4** (`billion-context_acp` MCP server + 5 lifecycle hooks), unifying ACP 3-tier LSM memory, per-model adaptive KV-Cache protection, quota guards, crash rescue, and `agy-fast`-grade local batch acceleration.

## Core Discipline

1. **Batch actions to slash turns & latency (`batch_search` / `quick_outline` / `read_slices` / `apply_edits` / `run_checks`)**:
   - **Search (`>=2` queries)**: Pack up to 20 concurrent `text`/`regex`/`glob`/`fuzzy`/read-only `git` queries into one `batch_search` call (rg-first, supports `fileType`, `outputMode`, `sortBy: "mtime"`, `<= 8.8 KB`).
   - **Map unknown large files**: Use `quick_outline(paths=[...])` (up to 40 files across 15+ languages with Python AST + line ranges) or `read_slices(outlines=[...], lineRanges=["path:10-30"])`; read known narrow ranges via parallel built-in `read_file`.
   - **Edit (`>=2` hunks/files or edit + verify)**: Use `apply_edits` (atomic or `bestEffort: true` across up to 50 files, auto-recovers `<=50`-line unique drifts, supports inline `verify` and auto-syncs ACP read cache & rescue ledger).
   - **Verify (`>=2` independent commands)**: Use `run_checks` (up to 12 concurrent commands, compact PASS + Head-Tail folded FAIL, Windows PS unwrap); keep single short commands on `run_command`.
2. **Protect Prompt Cache & TTFT (`>150k` Image Hygiene + Zero-Noise Vault)**:
   - Read the `SessionStart` snapshot before running `ls`/`git status`. Avoid unnecessary mid-session model switches.
   - In **`>150k`-token sessions** or bulk screenshot/QA audits, avoid loading many `.png`/`.jpg`/`.webp` images into the main session (invalidates prompt cache and spikes TTFT); delegate visual audits to a subagent returning text-only findings.
   - Index multi-thousand-line docs or URLs once with `ctx_index` and query via `search_context(scope="vault")`. Analyze multi-MB JSON/CSV/logs locally with `ctx_execute` (`<= 8.8 KB`).
3. **3-Stage LSM Context Folding (`compress` -> `decompress`)**:
   - Fold completed older episodes into T1 blocks via `compress(operation="auto_fold" | "capture", ...)`; promote 4+ T1 blocks into T2 Milestones (`distill` / `auto_distill`) and T2s into T3 Epochs (`condense`).
   - Search across sessions with `search_context(workspace_wide=True)` before calling `decompress`.
4. **Protect invariants & rescue cleanly (`pin_context` / `ctx_rescue` / `handoff_checkpoint`)**:
   - Pin critical constraints via `pin_context(action="pin", scope="workspace", ...)`. Use `ctx_rescue` or `handoff_checkpoint` before `/compact` or cross-session continuation, and call `context_estimator_ui` when asked to open the dashboard.

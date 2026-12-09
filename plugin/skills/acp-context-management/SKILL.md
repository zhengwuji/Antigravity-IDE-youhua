---
name: acp-context-management
description: >-
  Runbook for Billion-Context Studio v4.0: extreme auto-compression closed loop
  (18-lang skeleton read guard, burst cap, 2.4KB CLI cap, idle auto /compact),
  full agy-fast v0.3.5 batch tools (quick_outline, batch_search, read_slices,
  WAL apply_edits, run_checks, --cli), 3-tier LSM folding, KV-Cache keepalive,
  FTS5 vault, and crash rescue.
---

# Billion-Context Studio v4.0 Runbook

## 1. Full `agy-fast` Acceleration (`quick_outline`, `read_slices`, `batch_search`, `apply_edits`, `run_checks`)

- **`quick_outline`**: Flat `paths` (up to 40 files) across 18+ languages (`TS/JS/Vue/Svelte/Astro/HTML/CSS/Python/GDScript/Go/Rust/Java/Kotlin/C#/Swift/C++/Dart/Shell/MD/JSON/YAML/SQL/Dockerfile/Proto/GraphQL/Terraform`), supporting `mode="outline"` or signatures-only `mode="skeleton"`.
- **`read_slices`**: Combines PageRank `repo_map=True` (`focus_query`), `outlines` (<=40), direct symbol bodies (`symbols: ["path::sym1,Cls.m"]`), and targeted `slices` / `lineRanges: ["path:10-40"]` within `<= 8.8 KB`.
- **`batch_search`**: Up to 20 concurrent queries across all 7 types (`text`, `regex`, `symbol` def-first, `related` imports/tests/co-change, `glob` with `sortBy=mtime`, `fuzzy`, and 16 read-only `git` subcommands), supporting `path`, `fileType`, `multiline`, `enclosing=True`, `outputMode`, `contextLines<=20`, default lockfile/min/map exclusions, and automatic spill + FTS5 vault archiving.
- **`apply_edits`**: Up to 50 files atomic or `bestEffort=True`, `create` XOR `hunks` + `overwrite`, `startLine`/`endLine` with unique `<=50`-line drift auto-recovery, `diff=True` (`+-2` lines), JSON-string `edits` compat, inline `verify` (`CI=1`, error hydration, spill), plus WAL `rollback_id` (`python bili.py undo`).
- **`run_checks`**: Up to 12 concurrent commands (`concurrency 1..8`, shared `150s` budget, `CI=1`, `failFast=True`), compact 1-line pass summaries + exit-0 signals, head-tail failure folding, crash signal/NTSTATUS labels, automatic source error hydration, and spill files.
- **Direct CLI & Maintenance**: Use `python bili.py cli <search|outline|slice|edit|check>` (or `mcp_server.py --cli`), `bili.py swarm-brief`, `bili.py mcp-config`, `bili.py config`, `bili.py doctor --json`, and `bili.py benchmark --split-usage --surfaces`.

## 2. Large Log & Document Vault (`ctx_index`, `ctx_execute`, `ctx_purge`)

- **`ctx_index`**: Chunk long Markdown/log files or public URLs into SQLite FTS5, then query via `search_context(query=..., scope="vault")`.
- **`ctx_execute`**: Run a short `python` or `powershell` filter script over multi-MB JSON/CSVs/logs returning `<= 8.8 KB` summaries.

## 3. 3-Tier LSM Memory Folding (`acp_status`, `compress`, `decompress`, `pin_context`)

- Check `acp_status` for real context window occupancy, adaptive KV-Cache TTL countdown, and `unfolded_compressible_ranges`.
- Fold completed episodes via zero-LLM `compress(operation="auto_fold", ...)` or semantic `operation="capture"`, promote via `auto_distill` / `distill` / `condense`, and restore losslessly via `decompress`.

## 4. Session Rescue & Studio Dashboard (`ctx_rescue`, `handoff_checkpoint`, `context_estimator_ui`)

- Call `ctx_rescue` to generate a redacted **Crash/Stall Session Rescue Brief**, use one-click **手动压缩** in the Studio dashboard to checkpoint + auto-dispatch `/compact`, or call `context_estimator_ui` to open the Linear Dual-Theme console.

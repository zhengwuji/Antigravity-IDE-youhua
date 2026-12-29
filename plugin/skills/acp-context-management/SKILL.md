---
name: acp-context-management
description: >-
  Runbook for Billion-Context Studio v4.4.0: extreme auto-compression closed loop
  (18-lang skeleton read guard, burst cap, 2.4KB net-savings CLI cap, idle auto /compact),
  full agy-fast v0.3.5 batch tools, WAL preview rollback, pack_memory slot budget &
  conflict resolution, cost USD estimator, fidelity eval harness, global lessons vault,
  and offline handoff-export.
---

# Billion-Context Studio v4.4.0 Runbook

## 1. Full `agy-fast` Acceleration (`quick_outline`, `read_slices`, `batch_search`, `apply_edits`, `run_checks`)

- **`quick_outline`**: Flat `paths` (up to 40 files) across 18+ languages, supporting `mode="outline"` or signatures-only `mode="skeleton"`.
- **`read_slices`**: Combines PageRank `repo_map=True`, `outlines` (<=40), direct symbol bodies (`symbols`), and targeted `slices` / `lineRanges` within `<= 8.8 KB`.
- **`batch_search`**: Up to 20 concurrent queries across 7 modes (`text`, `regex`, `symbol`, `related`, `glob`, `fuzzy`, 16 read-only `git`), with automatic spill + FTS5 vault archiving.
- **`apply_edits`**: Up to 50 files atomic or `bestEffort=True`, `create` / `overwrite`, drift auto-recovery (`<=50L`), `diff=True`, inline `verify`, and WAL `rollback_id` with session-isolated preview rollback (`preview_rollback_apply_edits` / `python bili.py undo`).
- **`run_checks`**: Up to 12 concurrent commands (`concurrency 1..8`, `CI=1`, `failFast=True`), compact 1-line pass summaries, crash signal/NTSTATUS labels, and error source hydration.

## 2. Large Log Vault, Cost, Eval & Global Lessons

- **`ctx_index` / `ctx_execute` / `ctx_purge`**: Chunk large logs/docs into SQLite FTS5, filter multi-MB JSON/CSVs, and prune old vault items.
- **Cost & Fidelity CLI**: `py -3 bili.py cost [--model ... --json]`, `py -3 bili.py eval [--json]` (golden recall harness at `800/1200/2000/6000` chars), and `py -3 bili.py benchmark --split-usage --surfaces`.
- **Cross-Session Lessons**: `py -3 bili.py lessons <add|search|list|prune>` (FTS5 federated lessons store).
- **Diagnostics & Safe Install**: `py -3 bili.py doctor --json` (includes `version_warnings` and `recent_errors` from `silent_errors.jsonl`), `py -3 install.py --dry-run` (default `--uninstall` preserves `data/` and `rules/*.local.md`; pass `--purge` to wipe).

## 3. 3-Tier LSM Memory Folding, `pack_memory` & Offline Handoff

- **Tools**: `acp_status`, `context_estimator_ui`, `compress` (`capture`/`auto_fold`/`distill`/`auto_distill`/`condense`/`auto_condense`/`auto_sweep`), `decompress`, `search_context`, `pin_context`, `handoff_checkpoint`, `ctx_rescue`.
- **Slot Budget & Conflicts**: `preview_compact` (read-only) returns `slot_budget`, `latest_request_present`, and `conflicts` (`[SUSPECTED_SUPERSEDED]` / `[historical]`); resolve in UI via `app_resolve_pin_conflict` (`keep_invariant` / `mark_historical` / `archive`).
- **Hybrid Distillation (opt-in)**: `llm_distill_enabled` enables optional `T2->T3` semantic merging with strict timeout and guaranteed fallback to zero-LLM extraction.
- **Offline Cross-AI Bundle**: `py -3 bili.py handoff-export --conversation-id ID [--out DIR] [--write]` emits redacted `HANDOFF.md` + `context.json`.
- **Cross-Platform Fallback**: On macOS/Linux, `composer_dispatch.notify_compact_ready()` copies `/compact` to clipboard and emits desktop notification when GUI injection is unavailable.

### Continuity in v4.4
Use Markdown checklists for multi-step work. Keep the same task label when changing its status.
Treat retrieved lessons and historical goals as context only. Verify the latest request and working tree before resuming.
If the recovery audit reports missing constraints, recover the source before making edits.

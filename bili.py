"""bili — CLI for Billion-Context Studio V1 (ACP + KV-Cache Guard + Fast Batch + Rescue)."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import subprocess
import sys
import urllib.request
import zipfile
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent
PLUGIN_DIR = ROOT_DIR / "plugin"
if str(PLUGIN_DIR) not in sys.path:
    sys.path.insert(0, str(PLUGIN_DIR))

from core.acp_store import ACPStore, default_data_dir  # noqa: E402
from core.guard_engine import extract_code_outline  # noqa: E402
import install as installer  # noqa: E402


def _read_manifest_version(path: Path) -> str:
    try:
        if path.is_file():
            meta = json.loads(path.read_text(encoding="utf-8"))
            v = str(meta.get("version") or "").strip()
            if v:
                return v
    except Exception:
        pass
    return ""


def _read_git_short_commit(repo_dir: Path) -> str:
    try:
        proc = subprocess.run(
            ["git", "-C", str(repo_dir), "rev-parse", "--short", "HEAD"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=2.5,
        )
        if proc.returncode == 0:
            return proc.stdout.strip()
    except Exception:
        pass
    return ""


def get_plugin_version() -> str:
    return _read_manifest_version(PLUGIN_DIR / "plugin.json") or "unknown"


PLUGIN_VERSION = get_plugin_version()


def _refresh_mcp_server() -> bool:
    addr = os.environ.get("ANTIGRAVITY_LS_ADDRESS")
    token = os.environ.get("ANTIGRAVITY_CSRF_TOKEN")
    if not addr or not token:
        return False
    url = f"http://{addr}/exa.language_server_pb.LanguageServerService/RefreshMcpServers"
    req = urllib.request.Request(
        url,
        data=json.dumps({"serverName": "billion-context_acp"}).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "x-codeium-csrf-token": token,
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=4) as resp:
            return 200 <= resp.status < 300
    except Exception:
        return False


def cmd_status(store: ACPStore, args: argparse.Namespace) -> int:
    snap = store.get_estimator_snapshot(conversation_id=args.cid)
    st = store.get_status(conversation_id=args.cid, detail="full" if args.full else "compact")
    if args.json:
        st["kv_cache"] = snap["kv_cache"]
        st["guard"] = snap["guard"]
        print(json.dumps(st, indent=2, ensure_ascii=False))
        return 0
    if st.get("status") == "NO_SESSION":
        print("[bili] No active Antigravity session recorded yet.")
        return 0

    tel = st["telemetry"]
    lsm = st["lsm_memory"]
    kv = snap["kv_cache"]
    guard = snap["guard"]
    cfg = snap["settings"]
    win_lbl = tel.get("window_label", "512K")
    print(f"=== Billion-Context Studio V{PLUGIN_VERSION.split('.')[0]} ({st['conversation_id']}) ===")
    print(f"  Model             : {snap['estimator']['sample_model_display']} ({st.get('model_name')})")
    print(
        f"  Context ({win_lbl:<4})    : {tel['logical_working_tokens']:,} / {tel['effective_budget_tokens']:,} "
        f"({tel['pressure_percent']} -> {tel['pressure_level']}) | Physical: {tel['physical_prompt_tokens']:,}"
    )
    print(
        f"  KV-Cache & Speed  : {tel['cache_hit_percent']} hit | {kv['warmth']} ({kv['ttl_display']}) | "
        f"Saved ~${kv['estimated_cache_usd_saved']:.4f} | {snap['estimator']['request_speed_display']}"
    )
    print(
        f"  Quota Guards      : preset={cfg['read_preset']} | keepalive={cfg['keepalive_mode']} | "
        f"Combined Saved={guard['combined_saved_display']} tokens"
    )
    print(
        f"  Workspace Ledger  : {tel['workspace_cumulative_tokens']:,} cumulative tokens across "
        f"{tel['workspace_sessions_count']} session(s)"
    )
    tc = lsm["tier_counts"]
    print(f"  LSM Memory Tree   : T1={tc['T1']}  T2={tc['T2']}  T3={tc['T3']} | Pins={lsm['pins_count']}")
    return 0


def cmd_doctor(store: ACPStore, as_json: bool = True, workspace: str | None = None) -> int:
    import shutil
    from core.acp_store import candidate_app_data_dirs, default_app_data_dir
    from core.agy_compat import read_agy_config, resolve_host_compat
    from core.agy_snapshot import detect_oversized_workspace_rule_files
    from core.agy_utils import get_spill_stats
    from core.composer_dispatch import probe_composer_uia

    installed_dir = installer.TARGET_DIR
    ui_html = PLUGIN_DIR / "ui" / "dashboard.html"
    ws_dir = Path(workspace or os.getcwd())
    local_rules = sorted(
        p.name for p in (installed_dir / "rules").glob("*.local.md")
    ) if (installed_dir / "rules").is_dir() else []

    def _scan_brain(bdir: Path) -> tuple[int, int]:
        cnt, total_b = 0, 0
        if not bdir.is_dir():
            return 0, 0
        try:
            for idx, entry in enumerate(bdir.iterdir()):
                if idx >= 400:
                    break
                if entry.is_dir():
                    cnt += 1
                    tx = entry / ".system_generated" / "logs" / "transcript.jsonl"
                    if tx.is_file():
                        total_b += tx.stat().st_size
        except OSError:
            pass
        return cnt, total_b

    # Multi-surface joint health check (antigravity / antigravity-ide / antigravity-cli)
    home_gemini = Path.home() / ".gemini"
    active_app_dir = default_app_data_dir()
    surfaces_report: list[dict[str, object]] = []
    for sname in ("antigravity", "antigravity-ide", "antigravity-cli"):
        sdir = home_gemini / sname
        s_brain = sdir / "brain"
        s_pd = sdir / "plugin_data" / "billion-context"
        s_cnt, s_bytes = _scan_brain(s_brain)
        s_wd_active = False
        if (s_pd / "acp.db").is_file():
            try:
                s_store = ACPStore(data_dir=s_pd)
                s_wd_active = bool(s_store.get_guard().get_watchdog_health().get("watchdog_active"))
            except Exception:
                s_wd_active = False
        surfaces_report.append(
            {
                "surface": sname,
                "path": str(sdir),
                "exists": sdir.exists(),
                "is_primary": sdir == active_app_dir,
                "has_brain": s_brain.is_dir(),
                "has_plugin_data": s_pd.is_dir(),
                "sessions_scanned": s_cnt,
                "transcript_mb": round(s_bytes / (1024 * 1024), 2),
                "watchdog_active": s_wd_active,
            }
        )

    # Bounded read-only local storage health scan across active brain/
    brain_dir = active_app_dir / "brain"
    brain_sessions, brain_bytes = _scan_brain(brain_dir)
    guard = store.get_guard()
    agentapi_cmd = guard.resolve_agentapi_executable()

    source_version = _read_manifest_version(PLUGIN_DIR / "plugin.json")
    installed_version = _read_manifest_version(installed_dir / "plugin.json")
    sidecar_version = _read_manifest_version(PLUGIN_DIR / "sidecars" / "watchdog" / "package.json")
    installed_sidecar_version = _read_manifest_version(installed_dir / "sidecars" / "watchdog" / "package.json")
    source_commit = _read_git_short_commit(ROOT_DIR)
    version_warnings: list[str] = []
    if source_version and installed_version and source_version != installed_version:
        version_warnings.append(f"source({source_version}) != installed({installed_version})")
    if source_version and sidecar_version and source_version != sidecar_version:
        version_warnings.append(f"plugin({source_version}) != sidecar({sidecar_version})")
    if installed_dir.exists() and not installed_version:
        version_warnings.append("installed plugin.json missing or unreadable")
    if installed_sidecar_version and sidecar_version and installed_sidecar_version != sidecar_version:
        version_warnings.append(f"sidecar({sidecar_version}) != installed_sidecar({installed_sidecar_version})")

    checks = {
        "version": source_version or PLUGIN_VERSION,
        "source_version": source_version,
        "installed_version": installed_version,
        "sidecar_version": sidecar_version,
        "installed_sidecar_version": installed_sidecar_version,
        "source_commit": source_commit,
        "version_mismatch": bool(version_warnings),
        "version_warnings": version_warnings,
        "plugin_source_dir": str(PLUGIN_DIR),
        "plugin_installed": installed_dir.exists(),
        "installed_path": str(installed_dir),
        "data_dir": str(store.data_dir),
        "db_exists": store.db_path.exists(),
        "fts5_enabled": store._fts_available,
        "ui_bundle_exists": ui_html.exists(),
        "rg_available": bool(shutil.which("rg")),
        "rg_path": shutil.which("rg"),
        "agentapi_available": bool(agentapi_cmd),
        "composer_uia_probe": probe_composer_uia(),
        "spill_cache": get_spill_stats(),
        "agy_fast_config": read_agy_config(),
        "host_compat": resolve_host_compat(),
        "local_rule_overrides": local_rules,
        "oversized_workspace_rules": detect_oversized_workspace_rule_files(ws_dir),
        "surfaces": surfaces_report,
        "candidate_app_data_dirs": [str(p) for p in candidate_app_data_dirs()],
        "local_storage_health": {
            "brain_dir": str(brain_dir),
            "sessions_scanned": brain_sessions,
            "transcript_bytes": brain_bytes,
            "transcript_mb": round(brain_bytes / (1024 * 1024), 2),
        },
        "watchdog_health": guard.get_watchdog_health(),
        "recent_errors": (lambda _ej: _ej.read_recent_errors(data_dir=store.data_dir, limit=10))(__import__("core.error_journal", fromlist=["read_recent_errors"])),
        "settings": guard.get_settings(),
    }
    print(json.dumps(checks, indent=2, ensure_ascii=False))
    return 0


def cmd_audit(store: ACPStore, args: argparse.Namespace) -> int:
    report = store.get_guard().audit_prefix_and_skills(
        workspace_dir=args.workspace or os.getcwd(),
        conversation_id=getattr(args, "cid", None),
    )
    if args.json:
        print(json.dumps(report, indent=2, ensure_ascii=False))
        return 0
    print("=== Billion-Context Turn-0 Prefix & Skills Audit ===")
    print(
        f"  MCP Server       : {report['mcp_server']} ({report['tool_count']} tools, sha256={report['mcp_sha256']})"
    )
    print(
        f"  MCP Turn-0 Budget: ~{report['mcp_turn0_tokens']:,} tokens "
        f"(minimal schema: ~{report.get('mcp_minimal_tokens', report['mcp_turn0_tokens']):,} tok)"
    )
    print(
        f"  External MCPs    : {report.get('external_mcp_count', 0)} enabled server(s)"
        + (
            " [" + ", ".join(f"{s['source']}:{s['server']}" for s in report.get("external_mcp_servers", [])[:6]) + "]"
            if report.get("external_mcp_servers")
            else ""
        )
    )
    print(f"  Always-On Rules  : {report.get('rules_scanned', 0)} file(s) (~{report.get('rules_tokens', 0):,} tokens)")
    print(f"  Skills Scanned   : {report['skills_scanned']} skills (~{report['skills_frontmatter_tokens']:,} frontmatter tokens)")
    print(f"  Known Plugin Tax : ~{report['total_turn0_overhead_tokens']:,} tokens")
    if report.get("measured_turn0_tokens", 0) > 0:
        print(
            f"  Measured Turn-0  : {report['measured_turn0_tokens']:,} tokens "
            f"(model={report.get('measured_turn0_model') or 'auto'}, "
            f"est. host built-in + ext MCPs ~{report.get('estimated_host_builtin_tokens', 0):,} tok)"
        )
    for w in report.get("bloat_warnings") or []:
        print(f"  [!] {w}")
    for sk in report["skills"][:8]:
        flag = " [BLOATED >120]" if sk["bloated_frontmatter"] else ""
        print(f"    - {sk['name']}: {sk['frontmatter_tokens']} tok / {sk['total_lines']} lines{flag}")
    return 0


def cmd_kv_audit(store: ACPStore, args: argparse.Namespace) -> int:
    report = store.get_guard().build_kv_quota_audit(
        conversation_id=getattr(args, "cid", None),
        limit=int(getattr(args, "limit", 12) or 12),
    )
    if args.json:
        print(json.dumps(report, indent=2, ensure_ascii=False))
        return 0
    hd = report.get("host_daemon") or {}
    t0 = report.get("turn0_prefix_audit") or {}
    print("=== Billion-Context KV-Cache Collapse & Quota Audit ===")
    print(
        f"  Host Client      : lsVersion={hd.get('primary_ls_version') or 'unknown'} "
        f"(hubs={hd.get('hub_count', 0)}, versions={','.join(hd.get('ls_versions') or []) or 'n/a'})"
    )
    print(f"  Sessions Scanned : {report.get('sessions_scanned', 0)}")
    print(
        f"  Mid-Turn Drops   : {report.get('total_mid_turn_collapses', 0)} collapse(s) "
        f"(pure same-model no-sys/no-err={report.get('total_pure_collapses', 0)})"
    )
    print(
        f"  Uncached Re-Bill : ~{report.get('total_wasted_uncached_tokens', 0):,} tokens "
        f"(~${report.get('total_wasted_uncached_usd_est', 0.0):.4f})"
    )
    print(f"  ERROR_MESSAGE    : {report.get('total_error_events', 0)} event(s)")
    if t0.get("measured_turn0_tokens", 0) > 0:
        print(
            f"  Turn-0 Baseline  : {t0['measured_turn0_tokens']:,} cold tokens "
            f"(host+ext ~{t0.get('estimated_host_builtin_tokens', 0):,}, rules ~{t0.get('rules_tokens', 0):,}, "
            f"skills ~{t0.get('skills_frontmatter_tokens', 0):,}, acp ~{t0.get('mcp_turn0_tokens', 0):,})"
        )
    if report.get("sample_collapses"):
        print("  Sample Collapse Traces:")
        for ev in report["sample_collapses"][:8]:
            print(
                f"    - [{ev.get('conversation_id')}] step {ev.get('prev_step_index')}->{ev.get('step_index')} "
                f"({ev.get('model')}, gap={ev.get('gap_sec')}s): "
                f"uncached={ev.get('uncached_tokens'):,} tok (pure={ev.get('pure_no_sys_no_err')}, err={ev.get('had_error_before')})"
            )
    for rec in report.get("recommendations") or []:
        print(f"  [>] {rec}")
    return 0


def cmd_pack() -> int:
    ver = get_plugin_version()
    dist = ROOT_DIR / "dist"
    dist.mkdir(exist_ok=True)
    for old in dist.glob("billion-context-*-v*.zip"):
        try:
            old.unlink()
        except OSError:
            pass
    plug_zip = dist / f"billion-context-plugin-v{ver}.zip"
    src_zip = dist / f"billion-context-studio-v{ver}-source.zip"
    skip = {"__pycache__", ".pytest_cache", ".git", "dist", "node_modules"}

    with zipfile.ZipFile(plug_zip, "w", zipfile.ZIP_DEFLATED) as zf:
        for p in sorted(PLUGIN_DIR.rglob("*")):
            if p.is_file() and not any(part in skip for part in p.parts) and not p.name.endswith(".pyc"):
                zf.write(p, Path("billion-context") / p.relative_to(PLUGIN_DIR))

    source_roots = ("plugin", "tests", "bili.py", "bili.cmd", "install.py", "bump_version.py", "AGENTS.md", "README.md", "CHANGELOG.md", "DESIGN.md", "LICENSE")
    with zipfile.ZipFile(src_zip, "w", zipfile.ZIP_DEFLATED) as zf:
        for name in source_roots:
            entry = ROOT_DIR / name
            if not entry.exists():
                continue
            if entry.is_file():
                zf.write(entry, Path(f"billion-context-studio-v{ver}") / entry.relative_to(ROOT_DIR))
            elif entry.is_dir():
                for p in sorted(entry.rglob("*")):
                    if p.is_file() and not any(part in skip for part in p.parts) and not p.name.endswith(".pyc"):
                        zf.write(p, Path(f"billion-context-studio-v{ver}") / p.relative_to(ROOT_DIR))

    sums = [f"{hashlib.sha256(f.read_bytes()).hexdigest()}  {f.name}" for f in (plug_zip, src_zip)]
    (dist / "SHA256SUMS.txt").write_text("\n".join(sums) + "\n", encoding="utf-8")
    print(f"[bili] Packaged v{ver}:")
    print(f"  Plugin : {plug_zip} ({plug_zip.stat().st_size:,} bytes)")
    print(f"  Source : {src_zip} ({src_zip.stat().st_size:,} bytes)")
    return 0


def cmd_benchmark(store: ACPStore, args: argparse.Namespace) -> int:
    """Streaming offline benchmark across local Antigravity transcripts (agy-fast v0.3.5 engine)."""
    from core.agy_benchmark import (
        aggregate_sessions,
        format_benchmark_markdown,
        run_benchmark_analysis,
        stream_analyze_transcript,
    )

    if getattr(args, "before", None) and getattr(args, "after", None):
        b_row = stream_analyze_transcript(Path(args.before))
        a_row = stream_analyze_transcript(Path(args.after))
        b_agg = aggregate_sessions([] if b_row.get("skipped") else [b_row])
        a_agg = aggregate_sessions([] if a_row.get("skipped") else [a_row])
        cmp_obj = {"before": b_agg, "after": a_agg}
        if args.json:
            print(json.dumps(cmp_obj, indent=2, ensure_ascii=False))
        else:
            print(f"=== Benchmark Compare (Before vs After) ===")
            print(f"  Before : turns={b_agg['turns']} | ops={b_agg['logical_ops']} | turns/10-ops={b_agg['turns_per_10_ops']} | eq/op={b_agg['weighted_eq_per_op']:,} | cache={b_agg['avg_cache_hit_pct']}%")
            print(f"  After  : turns={a_agg['turns']} | ops={a_agg['logical_ops']} | turns/10-ops={a_agg['turns_per_10_ops']} | eq/op={a_agg['weighted_eq_per_op']:,} | cache={a_agg['avg_cache_hit_pct']}%")
        return 0

    limit = max(1, min(200, int(getattr(args, "recent", None) or args.limit or 25)))
    report = run_benchmark_analysis(
        store,
        limit=limit,
        since=getattr(args, "since", None),
        until=getattr(args, "until", None),
        days=getattr(args, "days", None),
        split_usage=bool(getattr(args, "split_usage", False)),
    )
    if args.json:
        print(json.dumps(report, indent=2, ensure_ascii=False))
        return 0
    print(format_benchmark_markdown(report, PLUGIN_VERSION))
    if getattr(args, "surfaces", False):
        print("Surface Split (Desktop vs CLI vs IDE):")
        for surf, m in report["by_surface"].items():
            if m["sessions"] > 0:
                print(f"  - {surf:<8}: sessions={m['sessions']} | turns/10-ops={m['turns_per_10_ops']} | cache={m['avg_cache_hit_pct']}% | tps={m['effective_tps']}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="bili", description=f"Billion-Context Studio V{PLUGIN_VERSION.split('.')[0]} CLI")
    p.add_argument("--data-dir", default=None, help="Override ACP SQLite data directory")
    sub = p.add_subparsers(dest="cmd", required=True)

    sp_st = sub.add_parser("status", help="Show 512K context, KV-cache warmth, guard savings, & LSM status")
    sp_st.add_argument("--cid", default=None)
    sp_st.add_argument("--full", action="store_true")
    sp_st.add_argument("--json", action="store_true")

    sp_bl = sub.add_parser("blocks", help="List active T1/T2/T3 LSM memory blocks")
    sp_bl.add_argument("--cid", default=None)

    sp_se = sub.add_parser("search", help="Unified search across pins, LSM blocks, FTS5 vault, & transcripts")
    sp_se.add_argument("query")
    sp_se.add_argument("--cid", default=None)
    sp_se.add_argument("--scope", choices=["all", "blocks", "transcript", "pins", "vault"], default="all")
    sp_se.add_argument("--limit", type=int, default=10)

    sp_de = sub.add_parser("decompress", help="Decompress a block_id or range_ref")
    sp_de.add_argument("target")
    sp_de.add_argument("--cid", default=None)
    sp_de.add_argument("--depth", choices=["raw", "children"], default="raw")

    sp_re = sub.add_parser("rescue", help="Generate a 1-click Crash/Stall Session Rescue Brief")
    sp_re.add_argument("--cid", default=None)

    sp_mo = sub.add_parser("mode", help="Set Read Quota Guard preset")
    sp_mo.add_argument("preset", choices=["host-45k", "fast-32k", "balanced-16k", "extreme-12k", "strict-8k", "off"])

    sp_ka = sub.add_parser("keepalive", help="Set global KV-Cache Auto-Keepalive schedule & Orchestrator policy")
    sp_ka.add_argument("schedule", choices=["off", "auto", "4m", "9m", "15m", "55m"])
    sp_ka.add_argument("--orchestrator-target", choices=["planner", "shortest"], default=None)

    sp_ou = sub.add_parser("outline", help="Print 18-language symbol outline or skeleton of a file")
    sp_ou.add_argument("file")
    sp_ou.add_argument("--skeleton", action="store_true", help="Output signatures-only skeleton")

    sp_map = sub.add_parser("map", help="Generate PageRank dependency-ranked Repo Map of a workspace")
    sp_map.add_argument("--dir", default=".", help="Workspace root directory")
    sp_map.add_argument("--max-files", type=int, default=15)
    sp_map.add_argument("--focus", default="", help="Optional keyword focus boost")

    sp_un = sub.add_parser("undo", help="Atomically rollback a prior apply_edits WAL batch")
    sp_un.add_argument("wal_id", nargs="?", default=None, help="Optional wal_id (required without --cid)")
    sp_un.add_argument("--cid", default=None)
    sp_un.add_argument("--workspace", default=None, help="Explicit workspace root (required without --cid)")

    sp_he = sub.add_parser("handoff-export", help="Export a portable cross-AI handoff bundle (HANDOFF.md + context.json)")
    sp_he.add_argument("--conversation-id", "--cid", dest="conversation_id", required=True)
    sp_he.add_argument("--out", default=None, help="Target new directory when passing --write")
    sp_he.add_argument("--write", action="store_true", help="Write HANDOFF.md & context.json (preview-only by default)")
    sp_he.add_argument("--json", action="store_true")

    sp_cp = sub.add_parser("checkpoint", help="Create or view continuation checkpoint")
    sp_cp.add_argument("--cid", default=None)
    sp_cp.add_argument("--latest", action="store_true")
    sp_cp.add_argument("--goal", default="")

    sp_cm = sub.add_parser("compress", help="Manual 1-click full zero-LLM T1->T2->T3 LSM sweep + lossless pre-compact checkpoint")
    sp_cm.add_argument("--cid", default=None)

    sp_ac = sub.add_parser("autocompress", help="Configure automatic context compression, extreme closed-loop mode & 100K budget")
    sp_ac.add_argument("state", choices=["on", "off", "extreme", "status"])
    sp_ac.add_argument("--compact-auto", choices=["on", "off"], default=None)
    sp_ac.add_argument("--dispatch-compact", choices=["on", "off"], default=None)
    sp_ac.add_argument("--threshold", type=int, choices=[75, 80, 82, 88], default=None)
    sp_ac.add_argument("--idle-sec", type=int, default=None, help="Idle seconds before auto /compact (8..120)")
    sp_ac.add_argument("--auto-pins", choices=["on", "off"], default=None, help="Zero-LLM auto rule Pin extraction")
    sp_ac.add_argument("--budget", choices=["auto", "100k", "200k", "512k"], default=None)

    sub.add_parser("install", help="Install/sync billion-context into ~/.gemini/config/plugins/")
    sub.add_parser("uninstall", help="Uninstall billion-context from ~/.gemini/config/plugins/")
    sub.add_parser("pack", help="Build versioned plugin & source release zips in dist/")
    sp_doc = sub.add_parser("doctor", help="Run health, rg, spill cache, 24KB rule-cap & storage diagnostics")
    sp_doc.add_argument("--json", action="store_true")
    sp_doc.add_argument("--workspace", default=None)

    sp_au = sub.add_parser("audit", help="Audit Turn-0 MCP prefix budget, rules, & Skills frontmatter tax")
    sp_au.add_argument("--workspace", default=None)
    sp_au.add_argument("--cid", default=None)
    sp_au.add_argument("--json", action="store_true")

    sp_kva = sub.add_parser("kv-audit", help="Forensic audit of mid-turn KV-cache drops, ERROR_MESSAGE retries & Turn-0 bloat")
    sp_kva.add_argument("--cid", default=None)
    sp_kva.add_argument("--limit", type=int, default=12)
    sp_kva.add_argument("--json", action="store_true")

    sp_bm = sub.add_parser("benchmark", help="Streaming offline benchmark of local transcripts (analyze/compare/surfaces)")
    sp_bm.add_argument("--limit", type=int, default=25)
    sp_bm.add_argument("--recent", type=int, default=None)
    sp_bm.add_argument("--since", default=None, help="ISO timestamp or relative window (e.g. 7d, 24h)")
    sp_bm.add_argument("--until", default=None)
    sp_bm.add_argument("--days", type=float, default=None)
    sp_bm.add_argument("--split-usage", action="store_true")
    sp_bm.add_argument("--before", default=None, help="Before transcript.jsonl path for compare")
    sp_bm.add_argument("--after", default=None, help="After transcript.jsonl path for compare")
    sp_bm.add_argument("--surfaces", action="store_true", help="Show Desktop vs CLI vs IDE surface split")
    sp_bm.add_argument("--json", action="store_true")

    sp_cli = sub.add_parser("cli", help="Direct agy-fast CLI runner (search|outline|slice|edit|check)")
    sp_cli.add_argument("cli_args", nargs=argparse.REMAINDER)

    sp_sw = sub.add_parser("swarm-brief", help="Print <1KB Swarm/Subagent --cli cheat sheet")
    sp_sw.add_argument("--tools", default=None)
    sp_sw.add_argument("--profile", choices=["full", "readonly", "minimal"], default="full")
    sp_sw.add_argument("--target", default="worker")

    sp_mc = sub.add_parser("mcp-config", help="Generate portable MCP config JSON & optional routing rules")
    sp_mc.add_argument("--host", choices=["mcp-only", "json", "generic", "antigravity"], default="json")
    sp_mc.add_argument("--tools", default=None)
    sp_mc.add_argument("--schema-compat", choices=["standard", "minimal"], default="standard")
    sp_mc.add_argument("--rules", action="store_true")

    sp_cfg = sub.add_parser("config", help="Persist agy-fast engine preferences (spill, profile, edits-format, search-engine)")
    sp_cfg.add_argument("--spill", choices=["on", "off"], default=None)
    sp_cfg.add_argument("--profile", choices=["full", "readonly", "minimal"], default=None)
    sp_cfg.add_argument("--edits-format", choices=["auto", "array", "string"], default=None)
    sp_cfg.add_argument("--search-engine", choices=["auto", "rg", "python"], default=None)
    sp_cfg.add_argument("--reset", action="store_true")

    sub.add_parser("widget", help="Launch the DWM anti-aliased chat-bar HUD")

    sp_cost = sub.add_parser("cost", help="Estimate USD spend, cache savings & compression savings")
    sp_cost.add_argument("--cid", default=None, help="Conversation ID (defaults to latest active)")
    sp_cost.add_argument("--model", default=None, help="Override model pricing key")
    sp_cost.add_argument("--pricing", default=None, help="Optional custom pricing.json path")
    sp_cost.add_argument("--json", action="store_true")

    sp_ev = sub.add_parser("eval", help="Run golden compression fidelity evaluation harness")
    sp_ev.add_argument("--json", action="store_true")

    sp_ls = sub.add_parser("lessons", help="Cross-session federated engineering lessons store")
    ls_sub = sp_ls.add_subparsers(dest="lessons_cmd", required=True)
    sp_ls_add = ls_sub.add_parser("add", help="Record or deduplicate a lesson")
    sp_ls_add.add_argument("--title", required=True)
    sp_ls_add.add_argument("--symptom", default="")
    sp_ls_add.add_argument("--root-cause", default="")
    sp_ls_add.add_argument("--fix", default="")
    sp_ls_add.add_argument("--tags", default="")
    sp_ls_add.add_argument("--workspace", default="")
    sp_ls_s = ls_sub.add_parser("search", help="Search global lessons")
    sp_ls_s.add_argument("query")
    sp_ls_s.add_argument("--tag", default=None)
    sp_ls_s.add_argument("--workspace", default=None)
    sp_ls_s.add_argument("--limit", type=int, default=10)
    sp_ls_s.add_argument("--json", action="store_true")
    sp_ls_l = ls_sub.add_parser("list", help="List recent global lessons")
    sp_ls_l.add_argument("--limit", type=int, default=20)
    sp_ls_l.add_argument("--json", action="store_true")
    sp_ls_p = ls_sub.add_parser("prune", help="Delete a global lesson by ID")
    sp_ls_p.add_argument("lesson_id")
    return p


def main(argv: list[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        try:
            sys.stdout.reconfigure(encoding="utf-8")
        except Exception:
            pass

    parser = build_parser()
    args = parser.parse_args(argv)

    if args.cmd == "install":
        res = installer.install()
        if not res.get("ok"):
            return 1
        if _refresh_mcp_server():
            print("[bili] Hot-reloaded running MCP server: billion-context_acp")
        return 0
    if args.cmd == "uninstall":
        res = installer.uninstall()
        return 0 if res.get("ok") else 1
    if args.cmd == "widget":
        runner = sys.executable
        popen_kw: dict = {
            "stdin": subprocess.DEVNULL,
            "stdout": subprocess.DEVNULL,
            "stderr": subprocess.DEVNULL,
            "close_fds": True,
        }
        if sys.platform == "win32":
            pyw = Path(sys.executable).with_name("pythonw.exe")
            if pyw.exists():
                runner = str(pyw)
            popen_kw["creationflags"] = (
                getattr(subprocess, "DETACHED_PROCESS", 0)
                | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
            )
        else:
            popen_kw["start_new_session"] = True
        subprocess.Popen([runner, str(PLUGIN_DIR / "scripts" / "chatbar_widget.py"), "--singleton"], **popen_kw)
        print("[bili] Launched DWM anti-aliased chat-bar HUD.")
        return 0
    if args.cmd == "outline":
        from core.agy_fast import run_quick_outline

        res = run_quick_outline(paths=[args.file], mode="skeleton" if args.skeleton else "outline")
        print(res["text"])
        return 1 if res.get("is_error") else 0
    if args.cmd == "cli":
        from core.agy_cli import run_agy_fast_cli

        return run_agy_fast_cli(list(args.cli_args or []))
    if args.cmd == "swarm-brief":
        from core.agy_cli import format_swarm_brief

        print(format_swarm_brief(plugin_root=PLUGIN_DIR, tools=args.tools, profile=args.profile, target=args.target))
        return 0
    if args.cmd == "mcp-config":
        from core.agy_cli import format_mcp_config

        print(
            format_mcp_config(
                plugin_root=PLUGIN_DIR,
                data_dir=Path(args.data_dir or default_data_dir()),
                host=args.host,
                tools=args.tools,
                schema_compat=args.schema_compat,
                include_rules=args.rules,
            )
        )
        return 0
    if args.cmd == "config":
        from core.agy_compat import read_agy_config, reset_agy_config, write_agy_config

        if args.reset:
            reset_agy_config()
            print("[bili] Reset agy-fast engine config to defaults.")
            return 0
        upd: dict = {}
        if args.spill is not None:
            upd["spill"] = args.spill == "on"
        if args.profile is not None:
            upd["profile"] = args.profile
        if args.edits_format is not None:
            upd["editsFormat"] = args.edits_format
        if args.search_engine is not None:
            upd["searchEngine"] = args.search_engine
        cur = write_agy_config(upd) if upd else read_agy_config()
        print(json.dumps(cur, indent=2, ensure_ascii=False))
        return 0
    if args.cmd == "map":
        from core.smart_compressor import build_pagerank_repo_map

        rmap = build_pagerank_repo_map(args.dir, max_files=args.max_files, focus_query=args.focus)
        print(rmap["formatted"])
        return 0

    store = ACPStore(data_dir=args.data_dir or default_data_dir())
    guard = store.get_guard()

    if args.cmd == "status":
        return cmd_status(store, args)
    if args.cmd == "doctor":
        return cmd_doctor(store, as_json=bool(getattr(args, "json", True)), workspace=getattr(args, "workspace", None))
    if args.cmd == "pack":
        return cmd_pack()
    if args.cmd == "audit":
        return cmd_audit(store, args)
    if args.cmd == "kv-audit":
        return cmd_kv_audit(store, args)
    if args.cmd == "benchmark":
        return cmd_benchmark(store, args)
    if args.cmd == "cost":
        from core.cost_model import compute_events_cost, format_cost_report_markdown, load_pricing_table

        sess = store.resolve_session(args.cid)
        stats = store.parse_transcript_stats(sess.get("transcript_path")) if sess else None
        guard_saved = int(guard.get_savings_summary().get("global_guard_saved_tokens", 0))
        events = list(stats.usage_events) if stats is not None else []
        ckpt_excl = int(stats.checkpoint_steps_excluded) if stats is not None else 0
        sess_model = (sess.get("model_name") if sess else None) or ""
        rep = compute_events_cost(
            events,
            model_override=args.model,
            fallback_model=sess_model,
            guard_saved_tokens=guard_saved,
            pricing_table=load_pricing_table(args.pricing),
            checkpoint_steps_excluded=ckpt_excl,
        )
        if stats is not None:
            rep["token_calibration"] = stats.token_calibration
        if args.json:
            print(json.dumps(rep, indent=2, ensure_ascii=False))
        else:
            print(format_cost_report_markdown(rep, version=PLUGIN_VERSION))
        return 0
    if args.cmd == "eval":
        from core.eval_harness import format_eval_markdown, run_eval_harness

        rep = run_eval_harness()
        if args.json:
            print(json.dumps(rep, indent=2, ensure_ascii=False))
        else:
            print(format_eval_markdown(rep))
        return 0 if rep.get("ok") else 1
    if args.cmd == "lessons":
        from core.global_lessons import GlobalLessonsStore

        gls = GlobalLessonsStore(Path(store.data_dir) / "global_lessons.db")
        if args.lessons_cmd == "add":
            res = gls.record_lesson(
                title=args.title,
                symptom=args.symptom,
                root_cause=args.root_cause,
                fix_summary=args.fix,
                tags=args.tags,
                workspace_key=args.workspace,
            )
            print(json.dumps(res, ensure_ascii=False))
            return 0
        if args.lessons_cmd == "search":
            rows = gls.search_lessons(args.query, tag=args.tag, workspace_key=args.workspace, limit=args.limit)
            if args.json:
                print(json.dumps(rows, indent=2, ensure_ascii=False))
            else:
                for r in rows:
                    print(f"[{r['lesson_id']}] {r['title']} (hits={r['hit_count']}, tags={r['tags']})")
            return 0
        if args.lessons_cmd == "list":
            rows = gls.list_lessons(limit=args.limit)
            if args.json:
                print(json.dumps(rows, indent=2, ensure_ascii=False))
            else:
                for r in rows:
                    print(f"[{r['lesson_id']}] {r['title']} (hits={r['hit_count']}, tags={r['tags']})")
            return 0
        if args.lessons_cmd == "prune":
            res = gls.prune_lesson(args.lesson_id)
            print(json.dumps(res, ensure_ascii=False))
            return 0 if res.get("deleted") else 1
    if args.cmd == "undo":
        res = guard.rollback_apply_edits(
            wal_id=args.wal_id,
            conversation_id=args.cid,
            workspace_root=args.workspace,
        )
        if res.get("ok"):
            print(f"[bili] Rolled back {res['wal_id']}: restored {res['files_restored']} file(s): {', '.join(res['files'])}")
            return 0
        print(f"[bili] Undo failed: {res.get('error')}")
        return 1
    if args.cmd == "handoff-export":
        from core.handoff_export import export_handoff_bundle

        res = export_handoff_bundle(
            store,
            conversation_id=args.conversation_id,
            out_dir=args.out,
            write=bool(args.write),
        )
        if args.json:
            print(json.dumps(res, indent=2, ensure_ascii=False))
            return 0 if res.get("ok") else 1
        if not res.get("ok"):
            print(f"[bili] handoff-export failed: {res.get('error')}")
            return 1
        if res.get("written"):
            print(f"[bili] Exported handoff bundle to: {res['out_dir']}")
            for fp in res.get("files_written") or []:
                print(f"  - {fp}")
            return 0
        print(res.get("markdown_preview") or "")
        return 0
    if args.cmd == "mode":
        updated = guard.update_settings({"read_preset": args.preset})
        print(f"[bili] Read Quota Guard preset -> {updated['read_preset']}")
        return 0
    if args.cmd == "keepalive":
        updates = {"keepalive_mode": args.schedule}
        if args.orchestrator_target is not None:
            updates["keepalive_orchestrator_target"] = args.orchestrator_target
        updated = guard.update_settings(updates)
        print(
            f"[bili] Global Auto-Keepalive -> {updated['keepalive_mode']} "
            f"(orchestrator_target={updated.get('keepalive_orchestrator_target', 'planner')})"
        )
        return 0
    if args.cmd == "rescue":
        rb = guard.build_rescue_brief(conversation_id=args.cid)
        print(rb["rescue_markdown"])
        return 0
    if args.cmd == "blocks":
        sess = store.resolve_session(args.cid)
        if not sess:
            print("[bili] No session found.")
            return 1
        for b in store.get_active_blocks(sess["conversation_id"], include_workspace_milestones=True):
            print(f"[{b['block_id']} | T{b['tier']} | {b['range_ref']}] {b['title']}: {b['summary'][:200]}")
        return 0
    if args.cmd == "search":
        if args.scope == "vault":
            for h in guard.ctx_vault_search(args.query, limit=args.limit):
                print(f"[vault | {h['source_id']}] {h['label']} · {h['heading']}\n  {h['snippet'][:200]}")
            return 0
        res = store.search_context(args.query, conversation_id=args.cid, scope=args.scope, limit=args.limit)
        for h in res["hits"]:
            print(f"[{h['source']} | {h['ref']}] {h.get('title') or ''}\n  {h['snippet'][:200]}")
        return 0
    if args.cmd == "decompress":
        t = args.target.strip()
        res = (
            store.decompress(conversation_id=args.cid, block_id=t, depth=args.depth)
            if (t.startswith("b") and t[1:].isdigit())
            else store.decompress(conversation_id=args.cid, range_ref=t, depth=args.depth)
        )
        print(res["transcript_excerpt"])
        return 0
    if args.cmd == "checkpoint":
        if args.latest:
            cp = store.get_latest_checkpoint(conversation_id=args.cid)
            print(cp["packet_markdown"] if cp else "[bili] No checkpoint found.")
            return 0
        cp = store.create_checkpoint(conversation_id=args.cid, current_goal=args.goal, reason="bili_cli")
        print(f"[bili] Created checkpoint {cp['checkpoint_id']} -> {cp.get('artifact_path')}")
        return 0
    if args.cmd == "compress":
        res = store.auto_compress_sweep(
            conversation_id=args.cid,
            max_folds=8,
            create_checkpoint=True,
            include_prior_epochs=True,
            reason="bili_manual_compress",
        )
        print(
            f"[bili] Manual Compress ({res['status']}): T1={res['folded_t1_count']} | "
            f"T2={res['distilled_t2_count']} | T3={res['condensed_t3_count']} | "
            f"folded={res['total_raw_tokens_folded']:,} tok | checkpoint={res.get('checkpoint_id') or '-'} | "
            "ready for lossless /compact rehydration"
        )
        return 0
    if args.cmd == "autocompress":
        if args.state == "status":
            cfg = guard.get_settings()
            bud = cfg.get("target_context_budget") or 0
            print(
                f"[bili] extreme={cfg.get('extreme_auto_compress', True)} | "
                f"auto_compress={cfg.get('auto_compress', True)} | auto_compact={cfg.get('auto_compact', True)} | "
                f"dispatch_compact={cfg.get('auto_compact_dispatch', True)} | idle_sec={cfg.get('auto_compact_idle_sec', 10)}s | "
                f"auto_pins={cfg.get('auto_extract_pins', True)} | read_preset={cfg.get('read_preset', 'extreme-12k')} | "
                f"threshold={cfg.get('auto_compact_threshold_pct', 80)}% | budget={'auto' if not bud else str(bud // 1000) + 'K'}"
            )
            return 0
        if args.state == "extreme":
            updates: dict = {
                "extreme_auto_compress": True,
                "auto_compress": True,
                "auto_compact": True,
                "auto_compact_dispatch": True,
                "auto_compact_idle_sec": 10,
                "auto_extract_pins": True,
                "target_context_budget": 0,
                "auto_compact_threshold_pct": 80,
                "read_preset": "extreme-12k",
            }
        elif args.state == "off":
            updates = {
                "extreme_auto_compress": False,
                "auto_compress": False,
                "auto_compact_dispatch": False,
            }
        else:
            updates = {
                "extreme_auto_compress": False,
                "auto_compress": True,
            }
        if args.compact_auto is not None:
            updates["auto_compact"] = args.compact_auto == "on"
        if args.dispatch_compact is not None:
            updates["auto_compact_dispatch"] = args.dispatch_compact == "on"
        if args.threshold is not None:
            updates["auto_compact_threshold_pct"] = args.threshold
        if args.idle_sec is not None:
            updates["auto_compact_idle_sec"] = max(8, min(120, int(args.idle_sec)))
        if args.auto_pins is not None:
            updates["auto_extract_pins"] = args.auto_pins == "on"
        if args.budget is not None:
            bmap = {"auto": 0, "100k": 100000, "200k": 200000, "512k": 512000}
            updates["target_context_budget"] = bmap[args.budget]
        updated = guard.update_settings(updates)
        bud = updated.get("target_context_budget") or 0
        print(
            f"[bili] Auto-Compress updated -> extreme={updated['extreme_auto_compress']} | "
            f"auto_compress={updated['auto_compress']} | auto_compact={updated['auto_compact']} | "
            f"dispatch_compact={updated['auto_compact_dispatch']} | idle_sec={updated.get('auto_compact_idle_sec', 20)}s | "
            f"auto_pins={updated.get('auto_extract_pins', True)} | read_preset={updated['read_preset']} | "
            f"threshold={updated['auto_compact_threshold_pct']}% | budget={'auto' if not bud else str(bud // 1000) + 'K'}"
        )
        return 0
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

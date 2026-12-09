"""Direct CLI mode (`--cli`), `swarm-brief`, and `mcp-config` generator ported from INK-Q/agy-fast v0.3.5.

Enables Swarm workers, subagents without MCP access, and shell scripts to invoke all 5 fast tools
(`search`, `outline`, `slice`, `edit`, `check`) directly with identical validation, spill, and 8.8KB caps.
"""

from __future__ import annotations

import base64
import json
import os
import re
import sys
from pathlib import Path
from typing import Any

from core.agy_compat import ALL_FAST_TOOLS, PROFILE_FAST_TOOLS, parse_tool_filter
from core.agy_fast import (
    run_apply_edits,
    run_batch_search,
    run_checks_fast,
    run_quick_outline,
    run_read_slices,
)
from core.agy_utils import detect_utf16_bom, to_posix_path

MAX_CLI_PAYLOAD_BYTES = 2 * 1024 * 1024

TOOL_ALIASES: dict[str, str] = {
    "search": "batch_search",
    "batch_search": "batch_search",
    "outline": "quick_outline",
    "quick_outline": "quick_outline",
    "slice": "read_slices",
    "slices": "read_slices",
    "read_slices": "read_slices",
    "edit": "apply_edits",
    "apply_edits": "apply_edits",
    "check": "run_checks",
    "checks": "run_checks",
    "run_checks": "run_checks",
}

UNKNOWN_CMD_HINTS: dict[str, str] = {
    "grep": 'Use "search" instead (e.g. --cli search --regex "<pattern>" --path <dir>).',
    "rg": 'Use "search" instead (e.g. --cli search --regex "<pattern>" --path <dir>).',
    "ripgrep": 'Use "search" instead (e.g. --cli search --regex "<pattern>" --path <dir>).',
    "find": 'Use "search" instead (e.g. --cli search --glob "*.py" --path <dir>).',
}

VALID_FLAGS: dict[str, str] = {
    "quick_outline": "--skeleton, --mode, --cwd, --max-chars, --json, --json-b64, --file/--from-file, --stdin",
    "read_slices": "--outline, --symbol, --cwd, --max-chars, --json, --json-b64, --file/--from-file, --stdin",
    "batch_search": "--text, --regex, --symbol, --related, --glob, --fuzzy, --git, --pattern/--query/-q, --type, --path/--paths, --file-type, --glob-filter, --enclosing, --output-mode, --sort-by, --context, --max-results, -i/--ignore-case, --multiline, --cwd, --max-chars, --json, --json-b64, --file/--from-file, --stdin",
    "run_checks": "--compact, --full, --output-mode, --fail-fast, --concurrency, --timeout, --cwd, --max-chars, --json, --json-b64, --file/--from-file, --stdin",
    "apply_edits": "--path, --old, --new, --replace-all, --start-line, --end-line, --best-effort, --dry-run, --diff, --verify, --verify-timeout, --max-verify-chars, --cwd, --json, --json-b64, --file/--from-file, --stdin",
}


def format_cli_usage() -> str:
    return "\n".join(
        [
            "Billion-Context / agy-fast direct CLI mode (for Swarm workers, subagents & scripts)",
            "",
            "Usage:",
            "  python <plugin>/server/mcp_server.py --cli <command> [options] [args...]",
            "  python bili.py cli <command> [options] [args...]",
            "",
            "Commands (aliases):",
            "  outline | quick_outline <file...> [--skeleton] [--mode outline|skeleton] [--cwd <dir>] [--max-chars <N>]",
            "  slice   | read_slices   <path:start-end | path::sym1,sym2...> [--outline <file>] [--symbol <path::sym>] [--cwd <dir>]",
            "  search  | batch_search  [--text <p>] [--regex <p>] [--symbol <id>] [--related <file>] [--glob <p>] [--fuzzy <p>] [--git <cmd>]",
            "                          [--path <dir>] [--file-type <t>] [--glob-filter <g>] [--enclosing]",
            "                          [--output-mode content|files_with_matches|count] [--sort-by path|mtime]",
            "                          [--context <0..20>] [--max-results <N>] [-i|--ignore-case] [--multiline]",
            "  check   | run_checks    <cmd...> [--compact|--full] [--fail-fast] [--concurrency <N>] [--timeout <sec>]",
            "  edit    | apply_edits   [--best-effort] [--dry-run] [--diff] [--verify <cmd>]",
            "                          --path <file> --old <target> --new <replacement> [--replace-all] [--start-line <N>] [--end-line <N>]",
            "                          | --from-file <edits.json> | --json '<json>' | --json-b64 <base64> | --stdin",
        ]
    )


def _parse_json_payload(raw_text: str, tool: str) -> dict[str, Any]:
    cleaned = raw_text.lstrip("\ufeff").strip()
    if not cleaned:
        raise ValueError(f"Empty JSON payload for '{tool}'.")
    parsed = json.loads(cleaned)
    if isinstance(parsed, list):
        if tool == "batch_search":
            return {"queries": parsed}
        if tool == "apply_edits":
            return {"edits": parsed}
        if tool == "quick_outline":
            return {"paths": parsed}
        if tool == "read_slices":
            if all(isinstance(x, str) for x in parsed):
                return {"lineRanges": parsed}
            return {"slices": parsed}
        if tool == "run_checks":
            return {"commands": [{"command": x} if isinstance(x, str) else x for x in parsed]}
    if isinstance(parsed, dict):
        return dict(parsed)
    raise ValueError(f"JSON input for '{tool}' must be an object (or shorthand array).")


def _decode_json_b64(raw: str, tool: str) -> dict[str, Any]:
    cleaned = re.sub(r"\s+", "", raw)
    if not cleaned:
        raise ValueError("'--json-b64' payload cannot be empty.")
    norm = cleaned.replace("-", "+").replace("_", "/")
    if len(norm) % 4:
        norm += "=" * (4 - len(norm) % 4)
    try:
        buf = base64.b64decode(norm, validate=True)
    except Exception as exc:
        raise ValueError(f"Invalid base64 payload in '--json-b64': {exc}") from exc
    if len(buf) > MAX_CLI_PAYLOAD_BYTES:
        raise ValueError(f"--json-b64 payload exceeds {MAX_CLI_PAYLOAD_BYTES} bytes limit.")
    utf16 = detect_utf16_bom(buf)
    if utf16:
        raise ValueError(f"--json-b64 payload is encoded as {utf16}; encode UTF-8 JSON instead.")
    try:
        text = buf.decode("utf-8", errors="strict")
    except UnicodeDecodeError as exc:
        raise ValueError("Invalid UTF-8 bytes inside '--json-b64' payload.") from exc
    return _parse_json_payload(text, tool)


def _read_json_file(raw_path: str, base_cwd: str, tool: str) -> dict[str, Any]:
    p = Path(os.path.expanduser(raw_path.strip()))
    fp = (p if p.is_absolute() else (Path(base_cwd) / p)).resolve()
    if not fp.exists() or not fp.is_file():
        raise ValueError(f"JSON input file not found: {raw_path}")
    if fp.stat().st_size > MAX_CLI_PAYLOAD_BYTES:
        raise ValueError(f"JSON input file exceeds {MAX_CLI_PAYLOAD_BYTES} bytes limit.")
    raw_b = fp.read_bytes()
    utf16 = detect_utf16_bom(raw_b)
    if utf16:
        raise ValueError(f"File '{raw_path}' is encoded as {utf16}; save as UTF-8 JSON instead.")
    text = raw_b.decode("utf-8", errors="strict")
    return _parse_json_payload(text, tool)


def _next_arg(argv: list[str], idx: int, flag: str) -> tuple[str, int]:
    if idx + 1 >= len(argv):
        raise ValueError(f"Missing value after {flag}")
    return argv[idx + 1], idx + 1


def _next_int(argv: list[str], idx: int, flag: str) -> tuple[int, int]:
    val, nidx = _next_arg(argv, idx, flag)
    try:
        return int(val), nidx
    except ValueError as exc:
        raise ValueError(f"Expected integer value after {flag}, got {val!r}") from exc


def run_agy_fast_cli(
    argv: list[str],
    *,
    cwd: str | None = None,
    stdin_text: str | None = None,
    stdout_stream: Any = None,
    stderr_stream: Any = None,
) -> int:
    """Run any of the 5 agy-fast tools directly from CLI args. Returns 0 on success, 1 on failure."""
    out_io = stdout_stream if stdout_stream is not None else sys.stdout
    err_io = stderr_stream if stderr_stream is not None else sys.stderr
    base_cwd = cwd or os.getcwd()

    if not argv or argv[0] in ("-h", "--help", "help"):
        out_io.write(format_cli_usage() + "\n")
        return 0

    raw_cmd = argv[0].strip().lower()
    tool = TOOL_ALIASES.get(raw_cmd)
    if not tool:
        hint = UNKNOWN_CMD_HINTS.get(raw_cmd, "Run with --help to see supported commands.")
        err_io.write(f"Unknown CLI command {argv[0]!r}. {hint}\n")
        return 1

    rest = argv[1:]
    if any(a in ("-h", "--help") for a in rest):
        out_io.write(format_cli_usage() + "\n")
        return 0

    try:
        # Extract universal JSON-input & global options
        json_payload: dict[str, Any] | None = None
        use_stdin = False
        opt_cwd: str | None = None
        opt_max_chars: int | None = None
        filtered: list[str] = []

        i = 0
        while i < len(rest):
            a = rest[i]
            if a == "--cwd" or a.startswith("--cwd="):
                val = a.split("=", 1)[1] if "=" in a else _next_arg(rest, i, "--cwd")[0]
                if "=" not in a:
                    i += 1
                opt_cwd = str(Path(os.path.expanduser(val)).resolve()) if os.path.isabs(os.path.expanduser(val)) else str((Path(base_cwd) / val).resolve())
            elif a == "--max-chars" or a.startswith("--max-chars="):
                if "=" in a:
                    opt_max_chars = int(a.split("=", 1)[1])
                else:
                    opt_max_chars, i = _next_int(rest, i, "--max-chars")
            elif a == "--json" or a.startswith("--json="):
                val = a.split("=", 1)[1] if "=" in a else _next_arg(rest, i, "--json")[0]
                if "=" not in a:
                    i += 1
                if json_payload is not None:
                    raise ValueError("Specify only one of --json, --json-b64, --from-file, or --stdin.")
                json_payload = _parse_json_payload(val, tool)
            elif a == "--json-b64" or a.startswith("--json-b64="):
                val = a.split("=", 1)[1] if "=" in a else _next_arg(rest, i, "--json-b64")[0]
                if "=" not in a:
                    i += 1
                if json_payload is not None:
                    raise ValueError("Specify only one of --json, --json-b64, --from-file, or --stdin.")
                json_payload = _decode_json_b64(val, tool)
            elif a in ("--file", "--from-file") or a.startswith(("--file=", "--from-file=")):
                val = a.split("=", 1)[1] if "=" in a else _next_arg(rest, i, a)[0]
                if "=" not in a:
                    i += 1
                if json_payload is not None:
                    raise ValueError("Specify only one of --json, --json-b64, --from-file, or --stdin.")
                json_payload = _read_json_file(val, opt_cwd or base_cwd, tool)
            elif a == "--stdin":
                use_stdin = True
            else:
                filtered.append(a)
            i += 1

        if use_stdin:
            if json_payload is not None:
                raise ValueError("Specify only one of --json, --json-b64, --from-file, or --stdin.")
            raw_in = stdin_text if stdin_text is not None else sys.stdin.read(MAX_CLI_PAYLOAD_BYTES + 1)
            if len(raw_in.encode("utf-8")) > MAX_CLI_PAYLOAD_BYTES:
                raise ValueError(f"stdin payload exceeds {MAX_CLI_PAYLOAD_BYTES} bytes limit.")
            json_payload = _parse_json_payload(raw_in, tool)

        eff_cwd = opt_cwd or (json_payload.get("cwd") if isinstance(json_payload, dict) else None) or base_cwd

        if tool == "quick_outline":
            if json_payload is not None:
                res = run_quick_outline(
                    paths=json_payload.get("paths"),
                    mode=str(json_payload.get("mode") or "outline"),
                    cwd=eff_cwd,
                    max_chars=int(opt_max_chars or json_payload.get("maxChars") or 8500),
                )
            else:
                mode = "outline"
                paths: list[str] = []
                j = 0
                while j < len(filtered):
                    tok = filtered[j]
                    if tok == "--skeleton":
                        mode = "skeleton"
                    elif tok == "--mode" or tok.startswith("--mode="):
                        mode = tok.split("=", 1)[1] if "=" in tok else _next_arg(filtered, j, "--mode")[0]
                        if "=" not in tok:
                            j += 1
                    elif tok.startswith("-"):
                        raise ValueError(f"Unknown option {tok!r}. Valid flags: {VALID_FLAGS[tool]}")
                    else:
                        paths.append(tok)
                    j += 1
                res = run_quick_outline(paths=paths, mode=mode, cwd=eff_cwd, max_chars=opt_max_chars or 8500)
            out_io.write(res["text"] + "\n")
            return 1 if res.get("is_error") else 0

        if tool == "read_slices":
            if json_payload is not None:
                res = run_read_slices(
                    outlines=json_payload.get("outlines"),
                    symbols=json_payload.get("symbols"),
                    slices=json_payload.get("slices"),
                    line_ranges=json_payload.get("lineRanges"),
                    cwd=eff_cwd,
                    max_chars=int(opt_max_chars or json_payload.get("maxChars") or 8500),
                    uppercase_outline_header=False,
                )
            else:
                outlines_l: list[str] = []
                symbols_l: list[str] = []
                line_ranges_l: list[str] = []
                j = 0
                while j < len(filtered):
                    tok = filtered[j]
                    if tok == "--outline" or tok.startswith("--outline="):
                        v = tok.split("=", 1)[1] if "=" in tok else _next_arg(filtered, j, "--outline")[0]
                        if "=" not in tok:
                            j += 1
                        outlines_l.append(v)
                    elif tok == "--symbol" or tok.startswith("--symbol="):
                        v = tok.split("=", 1)[1] if "=" in tok else _next_arg(filtered, j, "--symbol")[0]
                        if "=" not in tok:
                            j += 1
                        symbols_l.append(v)
                    elif tok in ("--lineRanges", "--line-ranges"):
                        raise ValueError("Pass line ranges as positional `path:start-end` arguments (not --lineRanges).")
                    elif tok.startswith("-"):
                        raise ValueError(f"Unknown option {tok!r}. Valid flags: {VALID_FLAGS[tool]}")
                    else:
                        if "::" in tok or "#" in tok:
                            symbols_l.append(tok)
                        else:
                            line_ranges_l.append(tok)
                    j += 1
                res = run_read_slices(
                    outlines=outlines_l or None,
                    symbols=symbols_l or None,
                    line_ranges=line_ranges_l or None,
                    cwd=eff_cwd,
                    max_chars=opt_max_chars or 8500,
                    uppercase_outline_header=False,
                )
            out_io.write(res["text"] + "\n")
            return 1 if res.get("is_error") else 0

        if tool == "batch_search":
            if json_payload is not None:
                res = run_batch_search(
                    queries=json_payload.get("queries"),
                    cwd=eff_cwd,
                    max_chars=int(opt_max_chars or json_payload.get("maxChars") or 8500),
                )
            else:
                queries: list[dict[str, Any]] = []
                pending_mods: dict[str, Any] = {}
                pending_type = "text"
                j = 0
                while j < len(filtered):
                    tok = filtered[j]
                    if tok in ("--text", "--regex", "--symbol", "--related", "--glob", "--fuzzy", "--git"):
                        v, j = _next_arg(filtered, j, tok)
                        q_obj = {"type": tok[2:], "pattern": v, **pending_mods}
                        queries.append(q_obj)
                        pending_mods = {}
                    elif tok in ("--pattern", "--query", "-q"):
                        v, j = _next_arg(filtered, j, tok)
                        q_obj = {"type": pending_type, "pattern": v, **pending_mods}
                        queries.append(q_obj)
                        pending_mods = {}
                    elif tok == "--type":
                        pending_type, j = _next_arg(filtered, j, "--type")
                    elif tok in ("--path", "--paths"):
                        v, j = _next_arg(filtered, j, tok)
                        pending_mods["path"] = v
                    elif tok == "--file-type":
                        v, j = _next_arg(filtered, j, tok)
                        pending_mods["fileType"] = v
                    elif tok == "--glob-filter":
                        v, j = _next_arg(filtered, j, tok)
                        pending_mods["glob"] = v
                    elif tok == "--output-mode":
                        v, j = _next_arg(filtered, j, tok)
                        pending_mods["outputMode"] = v
                    elif tok == "--sort-by":
                        v, j = _next_arg(filtered, j, tok)
                        pending_mods["sortBy"] = v
                    elif tok == "--context":
                        v_i, j = _next_int(filtered, j, tok)
                        pending_mods["contextLines"] = v_i
                    elif tok == "--max-results":
                        v_i, j = _next_int(filtered, j, tok)
                        pending_mods["maxResults"] = v_i
                    elif tok in ("-i", "--ignore-case"):
                        pending_mods["caseSensitive"] = False
                    elif tok == "--multiline":
                        pending_mods["multiline"] = True
                    elif tok == "--enclosing":
                        pending_mods["enclosing"] = True
                    elif tok.startswith("-"):
                        raise ValueError(f"Unknown option {tok!r}. Valid flags: {VALID_FLAGS[tool]}")
                    else:
                        queries.append({"type": pending_type, "pattern": tok, **pending_mods})
                        pending_mods = {}
                    j += 1
                # Trailing modifiers apply to all queries lacking that modifier
                if pending_mods and queries:
                    for q in queries:
                        for mk, mv in pending_mods.items():
                            q.setdefault(mk, mv)
                res = run_batch_search(queries=queries, cwd=eff_cwd, max_chars=opt_max_chars or 8500)
            out_io.write((res.get("text") or res.get("formatted") or "") + "\n")
            return 1 if res.get("is_error") else 0

        if tool == "run_checks":
            if json_payload is not None:
                res = run_checks_fast(
                    commands=json_payload.get("commands"),
                    cwd=eff_cwd,
                    concurrency=int(json_payload.get("concurrency") or 4),
                    timeout_sec=int(json_payload.get("timeoutSec") or 60),
                    output_mode=str(json_payload.get("outputMode") or "compact"),
                    fail_fast=bool(json_payload.get("failFast", False)),
                    max_chars=int(opt_max_chars or json_payload.get("maxChars") or 8000),
                )
            else:
                cmds: list[dict[str, Any]] = []
                out_mode = "compact"
                fail_fast = False
                conc = 4
                t_sec = 60
                j = 0
                while j < len(filtered):
                    tok = filtered[j]
                    if tok == "--compact":
                        out_mode = "compact"
                    elif tok == "--full":
                        out_mode = "full"
                    elif tok == "--output-mode":
                        out_mode, j = _next_arg(filtered, j, tok)
                    elif tok == "--fail-fast":
                        fail_fast = True
                    elif tok == "--concurrency":
                        conc, j = _next_int(filtered, j, tok)
                    elif tok == "--timeout":
                        t_sec, j = _next_int(filtered, j, tok)
                    elif tok.startswith("-"):
                        raise ValueError(f"Unknown option {tok!r}. Valid flags: {VALID_FLAGS[tool]}")
                    else:
                        cmds.append({"command": tok})
                    j += 1
                res = run_checks_fast(
                    commands=cmds,
                    cwd=eff_cwd,
                    concurrency=conc,
                    timeout_sec=t_sec,
                    output_mode=out_mode,
                    fail_fast=fail_fast,
                    max_chars=opt_max_chars or 8000,
                )
            out_io.write(res["text"] + "\n")
            return 0 if (not res.get("is_error") and res.get("all_passed", False)) else 1

        if tool == "apply_edits":
            if json_payload is not None:
                res = run_apply_edits(
                    edits=json_payload.get("edits"),
                    cwd=eff_cwd,
                    dry_run=bool(json_payload.get("dryRun", json_payload.get("dry_run", False))),
                    best_effort=bool(json_payload.get("bestEffort", json_payload.get("best_effort", False))),
                    diff=bool(json_payload.get("diff", False)),
                    verify=json_payload.get("verify"),
                    verify_timeout_sec=int(json_payload.get("verifyTimeoutSec") or 60),
                    max_verify_chars=int(json_payload.get("maxVerifyChars") or 4000),
                )
            else:
                best_effort = False
                dry_run = False
                diff_flag = False
                verify_cmd: str | None = None
                verify_timeout = 60
                max_verify_chars = 4000
                inline_path: str | None = None
                inline_old: str | None = None
                inline_new: str | None = None
                inline_replace_all = False
                inline_start: int | None = None
                inline_end: int | None = None
                j = 0
                while j < len(filtered):
                    tok = filtered[j]
                    if tok == "--best-effort":
                        best_effort = True
                    elif tok == "--dry-run":
                        dry_run = True
                    elif tok == "--diff":
                        diff_flag = True
                    elif tok == "--verify":
                        verify_cmd, j = _next_arg(filtered, j, tok)
                    elif tok == "--verify-timeout":
                        verify_timeout, j = _next_int(filtered, j, tok)
                    elif tok == "--max-verify-chars":
                        max_verify_chars, j = _next_int(filtered, j, tok)
                    elif tok == "--path":
                        inline_path, j = _next_arg(filtered, j, tok)
                    elif tok in ("--old", "--target"):
                        inline_old, j = _next_arg(filtered, j, tok)
                    elif tok in ("--new", "--replacement"):
                        inline_new, j = _next_arg(filtered, j, tok)
                    elif tok == "--replace-all":
                        inline_replace_all = True
                    elif tok == "--start-line":
                        inline_start, j = _next_int(filtered, j, tok)
                    elif tok == "--end-line":
                        inline_end, j = _next_int(filtered, j, tok)
                    elif tok.startswith("-"):
                        raise ValueError(f"Unknown option {tok!r}. Valid flags: {VALID_FLAGS[tool]}")
                    else:
                        raise ValueError(f"Unexpected positional arg {tok!r}. Use --path/--old/--new or --from-file/--json/--json-b64/--stdin.")
                    j += 1
                if not inline_path or inline_old is None or inline_new is None:
                    raise ValueError("Provide --path <file> --old <target> --new <replacement> OR --from-file / --json / --json-b64 / --stdin.")
                hunk: dict[str, Any] = {"target": inline_old, "replacement": inline_new, "replaceAll": inline_replace_all}
                if inline_start is not None:
                    hunk["startLine"] = inline_start
                if inline_end is not None:
                    hunk["endLine"] = inline_end
                res = run_apply_edits(
                    edits=[{"path": inline_path, "hunks": [hunk]}],
                    cwd=eff_cwd,
                    dry_run=dry_run,
                    best_effort=best_effort,
                    diff=diff_flag,
                    verify=verify_cmd,
                    verify_timeout_sec=verify_timeout,
                    max_verify_chars=max_verify_chars,
                )
            out_io.write(json.dumps(res, indent=2, ensure_ascii=False) + "\n")
            verify_ok = True if "verify" not in res else bool(res["verify"].get("passed", False))
            return 0 if (res.get("ok") and verify_ok) else 1

    except Exception as exc:
        err_io.write(f"Error: {exc}\n")
        return 1
    return 0


def format_swarm_brief(
    *,
    plugin_root: Path,
    tools: str | None = None,
    profile: str = "full",
    target: str = "worker",
) -> str:
    """Generate a compact (<1 KB) host-agnostic `--cli` cheat sheet for Swarm workers & subagents."""
    if tools:
        selected = sorted(parse_tool_filter(tools, ALL_FAST_TOOLS, "--tools"))
    else:
        selected = list(PROFILE_FAST_TOOLS.get(profile, ALL_FAST_TOOLS))
    mcp_script = to_posix_path((plugin_root / "server" / "mcp_server.py").resolve())
    cli_cmd = f'python "{mcp_script}" --cli'
    lines = [
        f"## Fast Batch CLI Brief ({target}; <=8.8KB inline)",
        f"Prefix: `{cli_cmd}` (prefer MCP tools if mounted; use parallel `read_file` for 1-2 files <=800 lines).",
        "Image hygiene: >150k tokens or bulk screenshots -> delegate text-only subagent.",
    ]
    if "batch_search" in selected:
        lines.append(f'- Search: `{cli_cmd} search --path src --text "foo" --symbol "Bar" --git "status --short"`')
    if "quick_outline" in selected:
        lines.append(f"- Outline: `{cli_cmd} outline a.py b.ts` (add `--skeleton` for signatures only)")
    if "read_slices" in selected:
        lines.append(f'- Slice/Symbol: `{cli_cmd} slice "src/a.py:10-40" "src/a.py::MyClass.run"`')
    if "apply_edits" in selected:
        lines.append(f"- Edit: `{cli_cmd} edit --path a.py --old 'v1' --new 'v2'` or `--best-effort --from-file edits.json` / `--json-b64 <b64>`")
    if "run_checks" in selected:
        lines.append(f'- Check: `{cli_cmd} check --compact --fail-fast "pytest" "ruff check"`')
    return "\n".join(lines)


def format_mcp_config(
    *,
    plugin_root: Path,
    data_dir: Path,
    host: str = "json",
    tools: str | None = None,
    schema_compat: str = "standard",
    include_rules: bool = False,
) -> str:
    """Generate portable MCP config snippet (and optional host-agnostic routing rules)."""
    mcp_script = to_posix_path((plugin_root / "server" / "mcp_server.py").resolve())
    args = [mcp_script, "--data-dir", to_posix_path(data_dir)]
    if tools:
        args.extend(["--tools", tools])
    if schema_compat == "minimal":
        args.extend(["--schema-compat", "minimal"])

    if host == "antigravity":
        cfg = {
            "mcpServers": {
                "acp": {
                    "command": "python",
                    "args": ["${PLUGIN_ROOT}/server/mcp_server.py", "--data-dir", "${PLUGIN_DATA}"] + args[3:],
                }
            }
        }
    elif host == "mcp-only":
        cfg = {"command": "python", "args": args}
    else:
        cfg = {"mcpServers": {"billion-context": {"command": "python", "args": args}}}

    out = json.dumps(cfg, indent=2, ensure_ascii=False)
    if include_rules:
        out += "\n\n" + "\n".join(
            [
                "<!-- Host-Agnostic Routing Rules -->",
                "- Batch >=2 searches (`text`/`regex`/`symbol`/`related`/`glob`/`fuzzy`/`git`) into `batch_search`.",
                "- Use `quick_outline` (or `mode='skeleton'`) for unknown files >800 lines or >=3 files >300 lines.",
                "- Use `read_slices` for `repo_map=True`, `symbols` (`path::Cls.method`), or tiny line slices.",
                "- Batch multi-file or multi-hunk edits (+ optional `verify`) into `apply_edits` (`bestEffort=true` for >=3 files).",
                "- Batch >=2 independent checks into `run_checks` (`outputMode='compact'` default, `failFast=true` optional).",
            ]
        )
    return out

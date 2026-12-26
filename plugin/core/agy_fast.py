"""Full INK-Q/agy-fast v0.3.5 5-tool local acceleration engine in pure Python 3.12 stdlib.

Provides:
  1. `run_quick_outline`: flat-arg multi-language outlines & `mode="skeleton"` (up to 40 files)
  2. `run_read_slices`: outlines + direct symbol bodies (`path::sym1,Cls.m`) + slices + `lineRanges` + PageRank `repo_map`
  3. `run_batch_search`: 7 query types (`text`, `regex`, `symbol`, `related`, `glob`, `fuzzy`, `git`),
     `enclosing: true`, `multiline`, `fileType`, `outputMode`, `sortBy`, 16 hardened read-only git subcommands,
     default lockfile/min/map exclusions, `rg` + Python fallback, bounded `walk_files` with shared `dir_cache`,
     and spill-on-overflow
  4. `run_apply_edits`: up to 50 files, atomic & `bestEffort`, `create`/`overwrite` XOR `hunks`,
     `startLine`/`endLine` with unique `<=50`-line drift auto-recovery, `replaceAll`, JSON-string compat,
     `oldText`/`newText` aliases, self-overlap & tab/space diagnostics (`→`), `diff: true` (`+-2` lines),
     serialized commit lock + stale pre-write check, workspace/symlink/`.git` boundary guard,
     inline `verify` (`CI=1`, error hydration, watch hints, spill), plus WAL `rollback_id` integration
  5. `run_checks_fast`: up to 12 concurrent commands, shared 150s MCP budget, `failFast`, `CI=1`,
     `compact`/`full` head-tail folding, 1-line pass summaries + exit-0 signal tags, crash signal/NTSTATUS
     labels, error hydration, Windows PowerShell unwrap, stringified-command recovery, and spill-on-overflow
"""

from __future__ import annotations

import concurrent.futures
import difflib
import fnmatch
import hashlib
import json
import os
import re
import secrets
import shlex
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, Callable

from core.agy_compat import parse_search_engine_mode
from core.agy_outliners import (
    SymbolEntry,
    build_skeleton_section,
    extract_symbols,
    extract_symbols_from_lines,
    format_standard_outline_section,
    pack_outline_to_budget,
    pack_skeleton_to_budget,
)
from core.agy_utils import (
    DEFAULT_IGNORE_DIRS,
    DEFAULT_INLINE_MAX_BYTES,
    MCP_CALL_BUDGET_SEC,
    TOOL_VALIDATION_EXAMPLES,
    build_safe_child_env,
    compute_water_fill_budgets,
    detect_watch_mode_hint,
    fit_sections_to_byte_budget,
    format_corrupted_array_error,
    format_exit_failure_label,
    has_utf8_bom,
    hydrate_error_context,
    is_likely_binary,
    is_valid_utf8_bytes,
    normalize_terminal_output,
    parse_maybe_json_array,
    parse_maybe_string_or_json_array,
    prepare_compact_command_output,
    read_text_file,
    run_shell_command,
    split_symbol_shorthand_spec,
    to_posix_path,
    truncate_head_tail_utf8,
    truncate_utf8_notice,
    utf8_len,
    with_non_interactive_git_env,
    with_validation_example,
    write_spill_file,
)

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

MAX_CONTEXT_LINES = 20
MAX_OUTLINES = 40
MAX_SLICE_FILES = 30
MAX_EDIT_FILES = 50
MAX_CHECK_COMMANDS = 12

DEFAULT_LOCKFILE_EXCLUDES = (
    "package-lock.json",
    "pnpm-lock.yaml",
    "yarn.lock",
    "bun.lock",
    "bun.lockb",
    "Cargo.lock",
    "uv.lock",
    "poetry.lock",
    "composer.lock",
    "Gemfile.lock",
    "Podfile.lock",
)
DEFAULT_LOCKFILE_LOWER = frozenset(x.lower() for x in DEFAULT_LOCKFILE_EXCLUDES)
DEFAULT_MINIFIED_EXCLUDES = ("*.min.js", "*.min.css", "*.min.mjs", "*.min.cjs")
DEFAULT_SOURCEMAP_EXCLUDES = ("*.map",)

READONLY_GIT_SUBCOMMANDS = frozenset(
    {
        "status",
        "diff",
        "log",
        "show",
        "branch",
        "rev-parse",
        "ls-files",
        "ls-tree",
        "blame",
        "shortlog",
        "describe",
        "tag",
        "remote",
        "grep",
        "rev-list",
        "cat-file",
    }
)

FILE_TYPE_EXTENSIONS: dict[str, tuple[str, ...]] = {
    "ts": (".ts", ".tsx", ".mts", ".cts"),
    "typescript": (".ts", ".tsx", ".mts", ".cts"),
    "js": (".js", ".jsx", ".mjs", ".cjs"),
    "javascript": (".js", ".jsx", ".mjs", ".cjs"),
    "py": (".py", ".pyi"),
    "python": (".py", ".pyi"),
    "gd": (".gd",),
    "gdscript": (".gd",),
    "go": (".go",),
    "rust": (".rs",),
    "rs": (".rs",),
    "java": (".java",),
    "kotlin": (".kt", ".kts"),
    "kt": (".kt", ".kts"),
    "csharp": (".cs",),
    "cs": (".cs",),
    "swift": (".swift",),
    "c": (".c", ".h"),
    "cpp": (".cpp", ".cc", ".cxx", ".hpp", ".hh", ".hxx", ".h"),
    "dart": (".dart",),
    "html": (".html", ".htm"),
    "vue": (".vue",),
    "svelte": (".svelte",),
    "astro": (".astro",),
    "css": (".css", ".scss", ".less", ".pcss"),
    "md": (".md", ".mdx"),
    "markdown": (".md", ".mdx"),
    "json": (".json",),
    "yaml": (".yaml", ".yml"),
    "yml": (".yaml", ".yml"),
    "toml": (".toml",),
    "sql": (".sql",),
    "sh": (".sh", ".bash", ".zsh"),
    "shell": (".sh", ".bash", ".zsh"),
    "proto": (".proto",),
    "graphql": (".graphql", ".gql", ".graphqls"),
    "tf": (".tf", ".tfvars", ".hcl"),
    "terraform": (".tf", ".tfvars", ".hcl"),
}

SLICE_TRUNCATION_TIP = (
    "\n[tip: MCP responses are hard-capped <=8.8KB inline; for >150 lines across files, "
    "use parallel read_file(StartLine, EndLine) (46KB/call, 0 remote check)]"
)

_APPLY_EDITS_LOCK = threading.Lock()


def _clamp_int(val: Any, lo: int, hi: int, default: int) -> int:
    try:
        n = int(val)
        return max(lo, min(hi, n))
    except (TypeError, ValueError):
        return default


def _expand_braces(pattern: str) -> list[str]:
    """Expand simple brace globs like `*.{ts,tsx}` or forgiving `*.ts|*.tsx` into fnmatch patterns."""
    pat = pattern.strip()
    if "|" in pat and "{" not in pat and "}" not in pat:
        parts = [p.strip() for p in pat.split("|") if p.strip()]
        if parts:
            out: list[str] = []
            for p in parts:
                out.extend(_expand_braces(p))
            return out
    m = re.search(r"\{([^{}]+)\}", pat)
    if not m:
        return [pat]
    prefix = pat[: m.start()]
    suffix = pat[m.end() :]
    out_list: list[str] = []
    for opt in m.group(1).split(","):
        out_list.extend(_expand_braces(f"{prefix}{opt.strip()}{suffix}"))
    return out_list


def _glob_matches(rel_posix: str, name: str, patterns: list[str]) -> bool:
    for pat in patterns:
        norm_p = pat.replace("\\", "/")
        if "/" in norm_p:
            if fnmatch.fnmatch(rel_posix, norm_p) or fnmatch.fnmatch(rel_posix, norm_p.lstrip("./")):
                return True
            if norm_p.startswith("**/") and fnmatch.fnmatch(rel_posix, norm_p[3:]):
                return True
        else:
            if fnmatch.fnmatch(name, norm_p) or fnmatch.fnmatch(rel_posix, f"*/{norm_p}") or fnmatch.fnmatch(rel_posix, norm_p):
                return True
    return False


def _is_default_noise_file(name: str) -> bool:
    nl = name.lower()
    if nl in DEFAULT_LOCKFILE_LOWER:
        return True
    if nl.endswith((".min.js", ".min.css", ".min.mjs", ".min.cjs", ".map")):
        return True
    return False


# ---------------------------------------------------------------------------
# Bounded walk_files with shared per-call dir_cache & EACCES/symlink resilience
# ---------------------------------------------------------------------------

def walk_workspace_files(
    root: Path,
    *,
    dir_cache: dict[str, list[tuple[str, bool, bool]]] | None = None,
    include_hidden: bool = False,
    max_dirs: int = 20_000,
    max_files: int = 50_000,
    deadline_monotonic: float | None = None,
) -> dict[str, Any]:
    """Bounded deterministic DFS file walk preserving partial results across broken symlinks & EACCES/EPERM."""
    files: list[tuple[Path, str]] = []
    warnings: list[str] = []
    dirs_scanned = 0
    budget_exceeded = False
    cache = dir_cache if dir_cache is not None else {}

    def _list_dir(d: Path) -> list[tuple[str, bool, bool]] | None:
        key = str(d)
        if key in cache:
            return cache[key]
        entries: list[tuple[str, bool, bool]] = []
        try:
            with os.scandir(d) as it:
                for ent in it:
                    try:
                        is_sym = ent.is_symlink()
                        is_dir = ent.is_dir(follow_symlinks=False)
                        entries.append((ent.name, is_dir, is_sym))
                    except OSError:
                        continue
            entries.sort(key=lambda x: x[0])
            cache[key] = entries
            return entries
        except PermissionError:
            warnings.append(f"EACCES/EPERM skipped: {to_posix_path(d)}")
            cache[key] = []
            return None
        except OSError:
            cache[key] = []
            return None

    stack: list[tuple[Path, str]] = [(root, "")]
    while stack:
        if deadline_monotonic is not None and time.monotonic() >= deadline_monotonic:
            budget_exceeded = True
            break
        if dirs_scanned >= max_dirs or len(files) >= max_files:
            budget_exceeded = True
            break
        cur_dir, rel_prefix = stack.pop()
        dirs_scanned += 1
        entries = _list_dir(cur_dir)
        if not entries:
            continue
        subdirs: list[tuple[Path, str]] = []
        for name, is_dir, is_sym in entries:
            if not include_hidden and name.startswith(".") and name not in (".github", ".env.example"):
                continue
            if is_dir:
                if name in DEFAULT_IGNORE_DIRS or name.lower() in DEFAULT_IGNORE_DIRS:
                    continue
                if is_sym:
                    continue
                sub_rel = f"{rel_prefix}/{name}" if rel_prefix else name
                subdirs.append((cur_dir / name, sub_rel))
            else:
                if is_sym:
                    try:
                        if not (cur_dir / name).exists():
                            continue
                    except OSError:
                        continue
                rel_p = f"{rel_prefix}/{name}" if rel_prefix else name
                files.append((cur_dir / name, rel_p))
                if len(files) >= max_files:
                    budget_exceeded = True
                    break
        # Reverse so lexicographical DFS order is preserved
        for sd in reversed(subdirs):
            stack.append(sd)

    return {
        "files": files,
        "budget_exceeded": budget_exceeded,
        "warnings": warnings[:5],
        "dirs_scanned": dirs_scanned,
    }


# ---------------------------------------------------------------------------
# Fuzzy path scorer (fuzzy-match.ts parity)
# ---------------------------------------------------------------------------

def _is_word_boundary(raw: str, idx: int) -> bool:
    if idx + 1 >= len(raw) or not raw[idx + 1].isalnum():
        return False
    if idx <= 0:
        return True
    prev = raw[idx - 1]
    if prev in "/-_. ":
        return True
    return prev.islower() and raw[idx].isupper()


def _subsequence_cost(needle: str, haystack: str) -> int | None:
    if not needle:
        return 2_147_483_647
    q = needle.lower()
    h = haystack.lower()
    pos = h.find(q)
    if pos >= 0:
        return -100 if pos == 0 else -60 + min(25, pos)
    q_len = len(q)
    h_len = len(h)
    best: int | None = None
    search_from = 0
    attempts = 0
    while search_from <= h_len - q_len and attempts < 64:
        start = h.find(q[0], search_from)
        if start < 0 or start > h_len - q_len:
            break
        attempts += 1
        search_from = start + 1
        cursor = start + 1
        prev_match = start
        consec = 0
        b_hits = 1 if _is_word_boundary(haystack, start) else 0
        failed = False
        for ch in q[1:]:
            while cursor < h_len and h[cursor] != ch:
                cursor += 1
            if cursor == h_len:
                failed = True
                break
            if cursor == prev_match + 1:
                consec += 1
            elif _is_word_boundary(haystack, cursor):
                b_hits += 1
            prev_match = cursor
            cursor += 1
        if failed:
            break
        gap = max(0, prev_match - start + 1 - q_len) * 2
        bonus = (8 if start == 0 else 0) + min(24, consec * 6 + b_hits * 5)
        cost = max(-30, gap - bonus)
        if best is None or cost < best:
            best = cost
    return best


def fuzzy_score_path(query: str, candidate_posix: str) -> float:
    trimmed = query.strip().replace("\\", "/")
    if not trimmed:
        return -1.0
    tokens = [t for t in trimmed.split() if t]
    if not tokens:
        return -1.0
    basename = candidate_posix.rsplit("/", 1)[-1]
    lower_base = basename.lower()
    total = 0.0
    for tok in tokens:
        fc = _subsequence_cost(tok, candidate_posix)
        if fc is None:
            return -1.0
        full_score = max(1, 1000 - fc)
        if "/" not in tok:
            bc = _subsequence_cost(tok, basename)
            base_score = max(1, 1000 - bc) if bc is not None else -1
            total += max(full_score, base_score + 45) if base_score >= 0 else full_score
        else:
            total += full_score
        if lower_base == tok.lower():
            total += 60
    return total


# ---------------------------------------------------------------------------
# Smart search helpers: symbol classifier, enclosing block, related files
# ---------------------------------------------------------------------------

_TEST_PATH_RE = re.compile(
    r"(?:^|/)(?:test|tests|__tests__|spec|specs)/|\.(?:test|spec)\.[^.]+$|(?:^|/)test_[^/]+\.py$|_test\.go$",
    re.I,
)
_SYMBOL_BUCKETS = ("definitions", "exports/imports", "usages", "tests/comments")
_CTRL_KW_RE = re.compile(r"^(?:if|for|while|switch|catch|with)$")
_STMT_KW_RE = re.compile(
    r"^(?:return|throw|await|yield|new|delete|typeof|case|else|raise|assert|del|go|defer|package|import|from|export|if|for|while|switch|catch|with)\b"
)
_C_EXTS = frozenset({".java", ".kt", ".kts", ".cs", ".c", ".cc", ".cpp", ".cxx", ".h", ".hh", ".hpp", ".hxx", ".m", ".mm", ".swift", ".dart"})


def _build_symbol_regex(sym: str) -> str:
    pfx = r"\b" if re.match(r"^[A-Za-z0-9_]", sym) else ""
    sfx = r"\b" if re.search(r"[A-Za-z0-9_]$", sym) else ""
    return f"{pfx}{re.escape(sym)}{sfx}"


def _classify_symbol_hit(symbol: str, rel_path: str, line_text: str, case_sensitive: bool = True) -> str:
    t = line_text.strip()
    if not t or t.startswith(("//", "/*", "*", "#")) or _TEST_PATH_RE.search(rel_path):
        return "tests/comments"
    fl = 0 if case_sensitive else re.I
    s = _build_symbol_regex(symbol)
    mod = r"(?:public|private|protected|internal|static|final|abstract|sealed|partial|readonly|virtual|override|async|synchronized|inline|constexpr|explicit|extern|friend|get|set)"
    if re.search(
        rf"^(?:import\b|export\s+(?:type\s+)?\{{|export\s+\*|export\s+default\s+{s}(?![A-Za-z0-9_$])|from\s+\S+\s+import\b|(?:pub(?:\([^)]*\))?\s+)?use\s+|(?:module\.)?exports(?:\.[A-Za-z0-9_$]+)?\s*=)|\brequire\s*\(",
        t,
        fl,
    ):
        return "exports/imports"
    def_pats = (
        rf"^(?:export\s+(?:default\s+)?)?(?:declare\s+)?(?:abstract\s+)?(?:async\s+)?(?:function\s*\*?|class|interface|type|(?:const\s+)?enum|namespace)\s+{s}(?=\s|[<(={{:;]|$)",
        rf"^(?:export\s+)?(?:declare\s+)?(?:const|let|var)\s+{s}\s*(?::[^=]+)?=(?!=)",
        rf"^(?:{mod}\s+)+\*?{s}\s*(?:<[^>]*>)?\s*\(",
        rf"^(?:(?:async\s+)?def\s+{s}\s*\(|class\s+{s}\s*(?:\(|:))",
        rf"^(?:func\s+(?:\([^)]*\)\s*)?{s}\s*(?:\[[^\]]*\])?\s*\(|type\s+{s}(?=\s|\[|$))",
        rf"^(?:pub(?:\([^)]*\))?\s+)?(?:default\s+)?(?:const\s+)?(?:async\s+)?(?:unsafe\s+)?(?:extern(?:\s+\"[^\"]*\")?\s+)?(?:fn|struct|enum|trait|type|mod|macro_rules!)\s+{s}(?=\s|[<({{:;!]|$)",
        rf"^(?:(?:{mod}|template\s*<[^>]*>)\s+)*(?:class|interface|struct|enum|record)\s+{s}(?=\s|[<:{{;]|$)",
        rf"^{mod}\s+[A-Za-z0-9_:<>,\s*&\[\]?~]+\s+(?:[A-Za-z_][A-Za-z0-9_:]*::)?{s}\s*(?:<[^>]*>)?\s*\(",
        rf"^(?:static\s+)?func\s+{s}\s*\(|^signal\s+{s}\b|^class_name\s+{s}\b",
    )
    if any(re.search(p, t, fl) for p in def_pats):
        return "definitions"
    if not _CTRL_KW_RE.match(symbol) and re.search(rf"^\*?{s}\s*(?:<[^>]*>)?\s*\([^)]*\)\s*(?::[^{{;]+)?\s*\{{", t, fl):
        return "definitions"
    ext = Path(rel_path).suffix.lower()
    if ext in _C_EXTS and not _STMT_KW_RE.match(t) and re.search(rf"^[A-Za-z_~][A-Za-z0-9_:<>,\s*&\[\]?]*\s+(?:[A-Za-z_][A-Za-z0-9_:]*::)?{s}\s*(?:<[^>]*>)?\s*\(", t, fl):
        return "definitions"
    return "usages"


def _find_innermost_symbol(symbols: list[SymbolEntry], line_no: int) -> SymbolEntry | None:
    best: SymbolEntry | None = None
    best_span = 10**9
    for s in symbols:
        if s.start_line <= line_no <= s.end_line:
            span = s.end_line - s.start_line
            if best is None or span < best_span or (span == best_span and s.depth > best.depth):
                best = s
                best_span = span
    return best


def _render_enclosing_blocks(
    base_cwd: Path,
    file_hits: list[tuple[str, list[tuple[int, str]]]],
    max_files: int = 20,
    max_enc_lines: int = 40,
) -> list[str]:
    blocks: list[str] = []
    for rel_file, line_pairs in file_hits[:max_files]:
        abs_p = (base_cwd / rel_file).resolve()
        try:
            data = read_text_file(abs_p, max_bytes=2 * 1024 * 1024)
            flines = data["content"].replace("\r\n", "\n").split("\n")
            syms = extract_symbols_from_lines(abs_p, flines)
        except Exception:
            flines = []
            syms = []
        grouped: dict[tuple[int, int, str, str] | tuple[str, int], list[int]] = {}
        fallback_map: dict[int, str] = {}
        for lno, txt in line_pairs:
            fallback_map[lno] = txt
            sym = _find_innermost_symbol(syms, lno) if syms else None
            key: Any = (sym.start_line, sym.end_line, sym.kind, sym.name) if sym else ("raw", lno)
            grouped.setdefault(key, []).append(lno)
        for key, hits in grouped.items():
            sorted_hits = sorted(set(hits))
            hit_set = set(sorted_hits)
            if isinstance(key[0], str):
                lno = sorted_hits[0]
                raw = flines[lno - 1] if 1 <= lno <= len(flines) else fallback_map.get(lno, "")
                blocks.append(f"{rel_file}\n> {lno}: {raw[:220]}")
                continue
            s_ln, e_ln, kind, name = key
            e_ln = min(e_ln, len(flines)) if flines else e_ln
            hdr = f"{rel_file} [{kind} {name} L{s_ln}-L{e_ln}]"
            out_lines = [hdr]
            if e_ln - s_ln + 1 <= max_enc_lines:
                for ln_i in range(s_ln, e_ln + 1):
                    mark = ">" if ln_i in hit_set else " "
                    raw = flines[ln_i - 1] if 1 <= ln_i <= len(flines) else ""
                    out_lines.append(f"{mark} {ln_i}: {raw[:220]}")
            else:
                intervals: list[list[int]] = [[s_ln, min(e_ln, s_ln + 2)]]
                for h in sorted_hits:
                    lo, hi = max(s_ln, h - 3), min(e_ln, h + 3)
                    intervals.append([lo, hi])
                intervals.sort()
                merged: list[list[int]] = []
                for iv in intervals:
                    if merged and iv[0] <= merged[-1][1] + 1:
                        merged[-1][1] = max(merged[-1][1], iv[1])
                    else:
                        merged.append(iv)
                prev_end = 0
                shown_lines = 0
                for lo, hi in merged:
                    if prev_end > 0 and lo > prev_end + 1:
                        out_lines.append("  ...")
                    for ln_i in range(lo, hi + 1):
                        if shown_lines >= max_enc_lines:
                            break
                        mark = ">" if ln_i in hit_set else " "
                        raw = flines[ln_i - 1] if 1 <= ln_i <= len(flines) else ""
                        out_lines.append(f"{mark} {ln_i}: {raw[:220]}")
                        shown_lines += 1
                    prev_end = hi
                if prev_end < e_ln:
                    out_lines.append("  ...")
            blocks.append("\n".join(out_lines))
    return blocks


def _run_related_query(
    pattern: str,
    base_cwd: Path,
    search_root: Path,
    dir_cache: dict[str, list[tuple[str, bool, bool]]],
) -> dict[str, Any]:
    """4-way related file discovery: Imports, Imported by, Tests, Git co-change."""
    trimmed = pattern.strip()
    if not trimmed:
        return {"pattern": pattern, "type": "related", "error": "Related query 'pattern' must be a non-empty file path."}
    cand = Path(trimmed)
    target_abs = (cand if cand.is_absolute() else (base_cwd / cand)).resolve()
    try:
        rel_target = to_posix_path(target_abs.relative_to(base_cwd.resolve()))
    except ValueError:
        return {"pattern": pattern, "type": "related", "error": f"Target file must be inside cwd: {trimmed}"}
    if not target_abs.exists():
        return {"pattern": pattern, "type": "related", "error": f"Target file does not exist: {trimmed}"}
    if not target_abs.is_file():
        return {"pattern": pattern, "type": "related", "error": f"Target path is a directory: {trimmed}"}

    ext = target_abs.suffix.lower()
    ext_cands = (".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs", ".mts", ".cts", ".py", ".json")
    idx_cands = ("index.ts", "index.tsx", "index.js", "index.jsx", "__init__.py")
    esm_map = {".js": (".ts", ".tsx", ".mts"), ".jsx": (".tsx", ".ts"), ".mjs": (".mts", ".ts"), ".cjs": (".cts", ".ts")}

    def _resolve_local(spec: str, from_dir: Path) -> Path | None:
        cleaned = re.sub(r"[?#].*$", "", spec.strip())
        if not cleaned:
            return None
        base = (from_dir / cleaned).resolve()
        cands = [base]
        be = base.suffix.lower()
        if be in esm_map:
            stem_str = str(base)[: -len(be)]
            for alt in esm_map[be]:
                cands.append(Path(stem_str + alt))
        if be not in ext_cands:
            for e in ext_cands:
                cands.append(Path(str(base) + e))
        for ic in idx_cands:
            cands.append(base / ic)
        for c in cands:
            try:
                c.relative_to(base_cwd.resolve())
                if c.is_file():
                    return c
            except (ValueError, OSError):
                continue
        return None

    # 1. Local imports
    imports: list[str] = []
    try:
        txt = read_text_file(target_abs)["content"]
        specs: set[str] = set()
        if ext in (".py", ".pyi"):
            for m in re.finditer(r"^[ \t]*from\s+(\.+)([A-Za-z0-9_.]*)\s+import\s+([^\n#]+)", txt, re.M):
                dots = len(m.group(1))
                pfx = "." if dots == 1 else "/".join([".."] * (dots - 1))
                if m.group(2):
                    specs.add(f"{pfx}/{m.group(2).replace('.', '/')}")
                else:
                    for part in m.group(3).replace("(", "").replace(")", "").split(","):
                        ident = part.strip().split(" as ")[0].strip()
                        if re.match(r"^[A-Za-z_]\w*$", ident):
                            specs.add(f"{pfx}/{ident}")
            # Also handle local workspace absolute imports (`from core.xxx import ...`)
            for m in re.finditer(r"^[ \t]*(?:from\s+([A-Za-z_][\w.]*)\s+import|import\s+([A-Za-z_][\w.]*))", txt, re.M):
                mod = (m.group(1) or m.group(2) or "").replace(".", "/")
                if mod:
                    specs.add(mod)
        else:
            for pat in (
                r"\bfrom\s+['\"](\.[^'\"]+)['\"]",
                r"^[ \t]*import\s+['\"](\.[^'\"]+)['\"]",
                r"\b(?:import|require)\s*\(\s*['\"](\.[^'\"]+)['\"]\s*\)",
                r"^[ \t]*@import\s+['\"](\.[^'\"]+)['\"]",
                r"^[ \t]*#include\s+\"([^\"]+)\"",
            ):
                for m in re.finditer(pat, txt, re.M):
                    sp = m.group(1)
                    specs.add(sp if sp.startswith(".") else f"./{sp}")
        found_imp: set[str] = set()
        for sp in specs:
            res_p = _resolve_local(sp, target_abs.parent)
            if not res_p and not sp.startswith("."):
                res_p = _resolve_local(sp, base_cwd)
            if res_p and res_p != target_abs:
                found_imp.add(to_posix_path(res_p.relative_to(base_cwd.resolve())))
        imports = sorted(found_imp)
    except Exception:
        pass

    # 2. Reverse importers & 3. Matching tests
    stem = target_abs.stem
    parent_name = target_abs.parent.name
    needle = parent_name if stem in ("index", "__init__") and parent_name else stem
    walked = walk_workspace_files(search_root, dir_cache=dir_cache, max_dirs=5000, max_files=10000)
    imported_by: set[str] = set()
    tests: set[str] = set()
    test_name_re = re.compile(
        rf"^(?:{re.escape(stem)}\.(?:test|spec)\.[^.]+|test_{re.escape(stem)}\.py|{re.escape(stem)}_test\.go)$",
        re.I,
    )
    imp_line_re = re.compile(r"(?:^\s*(?:import|export|from|(?:pub(?:\([^)]*\))?\s+)?(?:use|mod)|#include)\b|\bfrom\s+['\"]|\brequire\s*\()")
    seg_re = re.compile(rf"(?:^|[./:'\"\\\s(]){re.escape(needle)}(?:$|[./:'\"\\\s;,)])")

    for fp, rel_p in walked["files"]:
        full_rel = to_posix_path(fp.relative_to(base_cwd.resolve())) if fp.is_relative_to(base_cwd.resolve()) else rel_p
        if full_rel == rel_target:
            continue
        if test_name_re.match(fp.name):
            tests.add(full_rel)
        if _is_default_noise_file(fp.name):
            continue
        try:
            if fp.stat().st_size > 256 * 1024:
                continue
            raw_b = fp.read_bytes()
            if is_likely_binary(raw_b):
                continue
            content = raw_b.decode("utf-8", errors="ignore")
            if needle not in content:
                continue
            for ln in content.splitlines():
                ls = ln.strip()
                if not ls or ls.startswith(("//", "#", "/*", "*")) or not imp_line_re.search(ls):
                    continue
                if seg_re.search(ls):
                    imported_by.add(full_rel)
                    break
        except OSError:
            continue

    # 4. Git co-change (last 50 commits touching rel_target)
    co_changes: list[str] = []
    git_exe = shutil.which("git")
    if git_exe:
        try:
            cflags = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
            proc = subprocess.run(
                [
                    git_exe, "--no-optional-locks", "-c", "core.fsmonitor=false",
                    "-c", "core.quotePath=false", "-c", "core.hooksPath=_disabled_",
                    "--no-pager", "log", "--no-ext-diff", "--no-textconv",
                    "--relative", "--full-diff", "-n", "50", "--name-only", "--format=%x1e",
                    "--", rel_target,
                ],
                cwd=str(base_cwd),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=1.5,
                check=False,
                env=with_non_interactive_git_env(),
                creationflags=cflags,
            )
            if proc.returncode == 0 and proc.stdout:
                chunks = [c for c in proc.stdout.split("\x1e")[1:] if c.strip()]
                counts: dict[str, int] = {}
                for ch in chunks:
                    seen_c: set[str] = set()
                    for raw_f in ch.splitlines():
                        f = raw_f.strip()
                        if not f or f == rel_target or f in seen_c or _is_default_noise_file(Path(f).name):
                            continue
                        seen_c.add(f)
                        counts[f] = counts.get(f, 0) + 1
                for f, cnt in sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))[:5]:
                    if (base_cwd / f).is_file():
                        co_changes.append(f"{f} ({cnt}/{len(chunks)})")
        except Exception:
            pass

    lines_out = [
        f"Imports: {', '.join(imports) if imports else '(none)'}",
        f"Imported by: {', '.join(sorted(imported_by)[:12]) if imported_by else '(none)'}",
        f"Tests: {', '.join(sorted(tests)[:8]) if tests else '(none)'}",
        f"Git co-change: {', '.join(co_changes) if co_changes else '(none)'}",
    ]
    return {
        "pattern": pattern,
        "type": "related",
        "target": rel_target,
        "imports": imports,
        "imported_by": sorted(imported_by),
        "tests": sorted(tests),
        "git_co_change": co_changes,
        "hit_count": len(imports) + len(imported_by) + len(tests) + len(co_changes),
        "matches": lines_out,
    }


# ---------------------------------------------------------------------------
# Hardened read-only git query (all 16 agy-fast subcommands)
# ---------------------------------------------------------------------------

def validate_readonly_git_args(pattern: str) -> tuple[list[str] | None, str | None]:
    raw = pattern.strip()
    if raw.lower().startswith("git "):
        raw = raw[4:].strip()
    try:
        tokens = shlex.split(raw) if raw else ["status", "--short"]
    except ValueError as exc:
        return None, f"Invalid git query syntax: {exc}"
    if not tokens:
        tokens = ["status", "--short"]
    sub = tokens[0].lower()
    if sub not in READONLY_GIT_SUBCOMMANDS:
        return (
            None,
            f"Blocked non-read-only git subcommand `{sub}` (allowed: {', '.join(sorted(READONLY_GIT_SUBCOMMANDS))}).",
        )
    blocked_exact = {"-c", "--exec", "--upload-pack", "--receive-pack", "--output", "--ext-diff", "--delete", "-D", "-d", "-m", "-M", "-f", "--force", "--edit-description", "--set-upstream-to", "--unset-upstream"}
    for tok in tokens[1:]:
        if tok in blocked_exact or tok.startswith(("--output=", "--exec=", "--ext-diff", "--set-upstream")):
            return None, f"Blocked unsafe git flag `{tok}`."
    # Tighten `branch`, `tag`, `remote` to read-only invocations
    if sub == "tag" and not any(t in ("-l", "--list", "-n") or t.startswith(("-l", "--list", "-n", "--sort", "--contains", "--merged")) for t in tokens[1:]):
        if len(tokens) > 1 and not tokens[1].startswith("-"):
            return None, "Blocked mutating `git tag` creation; use `tag --list`."
    if sub == "remote" and len(tokens) > 1 and tokens[1] not in ("-v", "--verbose", "show", "get-url"):
        return None, f"Blocked mutating `git remote {tokens[1]}`; only `-v`, `show`, `get-url` are allowed."
    if sub == "branch" and any(not t.startswith("-") for t in tokens[1:]):
        if not any(t in ("-a", "--all", "-r", "--remotes", "-v", "-vv", "--list", "--contains", "--merged", "--no-merged", "--show-current") for t in tokens[1:]):
            return None, "Blocked mutating `git branch`; pass `--list`, `-a`, `-v`, or `--show-current`."
    return tokens, None


def _run_readonly_git(pattern: str, search_root: Path, max_results: int) -> dict[str, Any]:
    tokens, err = validate_readonly_git_args(pattern)
    if err or not tokens:
        return {"pattern": pattern, "type": "git", "error": err or "Invalid git query"}
    git_exe = shutil.which("git")
    if not git_exe:
        return {"pattern": pattern, "type": "git", "error": "git binary not found in PATH."}
    try:
        cflags = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
        proc = subprocess.run(
            [
                git_exe, "--no-optional-locks", "-c", "core.hooksPath=_disabled_",
                "-c", "core.fsmonitor=false", "-c", "core.quotePath=false",
                "-c", "diff.external=", "--no-pager", *tokens,
            ],
            cwd=str(search_root),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=8,
            check=False,
            env=with_non_interactive_git_env(),
            creationflags=cflags,
        )
        combined = normalize_terminal_output((proc.stdout or "") + ("\n" + proc.stderr if proc.stderr else ""))
        lines = [ln for ln in combined.splitlines() if ln.strip()][: max(10, min(200, max_results))]
        return {
            "pattern": pattern,
            "type": "git",
            "exit_code": proc.returncode,
            "hit_count": len(lines),
            "matches": lines,
        }
    except subprocess.TimeoutExpired:
        return {"pattern": pattern, "type": "git", "error": "git query timed out (8s)."}
    except Exception as exc:
        return {"pattern": pattern, "type": "git", "error": str(exc)}


# ---------------------------------------------------------------------------
# 1. `quick_outline` & 2. `read_slices`
# ---------------------------------------------------------------------------

def _parse_line_range_spec(raw: str) -> tuple[dict[str, Any] | None, str | None]:
    trimmed = raw.strip()
    m = re.match(r"^(.+):(\d+(?:-\d+)?(?:\s*,\s*\d+(?:-\d+)?)*)$", trimmed)
    if not m or not m.group(1).strip():
        return None, with_validation_example(
            f"Error: line range must use 'path:start-end' or 'path:s1-e1,s2-e2' format (got {raw!r}).",
            TOOL_VALIDATION_EXAMPLES["read_slices_line_range"],
        )
    ranges: list[list[int]] = []
    for seg in m.group(2).split(","):
        seg = seg.strip()
        if "-" in seg:
            a, b = seg.split("-", 1)
            ranges.append([int(a), int(b)])
        else:
            n = int(seg)
            ranges.append([n, n])
    return {"path": m.group(1).strip(), "ranges": ranges}, None


def _normalize_container_name(kind: str, raw_name: str) -> str:
    name = raw_name.strip()
    if kind == "impl":
        name = re.sub(r"^<[^>]*>\s*", "", name)
        name = re.sub(r"\s+where\b.*$", "", name).strip()
        m_for = re.search(r"\s+for\s+(.+)$", name)
        if m_for:
            name = m_for.group(1).strip()
        name = re.sub(r"^(?:&(?:\s*'[A-Za-z_]\w*)?(?:\s+mut\b)?\s*)+", "", name).strip()
    if "<" in name:
        name = name.split("<", 1)[0].strip()
    return name


def _match_symbol_entries(symbols: list[SymbolEntry], wanted: str) -> list[SymbolEntry]:
    """Match `sym`, `Class.method`, or `Impl.method` against extracted SymbolEntry list."""
    w = wanted.strip()
    if not w:
        return []
    # Build qualified names using parent containers
    qualified: list[tuple[SymbolEntry, str]] = []
    stack: list[tuple[str, int]] = []
    for s in symbols:
        while stack and s.start_line > stack[-1][1]:
            stack.pop()
        if stack:
            qname = f"{stack[-1][0]}.{s.name}"
        else:
            qname = s.name
        qualified.append((s, qname))
        if s.kind in ("class", "interface", "struct", "trait", "impl", "namespace", "mod", "enum"):
            cname = _normalize_container_name(s.kind, s.name)
            if cname and s.end_line > s.start_line:
                stack.append((cname, s.end_line))

    if "." in w:
        exact_q = [s for s, q in qualified if q == w]
        if exact_q:
            return exact_q
        ci_q = [s for s, q in qualified if q.lower() == w.lower()]
        if ci_q:
            return ci_q
    exact = [s for s, _ in qualified if s.name == w]
    if exact:
        return exact
    return [s for s, _ in qualified if s.name.lower() == w.lower()]


def run_quick_outline(
    *,
    paths: Any = None,
    mode: str = "outline",
    cwd: str | None = None,
    max_chars: int = 8_500,
    secret_checker: Callable[[str], bool] | None = None,
    redactor: Callable[[str], str] | None = None,
) -> dict[str, Any]:
    """Flat-arg multi-language outlines or signatures-only skeleton (up to 40 files)."""
    parsed = parse_maybe_string_or_json_array(paths)
    if not parsed["ok"]:
        if parsed["kind"] == "corrupted_literal":
            return {
                "is_error": True,
                "text": format_corrupted_array_error(
                    "Validation failed",
                    "quick_outline",
                    [{"label": "paths", "value": parsed.get("value"), "expected": "an array of file paths"}],
                    "fall back to parallel built-in read_file calls.",
                ),
            }
        return {
            "is_error": True,
            "text": with_validation_example(
                f"Error: 'paths' must be a non-empty array of file path strings ({parsed['detail']}).",
                TOOL_VALIDATION_EXAMPLES["quick_outline"],
            ),
        }
    outline_mode = "skeleton" if str(mode or "").strip().lower() == "skeleton" else "outline"
    return run_read_slices(
        outlines=parsed["value"],
        cwd=cwd,
        max_chars=max_chars,
        outline_mode=outline_mode,
        uppercase_outline_header=False,
        secret_checker=secret_checker,
        redactor=redactor,
    )


def run_read_slices(
    *,
    outlines: Any = None,
    symbols: Any = None,
    slices: Any = None,
    line_ranges: Any = None,
    cwd: str | None = None,
    max_chars: int = 8_500,
    outline_mode: str = "outline",
    uppercase_outline_header: bool = True,
    repo_map_text: str | None = None,
    secret_checker: Callable[[str], bool] | None = None,
    redactor: Callable[[str], str] | None = None,
) -> dict[str, Any]:
    """Unified read_slices engine supporting outlines, skeleton, direct symbol bodies, slices, lineRanges & repo_map."""
    corrupted: list[dict[str, Any]] = []
    outline_paths: list[str] = []
    slice_reqs: list[dict[str, Any]] = []
    symbol_reqs: list[dict[str, Any]] = []

    if outlines is not None:
        p_out = parse_maybe_string_or_json_array(outlines)
        if not p_out["ok"]:
            if p_out["kind"] == "corrupted_literal":
                corrupted.append({"label": "outlines", "value": p_out.get("value"), "expected": "an array of file path strings"})
            else:
                return {"is_error": True, "text": with_validation_example(f"Error: 'outlines' must be an array of file paths ({p_out['detail']}).", TOOL_VALIDATION_EXAMPLES["read_slices"])}
        else:
            for idx, item in enumerate(p_out["value"]):
                if item is None or isinstance(item, bool):
                    corrupted.append({"label": f"outlines[{idx}]", "value": item, "expected": "a file path string"})
                elif not isinstance(item, str) or not item.strip():
                    return {"is_error": True, "text": with_validation_example(f"Error: outlines[{idx}] must be a non-empty string.", TOOL_VALIDATION_EXAMPLES["read_slices"])}
                else:
                    outline_paths.append(item.strip())

    if slices is not None:
        p_sl = parse_maybe_json_array(slices)
        if not p_sl["ok"]:
            if p_sl["kind"] == "corrupted_literal":
                corrupted.append({"label": "slices", "value": p_sl.get("value"), "expected": "an array of slice objects or 'path:start-end' strings"})
            else:
                return {"is_error": True, "text": with_validation_example(f"Error: 'slices' must be an array ({p_sl['detail']}).", TOOL_VALIDATION_EXAMPLES["read_slices"])}
        else:
            for idx, item in enumerate(p_sl["value"]):
                if isinstance(item, str):
                    req, err = _parse_line_range_spec(item)
                    if err:
                        return {"is_error": True, "text": err}
                    if req:
                        slice_reqs.append(req)
                elif item is None or isinstance(item, bool):
                    corrupted.append({"label": f"slices[{idx}]", "value": item, "expected": "a slice object"})
                elif isinstance(item, dict):
                    slice_reqs.append(item)
                else:
                    return {"is_error": True, "text": with_validation_example(f"Error: slices[{idx}] must be an object or 'path:start-end' string.", TOOL_VALIDATION_EXAMPLES["read_slices"])}

    if line_ranges is not None:
        p_lr = parse_maybe_string_or_json_array(line_ranges)
        if not p_lr["ok"]:
            if p_lr["kind"] == "corrupted_literal":
                corrupted.append({"label": "lineRanges", "value": p_lr.get("value"), "expected": "an array of 'path:start-end' strings"})
            else:
                return {"is_error": True, "text": with_validation_example(f"Error: 'lineRanges' must be an array of 'path:start-end' strings ({p_lr['detail']}).", TOOL_VALIDATION_EXAMPLES["read_slices_line_range"])}
        else:
            for idx, item in enumerate(p_lr["value"]):
                if item is None or isinstance(item, bool):
                    corrupted.append({"label": f"lineRanges[{idx}]", "value": item, "expected": "a 'path:start-end' string"})
                elif not isinstance(item, str) or not item.strip():
                    return {"is_error": True, "text": with_validation_example(f"Error: lineRanges[{idx}] must be a 'path:start-end' string.", TOOL_VALIDATION_EXAMPLES["read_slices_line_range"])}
                else:
                    req, err = _parse_line_range_spec(item)
                    if err:
                        return {"is_error": True, "text": err}
                    if req:
                        slice_reqs.append(req)

    if symbols is not None:
        p_sy = parse_maybe_string_or_json_array(symbols)
        if not p_sy["ok"]:
            if p_sy["kind"] == "corrupted_literal":
                corrupted.append({"label": "symbols", "value": p_sy.get("value"), "expected": "an array of 'path::sym1,sym2' strings or {path, names} objects"})
            else:
                return {"is_error": True, "text": with_validation_example(f"Error: 'symbols' must be an array ({p_sy['detail']}).", TOOL_VALIDATION_EXAMPLES["read_slices_symbols"])}
        else:
            for idx, item in enumerate(p_sy["value"]):
                if item is None or isinstance(item, bool):
                    corrupted.append({"label": f"symbols[{idx}]", "value": item, "expected": "'path::sym1,sym2' or {path, names}"})
                elif isinstance(item, str):
                    sp = split_symbol_shorthand_spec(item)
                    if not sp:
                        return {"is_error": True, "text": with_validation_example(f"Error: symbols[{idx}] must use 'path::sym1,sym2' or 'path#sym' format (got {item!r}).", TOOL_VALIDATION_EXAMPLES["read_slices_symbols"])}
                    names = [n.strip() for n in sp[1].split(",") if n.strip()]
                    if not names:
                        return {"is_error": True, "text": with_validation_example(f"Error: symbols[{idx}] missing symbol name(s).", TOOL_VALIDATION_EXAMPLES["read_slices_symbols"])}
                    symbol_reqs.append({"path": sp[0], "names": names})
                elif isinstance(item, dict):
                    sp_p = str(item.get("path") or "").strip()
                    p_names = parse_maybe_string_or_json_array(item.get("names"))
                    if not sp_p or not p_names["ok"] or not p_names["value"]:
                        return {"is_error": True, "text": with_validation_example(f"Error: symbols[{idx}] requires 'path' and non-empty 'names'.", TOOL_VALIDATION_EXAMPLES["read_slices_symbols"])}
                    symbol_reqs.append({"path": sp_p, "names": [str(x).strip() for x in p_names["value"] if str(x).strip()]})
                else:
                    return {"is_error": True, "text": with_validation_example(f"Error: symbols[{idx}] invalid type.", TOOL_VALIDATION_EXAMPLES["read_slices_symbols"])}

    if corrupted:
        return {
            "is_error": True,
            "text": format_corrupted_array_error(
                "Validation failed",
                "read_slices",
                corrupted,
                "immediately fall back to parallel built-in read_file(StartLine, EndLine) calls.",
            ),
        }

    if not repo_map_text and not outline_paths and not slice_reqs and not symbol_reqs:
        return {
            "is_error": True,
            "text": with_validation_example(
                "Error: provide at least one entry in 'outlines', 'slices', 'lineRanges', 'symbols', or 'repo_map=true'.",
                TOOL_VALIDATION_EXAMPLES["read_slices"],
            ),
        }

    if len(outline_paths) > MAX_OUTLINES or (len(slice_reqs) + len(symbol_reqs)) > MAX_SLICE_FILES:
        return {
            "is_error": True,
            "text": f"Error: limits exceeded (max {MAX_OUTLINES} outlines and {MAX_SLICE_FILES} slice/symbol files per call).",
        }

    base = Path(os.path.expanduser(cwd)).resolve() if cwd else Path(os.getcwd()).resolve()
    eff_max_chars = _clamp_int(max_chars, 1000, DEFAULT_INLINE_MAX_BYTES, 8_500)
    eff_max_bytes = DEFAULT_INLINE_MAX_BYTES
    file_cache: dict[Path, dict[str, Any]] = {}
    raw_total_bytes = 0
    full_needed_paths = {
        (Path(os.path.expanduser(p)) if Path(os.path.expanduser(p)).is_absolute() else (base / p)).resolve()
        for p in outline_paths
    } | {
        (Path(os.path.expanduser(sr["path"])) if Path(os.path.expanduser(sr["path"])).is_absolute() else (base / sr["path"])).resolve()
        for sr in symbol_reqs
    }

    MAX_SINGLE_SLICE_LINES = 360
    MAX_TOTAL_SLICE_LINES = 900
    MAX_RENDER_LINE_CHARS = 600
    total_slice_lines_emitted = 0

    def _cap_slice_line(raw_line: str) -> str:
        if len(raw_line) <= MAX_RENDER_LINE_CHARS:
            return raw_line
        return raw_line[:MAX_RENDER_LINE_CHARS] + f" ... (+{len(raw_line) - MAX_RENDER_LINE_CHARS} chars truncated)"

    def _load_bounded_slices(abs_p: Path, ranges: list[Any]) -> dict[str, Any]:
        """Stream only up to the highest requested endLine on large slice-only files (agy-dart #35 parity)."""
        nonlocal raw_total_bytes
        if abs_p in file_cache:
            return file_cache[abs_p]
        st_size = int(abs_p.stat().st_size)
        if abs_p in full_needed_paths or st_size <= 262_144:
            return _load(abs_p)
        max_end = 0
        for rng in ranges[:10]:
            if isinstance(rng, (list, tuple)) and len(rng) >= 2:
                try:
                    max_end = max(max_end, int(rng[1]))
                except Exception:
                    pass
        if max_end <= 0:
            max_end = 200
        # Stream UTF-8/UTF-16/GB18030 lines stopping cleanly after `max_end` + counting remaining lines cheaply
        sample = abs_p.read_bytes()[:4096]
        if sample.startswith((b"\xff\xfe", b"\xfe\xff")) or b"\x00" in sample[:512]:
            return _load(abs_p)
        lines_buf: list[str] = []
        total_lines = 0
        enc_used = "utf-8"
        try:
            with open(abs_p, "r", encoding="utf-8", errors="strict") as f:
                for idx_l, raw_ln in enumerate(f, 1):
                    total_lines = idx_l
                    if idx_l <= max_end:
                        lines_buf.append(raw_ln.rstrip("\r\n"))
        except UnicodeDecodeError:
            lines_buf = []
            total_lines = 0
            enc_used = "gb18030"
            with open(abs_p, "r", encoding="gb18030", errors="replace") as f:
                for idx_l, raw_ln in enumerate(f, 1):
                    total_lines = idx_l
                    if idx_l <= max_end:
                        lines_buf.append(raw_ln.rstrip("\r\n"))
        raw_total_bytes += st_size
        return {"lines": lines_buf, "total_lines": total_lines, "encoding": enc_used, "size": st_size}

    def _load(abs_p: Path) -> dict[str, Any]:
        nonlocal raw_total_bytes
        if abs_p not in file_cache:
            data = read_text_file(abs_p, decode_utf16=True, allow_legacy_encoding=True)
            data["lines"] = data["content"].replace("\r\n", "\n").split("\n")
            data["total_lines"] = len(data["lines"])
            file_cache[abs_p] = data
            raw_total_bytes += int(data["size"])
        return file_cache[abs_p]

    sections: list[dict[str, Any]] = []
    if repo_map_text:
        sections.append({"kind": "static", "full_text": repo_map_text})

    # Outlines / skeletons
    for raw_p in outline_paths:
        fp = Path(os.path.expanduser(raw_p))
        abs_p = (fp if fp.is_absolute() else (base / fp)).resolve()
        try:
            rel_p = to_posix_path(abs_p.relative_to(base))
        except ValueError:
            rel_p = to_posix_path(abs_p)
        if secret_checker and secret_checker(to_posix_path(abs_p)):
            sections.append({"kind": "static", "full_text": f"## OUTLINE: {rel_p}\n(BLOCKED BY SECRET GUARD)"})
            continue
        try:
            info = _load(abs_p)
            syms = extract_symbols_from_lines(abs_p, info["lines"])
            enc_tag = " [encoding: gb18030 (read-only)]" if info["encoding"] == "gb18030" else ""
            if outline_mode == "skeleton":
                sections.append(build_skeleton_section(rel_p, abs_p, info["lines"], syms, enc_tag))
            else:
                sections.append(
                    format_standard_outline_section(
                        rel_p, info["lines"], syms, enc_tag, uppercase_header=uppercase_outline_header
                    )
                )
        except Exception as exc:
            hdr_tag = "Skeleton" if outline_mode == "skeleton" else ("OUTLINE" if uppercase_outline_header else "Outline")
            sections.append({"kind": "static", "full_text": f"## {hdr_tag}: {rel_p}\nERROR: {exc}"})

    # Direct symbol-body slices (`symbols`: "path::sym1,Cls.m")
    for sreq in symbol_reqs:
        raw_p = sreq["path"]
        fp = Path(os.path.expanduser(raw_p))
        abs_p = (fp if fp.is_absolute() else (base / fp)).resolve()
        try:
            rel_p = to_posix_path(abs_p.relative_to(base))
        except ValueError:
            rel_p = to_posix_path(abs_p)
        if secret_checker and secret_checker(to_posix_path(abs_p)):
            sections.append({"kind": "static", "full_text": f"## Symbols: {rel_p}\n(BLOCKED BY SECRET GUARD)"})
            continue
        try:
            info = _load(abs_p)
            lines = info["lines"]
            syms = extract_symbols_from_lines(abs_p, lines)
            enc_tag = " [encoding: gb18030 (read-only)]" if info["encoding"] == "gb18030" else ""
            blocks: list[str] = []
            for name in sreq["names"]:
                matched = _match_symbol_entries(syms, name)
                if not matched:
                    avail = ", ".join(s.name for s in syms[:10])
                    blocks.append(f"--- Symbol `{name}` NOT FOUND (available: {avail or 'none'}) ---")
                    continue
                for sym in matched[:3]:
                    s_ln = max(1, sym.start_line)
                    e_ln = min(len(lines), sym.end_line)
                    w = len(str(e_ln))
                    snip = [f"--- [{sym.kind}] {sym.name} (L{s_ln}-L{e_ln} of {len(lines)}) ---"]
                    for ln_i in range(s_ln, e_ln + 1):
                        snip.append(f"{str(ln_i).rjust(w)}: {lines[ln_i - 1]}")
                    blocks.append("\n".join(snip))
            sections.append({"kind": "static", "full_text": f"## Symbols: {rel_p} ({len(lines)} lines){enc_tag}\n" + "\n".join(blocks)})
        except Exception as exc:
            sections.append({"kind": "static", "full_text": f"## Symbols: {rel_p}\nERROR: {exc}"})

    # Line-range slices
    for sl in slice_reqs:
        raw_p = str(sl.get("path") or "").strip()
        if not raw_p:
            sections.append({"kind": "static", "full_text": "## SLICE: (invalid)\nERROR: missing 'path'"})
            continue
        fp = Path(os.path.expanduser(raw_p))
        abs_p = (fp if fp.is_absolute() else (base / fp)).resolve()
        try:
            rel_p = to_posix_path(abs_p.relative_to(base))
        except ValueError:
            rel_p = to_posix_path(abs_p)
        if secret_checker and secret_checker(to_posix_path(abs_p)):
            sections.append({"kind": "static", "full_text": f"## SLICE: {rel_p}\n(BLOCKED BY SECRET GUARD)"})
            continue
        try:
            ranges_list = sl.get("ranges") or [[1, 120]]
            info = _load_bounded_slices(abs_p, ranges_list)
            lines = info["lines"]
            total_lines = int(info.get("total_lines") or len(lines))
            enc_tag = " [encoding: gb18030 (read-only)]" if info["encoding"] == "gb18030" else ""
            blocks = []
            for rng in ranges_list[:10]:
                if not isinstance(rng, (list, tuple)) or len(rng) < 2:
                    blocks.append("ERROR: each range must be [startLine, endLine]")
                    continue
                if total_slice_lines_emitted >= MAX_TOTAL_SLICE_LINES:
                    blocks.append(f"--- [slice rendering bounded at {MAX_TOTAL_SLICE_LINES} total lines] ---")
                    break
                s_raw, e_raw = int(rng[0]), int(rng[1])
                s_ln = max(1, s_raw)
                e_ln = min(total_lines, e_raw)
                if s_ln > total_lines:
                    blocks.append(f"--- L{s_raw}-L{e_raw} (out of bounds; file has {total_lines} lines) ---")
                    continue
                if e_ln < s_ln:
                    blocks.append(f"ERROR: startLine ({s_raw}) > endLine ({e_raw})")
                    continue
                rem_total = max(1, MAX_TOTAL_SLICE_LINES - total_slice_lines_emitted)
                cap_e = min(e_ln, s_ln + min(MAX_SINGLE_SLICE_LINES, rem_total) - 1, len(lines))
                w = len(str(cap_e))
                snip = [f"--- L{s_ln}-L{cap_e} (of {total_lines}) ---"]
                for ln_i in range(s_ln, cap_e + 1):
                    snip.append(f"{str(ln_i).rjust(w)}: {_cap_slice_line(lines[ln_i - 1])}")
                total_slice_lines_emitted += max(0, cap_e - s_ln + 1)
                if cap_e < e_ln:
                    snip.append(f"... (+{e_ln - cap_e} lines omitted by bounded slice guard L{cap_e + 1}-L{e_ln})")
                blocks.append("\n".join(snip))
            sections.append({"kind": "static", "full_text": f"## SLICE: {rel_p} ({total_lines} lines){enc_tag}\n" + "\n".join(blocks)})
        except Exception as exc:
            sections.append({"kind": "static", "full_text": f"## SLICE: {rel_p}\nERROR: {exc}"})

    # Water-fill packing across all sections within eff_max_chars & eff_max_bytes
    sep = "\n\n"
    full_joined = sep.join(s["full_text"] for s in sections)
    if redactor:
        full_joined = redactor(full_joined)
    if len(full_joined) <= eff_max_chars and utf8_len(full_joined) <= eff_max_bytes:
        return {"is_error": False, "text": full_joined, "raw_bytes": raw_total_bytes, "truncated": False, "untruncated": full_joined}

    # Reserve space for truncation footer
    has_slices = bool(slice_reqs or symbol_reqs)
    omitted_outline_files = 0
    total_outline_files = len(outline_paths)
    reserve_c = 140
    reserve_b = 160
    sep_c = len(sep) * max(0, len(sections) - 1)
    sep_b = utf8_len(sep) * max(0, len(sections) - 1)
    c_shares = compute_water_fill_budgets([len(s["full_text"]) for s in sections], max(200, eff_max_chars - sep_c - reserve_c))
    b_shares = compute_water_fill_budgets([utf8_len(s["full_text"]) for s in sections], max(200, eff_max_bytes - sep_b - reserve_b))

    packed_parts: list[str] = []
    any_trunc = False
    for sec, sc, sb in zip(sections, c_shares, b_shares):
        if len(sec["full_text"]) <= sc and utf8_len(sec["full_text"]) <= sb:
            packed_parts.append(sec["full_text"])
        elif sec["kind"] == "outline":
            txt, tr = pack_outline_to_budget(sec["header"], sec["symbols"], max(80, sc), max(80, sb))
            packed_parts.append(txt)
            if tr:
                omitted_outline_files += 1
                any_trunc = True
        elif sec["kind"] == "skeleton":
            txt, tr = pack_skeleton_to_budget(sec["header"], sec["blocks"], max(80, sc), max(80, sb))
            packed_parts.append(txt)
            if tr:
                omitted_outline_files += 1
                any_trunc = True
        else:
            txt, tr = truncate_head_tail_utf8(sec["full_text"], max(80, sc), max(80, sb))
            packed_parts.append(txt)
            any_trunc = any_trunc or tr

    out = sep.join(packed_parts)
    if redactor:
        out = redactor(out)
    if omitted_outline_files > 0:
        tip = "batch <=5-8 files or use read_file/batch_search" if outline_mode == "skeleton" else 'batch <=5-8 files or use mode="skeleton"'
        ftr = f"\n[truncated: {omitted_outline_files}/{total_outline_files} files omitted symbols; budget reached — {tip}]"
        if len(out) + len(ftr) <= eff_max_chars and utf8_len(out) + utf8_len(ftr) <= eff_max_bytes:
            out += ftr
    elif has_slices and any_trunc:
        if len(out) + len(SLICE_TRUNCATION_TIP) <= eff_max_chars and utf8_len(out) + utf8_len(SLICE_TRUNCATION_TIP) <= eff_max_bytes:
            out += SLICE_TRUNCATION_TIP
    if utf8_len(out) > eff_max_bytes:
        out = truncate_utf8_notice(out, eff_max_bytes)
    return {"is_error": False, "text": out, "raw_bytes": raw_total_bytes, "truncated": True, "untruncated": full_joined}


# ---------------------------------------------------------------------------
# 3. `batch_search` (all 7 query types)
# ---------------------------------------------------------------------------

def run_batch_search(
    *,
    queries: Any,
    cwd: str | None = None,
    max_chars: int = 8_500,
    env: dict[str, str] | None = None,
    redactor: Callable[[str], str] | None = None,
    secret_checker: Callable[[str], bool] | None = None,
) -> dict[str, Any]:
    """Execute up to 20 concurrent queries (`text`, `regex`, `symbol`, `related`, `glob`, `fuzzy`, `git`)."""
    parsed_q = parse_maybe_json_array(queries)
    if not parsed_q["ok"]:
        if parsed_q["kind"] == "corrupted_literal":
            return {
                "is_error": True,
                "text": format_corrupted_array_error(
                    "Validation failed",
                    "batch_search",
                    [{"label": "queries", "value": parsed_q.get("value"), "expected": "an array of query objects"}],
                    "fall back to built-in search or run_command.",
                ),
                "results": [],
                "query_count": 0,
            }
        return {
            "is_error": True,
            "text": with_validation_example(
                f"Error: 'queries' must be a non-empty array of query objects ({parsed_q['detail']}).",
                TOOL_VALIDATION_EXAMPLES["batch_search"],
            ),
            "results": [],
            "query_count": 0,
        }
    raw_queries = parsed_q["value"]
    if not raw_queries:
        return {
            "is_error": True,
            "text": with_validation_example("Error: 'queries' must contain 1-20 queries.", TOOL_VALIDATION_EXAMPLES["batch_search"]),
            "results": [],
            "query_count": 0,
        }
    if len(raw_queries) > 20:
        return {"is_error": True, "text": "Error: 'queries' supports at most 20 queries per call.", "results": [], "query_count": 0}

    base_root = Path(os.path.expanduser(cwd)).resolve() if cwd else Path(os.getcwd()).resolve()
    eff_max_chars = _clamp_int(max_chars, 500, DEFAULT_INLINE_MAX_BYTES, 8_500)
    e = env if env is not None else dict(os.environ)
    engine_mode = parse_search_engine_mode(e.get("AGY_FAST_SEARCH_ENGINE"))
    rg_exe = None if engine_mode == "python" else shutil.which("rg")
    dir_cache: dict[str, list[tuple[str, bool, bool]]] = {}
    dir_cache_lock = threading.Lock()
    call_deadline = time.monotonic() + 55.0

    def _walk_cached(target_dir: Path, include_hidden: bool = False) -> dict[str, Any]:
        with dir_cache_lock:
            return walk_workspace_files(
                target_dir,
                dir_cache=dir_cache,
                include_hidden=include_hidden,
                deadline_monotonic=min(call_deadline, time.monotonic() + 12.0),
            )

    def _run_text_or_regex(
        qtype: str,
        pattern: str,
        search_root: Path,
        *,
        file_glob: str | None,
        file_type: str | None,
        case_sensitive: bool,
        multiline: bool,
        context_lines: int,
        max_results: int,
        output_mode: str,
        enclosing: bool,
        is_symbol: bool,
    ) -> tuple[dict[str, Any], int]:
        explicit_single_file = search_root.is_file()
        include_noise = explicit_single_file or bool(file_glob)
        allowed_exts = FILE_TYPE_EXTENSIONS.get((file_type or "").strip().lower()) if file_type else None
        glob_pats = _expand_braces(file_glob) if file_glob and file_glob != "*" else []
        eff_pattern = _build_symbol_regex(pattern) if is_symbol else pattern
        use_regex = qtype in ("regex", "symbol")
        scan_cap = max(max_results, 200) if is_symbol else max_results

        # Fast path via ripgrep (`rg`)
        if rg_exe and eff_pattern and not enclosing and output_mode in ("content", "files_with_matches", "count") and not is_symbol:
            cmd = [rg_exe, "--no-heading", "--color=never", "--max-filesize=2M"]
            if output_mode == "files_with_matches":
                cmd.append("--files-with-matches")
            elif output_mode == "count":
                cmd.append("--count-matches" if multiline else "--count")
            else:
                cmd.append("--line-number")
                if context_lines > 0:
                    cmd.extend(["-C", str(context_lines)])
            if not use_regex:
                cmd.append("--fixed-strings")
            if not case_sensitive:
                cmd.append("--ignore-case")
            if multiline:
                cmd.append("--multiline")
            if allowed_exts:
                for ex in allowed_exts:
                    cmd.extend(["--glob", f"*{ex}"])
            for gp in glob_pats:
                cmd.extend(["--glob", gp])
            if not include_noise:
                for lf in DEFAULT_LOCKFILE_EXCLUDES:
                    cmd.extend(["--glob", f"!{lf}"])
                for mf in DEFAULT_MINIFIED_EXCLUDES:
                    cmd.extend(["--glob", f"!{mf}"])
                for sf in DEFAULT_SOURCEMAP_EXCLUDES:
                    cmd.extend(["--glob", f"!{sf}"])
            for ig in ("node_modules", ".git", "__pycache__", ".venv", "dist", "build", "target", ".gemini"):
                cmd.extend(["--glob", f"!{ig}/**"])
            target_arg = str(search_root) if explicit_single_file else "."
            cmd.extend(["--", eff_pattern, target_arg])
            try:
                cflags = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
                proc = subprocess.run(
                    cmd,
                    cwd=str(search_root.parent if explicit_single_file else search_root),
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=min(10.0, max(1.0, call_deadline - time.monotonic())),
                    check=False,
                    env=build_safe_child_env(e),
                    creationflags=cflags,
                )
                if proc.returncode in (0, 1) or (proc.returncode == 2 and proc.stdout):
                    hits: list[str] = []
                    for ln in (proc.stdout or "").splitlines():
                        norm_ln = ln.replace("\\", "/")
                        if norm_ln.startswith("./"):
                            norm_ln = norm_ln[2:]
                        if secret_checker:
                            hit_rel = norm_ln.split(":", 1)[0] if output_mode != "files_with_matches" else norm_ln
                            if secret_checker(hit_rel):
                                continue
                        hits.append(norm_ln[:220])
                        if len(hits) >= max_results:
                            break
                    res_obj: dict[str, Any] = {
                        "pattern": pattern,
                        "type": qtype,
                        "engine": "rg",
                        "output_mode": output_mode,
                        "hit_count": len(hits),
                        "matches": hits,
                    }
                    if proc.returncode == 2 and proc.stderr:
                        res_obj["warning"] = proc.stderr.strip().splitlines()[0][:140]
                    return res_obj, max(8192, len(proc.stdout or ""))
            except Exception:
                pass

        # Pure-Python engine (also handles `symbol`, `enclosing`, `multiline`, and fallback)
        flags = (0 if case_sensitive else re.I) | (re.M | re.S if multiline else 0)
        try:
            rx = re.compile(eff_pattern if use_regex else re.escape(eff_pattern), flags)
        except re.error as exc:
            return {"pattern": pattern, "type": qtype, "error": f"Invalid regex: {exc}"}, 0

        if explicit_single_file:
            try:
                rel_single = to_posix_path(search_root.relative_to(base_root))
            except ValueError:
                rel_single = search_root.name
            file_list = [(search_root, rel_single)]
            budget_exceeded = False
            walk_warns: list[str] = []
        else:
            walked = _walk_cached(search_root, include_hidden=bool(file_glob and file_glob.startswith(".")))
            file_list = walked["files"]
            budget_exceeded = walked["budget_exceeded"]
            walk_warns = walked["warnings"]

        scanned_bytes = 0
        matched_files: list[tuple[str, list[tuple[int, str]]]] = []
        file_counts: list[str] = []
        content_hits: list[str] = []
        total_raw_matches = 0
        scan_truncated = False

        for fp, rel in file_list:
            if time.monotonic() >= call_deadline:
                budget_exceeded = True
                break
            if secret_checker and (secret_checker(rel) or secret_checker(to_posix_path(fp))):
                continue
            if not include_noise and _is_default_noise_file(fp.name):
                continue
            if allowed_exts and fp.suffix.lower() not in allowed_exts:
                continue
            if glob_pats and not _glob_matches(rel, fp.name, glob_pats):
                continue
            try:
                st = fp.stat()
                if st.st_size > 2 * 1024 * 1024:
                    continue
                raw_b = fp.read_bytes()
                if is_likely_binary(raw_b):
                    continue
                scanned_bytes += min(st.st_size, 16384)
                txt = raw_b.decode("utf-8", errors="ignore").replace("\r\n", "\n")
            except OSError:
                continue

            if multiline:
                ms = list(rx.finditer(txt))
                if not ms:
                    continue
                if output_mode == "files_with_matches":
                    content_hits.append(rel)
                    if len(content_hits) >= max_results:
                        scan_truncated = True
                        break
                    continue
                if output_mode == "count":
                    file_counts.append(f"{rel}:{len(ms)}")
                    if len(file_counts) >= max_results:
                        scan_truncated = True
                        break
                    continue
                lines_arr = txt.split("\n")
                fhits: list[tuple[int, str]] = []
                for m in ms:
                    lno = txt.count("\n", 0, m.start()) + 1
                    snippet = lines_arr[lno - 1].strip()[:180]
                    fhits.append((lno, snippet))
                    content_hits.append(f"{rel}:{lno}: {snippet}")
                    total_raw_matches += 1
                    if total_raw_matches >= scan_cap:
                        scan_truncated = True
                        break
                if fhits:
                    matched_files.append((rel, fhits))
                if scan_truncated:
                    break
                continue

            lines_arr = txt.split("\n")
            file_hit_indices: list[int] = []
            for idx_l, line in enumerate(lines_arr):
                if rx.search(line):
                    file_hit_indices.append(idx_l)
                    total_raw_matches += 1
                    if total_raw_matches >= scan_cap:
                        scan_truncated = True
                        break
            if not file_hit_indices:
                continue
            if output_mode == "files_with_matches":
                content_hits.append(rel)
                if len(content_hits) >= max_results:
                    scan_truncated = True
                    break
                continue
            if output_mode == "count":
                file_counts.append(f"{rel}:{len(file_hit_indices)}")
                if len(file_counts) >= max_results:
                    scan_truncated = True
                    break
                continue

            fhits = [(i + 1, lines_arr[i]) for i in file_hit_indices]
            matched_files.append((rel, fhits))
            if not is_symbol and not enclosing:
                emitted_lns: set[int] = set()
                for i in file_hit_indices:
                    lo = max(0, i - context_lines)
                    hi = min(len(lines_arr) - 1, i + context_lines)
                    for j in range(lo, hi + 1):
                        if j in emitted_lns:
                            continue
                        emitted_lns.add(j)
                        sep_ch = ":" if j == i else "-"
                        content_hits.append(f"{rel}{sep_ch}{j + 1}: {lines_arr[j].strip()[:180]}")
                        if len(content_hits) >= max_results:
                            scan_truncated = True
                            break
                    if scan_truncated:
                        break
            if scan_truncated:
                break

        if output_mode == "count":
            return {
                "pattern": pattern,
                "type": qtype,
                "engine": "python",
                "output_mode": "count",
                "hit_count": len(file_counts),
                "matches": file_counts[:max_results],
                **({"warning": walk_warns[0]} if walk_warns else {}),
            }, scanned_bytes

        if output_mode == "files_with_matches":
            return {
                "pattern": pattern,
                "type": qtype,
                "engine": "python",
                "output_mode": "files_with_matches",
                "hit_count": len(content_hits),
                "matches": content_hits[:max_results],
                **({"warning": walk_warns[0]} if walk_warns else {}),
            }, scanned_bytes

        if is_symbol:
            buckets: dict[str, list[str]] = {b: [] for b in _SYMBOL_BUCKETS}
            for rel, fhits in matched_files:
                for lno, ltxt in fhits:
                    b = _classify_symbol_hit(pattern, rel, ltxt, case_sensitive=case_sensitive)
                    buckets[b].append(f"[{b}] {rel}:{lno}: {ltxt.strip()[:160]}")
            ordered: list[str] = []
            for b in _SYMBOL_BUCKETS:
                ordered.extend(buckets[b])
            if enclosing:
                enc_blocks = _render_enclosing_blocks(search_root if not explicit_single_file else base_root, matched_files)
                ordered = enc_blocks[:max_results]
            note = None
            if not buckets["definitions"] and total_raw_matches >= 200:
                note = "[note: 200-match cap reached with 0 definitions found — narrow path/glob to locate definitions]"
            out_res: dict[str, Any] = {
                "pattern": pattern,
                "type": "symbol",
                "engine": "python",
                "bucket_counts": {b: len(buckets[b]) for b in _SYMBOL_BUCKETS},
                "hit_count": min(len(ordered), max_results),
                "matches": ordered[:max_results],
            }
            if note:
                out_res["note"] = note
            if walk_warns:
                out_res["warning"] = walk_warns[0]
            return out_res, scanned_bytes

        if enclosing:
            enc_blocks = _render_enclosing_blocks(search_root if not explicit_single_file else base_root, matched_files)
            return {
                "pattern": pattern,
                "type": qtype,
                "engine": "python",
                "enclosing": True,
                "hit_count": len(enc_blocks[:max_results]),
                "matches": enc_blocks[:max_results],
                **({"warning": walk_warns[0]} if walk_warns else {}),
            }, scanned_bytes

        res_d: dict[str, Any] = {
            "pattern": pattern,
            "type": qtype,
            "engine": "python",
            "hit_count": len(content_hits[:max_results]),
            "matches": content_hits[:max_results],
        }
        if budget_exceeded:
            res_d["budget_exceeded"] = True
        if walk_warns:
            res_d["warning"] = walk_warns[0]
        return res_d, scanned_bytes

    def _exec_one(q: Any) -> tuple[dict[str, Any], int]:
        if not isinstance(q, dict):
            return {"error": "Query entry must be an object."}, 0
        qtype = str(q.get("type") or "text").strip().lower()
        pattern = str(q.get("pattern") or "")
        if qtype not in ("text", "regex", "symbol", "related", "glob", "fuzzy", "git"):
            return {"pattern": pattern, "type": qtype, "error": f"Unsupported query type {qtype!r}."}, 0
        if not pattern.strip():
            return {"pattern": pattern, "type": qtype, "error": "Query 'pattern' must be a non-empty string."}, 0

        q_path = str(q.get("path") or "").strip()
        if q_path:
            qp = Path(os.path.expanduser(q_path))
            search_root = (qp if qp.is_absolute() else (base_root / qp)).resolve()
        else:
            search_root = base_root

        max_res = _clamp_int(q.get("maxResults") if "maxResults" in q else q.get("max_results"), 1, 200, 40)
        # Support both `caseSensitive` (agy-fast) and `case_insensitive` (billion-context legacy)
        if "caseSensitive" in q:
            case_sensitive = bool(q["caseSensitive"])
        elif "case_insensitive" in q:
            case_sensitive = not bool(q["case_insensitive"])
        else:
            case_sensitive = True

        if qtype == "git":
            return _run_readonly_git(pattern, search_root if search_root.is_dir() else search_root.parent, max_res), 4096

        if qtype == "related":
            return _run_related_query(pattern, base_root, search_root if search_root.is_dir() else base_root, dir_cache), 4096

        if qtype == "glob":
            if not search_root.exists():
                return {"pattern": pattern, "type": "glob", "error": f"Path does not exist: {q_path}"}, 0
            walked = _walk_cached(search_root, include_hidden=pattern.startswith("."))
            pats = _expand_braces(pattern)
            visible_files = [
                (fp, rel)
                for fp, rel in walked["files"]
                if not (secret_checker and (secret_checker(rel) or secret_checker(to_posix_path(fp))))
            ]
            # Forgiving bare keyword -> `*keyword*` if no wildcard present and exact yields 0
            matched_paths: list[tuple[Path, str]] = [
                (fp, rel) for fp, rel in visible_files if _glob_matches(rel, fp.name, pats)
            ]
            if not matched_paths and not any(ch in pattern for ch in "*?[{/\\"):
                sub_l = pattern.lower()
                matched_paths = [(fp, rel) for fp, rel in visible_files if sub_l in fp.name.lower()]
            sort_by = str(q.get("sortBy") or "path").strip().lower()
            if sort_by == "mtime":
                def _mtime(item: tuple[Path, str]) -> float:
                    try:
                        return item[0].stat().st_mtime
                    except OSError:
                        return 0.0
                matched_paths.sort(key=_mtime, reverse=True)
            else:
                matched_paths.sort(key=lambda item: item[1])
            rels = [rel for _, rel in matched_paths[:max_res]]
            return {"pattern": pattern, "type": "glob", "sort_by": sort_by, "hit_count": len(rels), "matches": rels}, len(walked["files"]) * 48

        if qtype == "fuzzy":
            if not search_root.exists():
                return {"pattern": pattern, "type": "fuzzy", "error": f"Path does not exist: {q_path}"}, 0
            walked = _walk_cached(search_root)
            file_glob = str(q.get("glob") or "").strip()
            gpats = _expand_braces(file_glob) if file_glob and file_glob != "*" else []
            scored: list[tuple[float, str]] = []
            for fp, rel in walked["files"]:
                if secret_checker and (secret_checker(rel) or secret_checker(to_posix_path(fp))):
                    continue
                if gpats and not _glob_matches(rel, fp.name, gpats):
                    continue
                sc = fuzzy_score_path(pattern, rel)
                if sc >= 0:
                    scored.append((sc, rel))
            scored.sort(key=lambda item: (-item[0], len(item[1]), item[1]))
            top = [rel for _, rel in scored[:max_res]]
            return {"pattern": pattern, "type": "fuzzy", "hit_count": len(top), "matches": top}, len(walked["files"]) * 48

        # text / regex / symbol
        if not search_root.exists():
            return {"pattern": pattern, "type": qtype, "error": f"Path does not exist: {q_path}"}, 0
        ctx_lines = _clamp_int(q.get("contextLines"), 0, MAX_CONTEXT_LINES, 0)
        out_mode = str(q.get("outputMode") or "content").strip().lower()
        if out_mode not in ("content", "files_with_matches", "count"):
            out_mode = "content"
        return _run_text_or_regex(
            qtype,
            pattern,
            search_root,
            file_glob=str(q.get("glob") or "").strip() or None,
            file_type=str(q.get("fileType") or "").strip() or None,
            case_sensitive=case_sensitive,
            multiline=bool(q.get("multiline", False)),
            context_lines=ctx_lines,
            max_results=max_res,
            output_mode=out_mode,
            enclosing=bool(q.get("enclosing", False)),
            is_symbol=(qtype == "symbol"),
        )

    with concurrent.futures.ThreadPoolExecutor(max_workers=min(6, max(1, len(raw_queries)))) as pool:
        pairs = list(pool.map(_exec_one, raw_queries))

    results = [p[0] for p in pairs]
    raw_scanned = sum(p[1] for p in pairs)
    payload_obj = {"root": to_posix_path(base_root), "results": results}
    raw_json = json.dumps(payload_obj, separators=(",", ":"), ensure_ascii=False)
    if redactor:
        raw_json = redactor(raw_json)

    # Human-readable text rendering (used by --cli)
    text_sections: list[str] = []
    for idx, r in enumerate(results, 1):
        hdr = f"### [{idx}] {r.get('type', '?')}: {r.get('pattern', '')}"
        if r.get("error"):
            text_sections.append(f"{hdr}\nERROR: {r['error']}")
        else:
            matches = r.get("matches") or []
            body = "\n".join(str(m) for m in matches) if matches else "(no matches)"
            extra = f"\n{r['note']}" if r.get("note") else ""
            text_sections.append(f"{hdr} ({len(matches)} hits)\n{body}{extra}")
    raw_text = "\n\n".join(text_sections)
    if redactor:
        raw_text = redactor(raw_text)

    spill_info = None
    truncated = len(raw_json) > eff_max_chars or utf8_len(raw_json) > DEFAULT_INLINE_MAX_BYTES
    if truncated:
        spill_info = write_spill_file("batch_search", raw_text, env=e)
        tip = '\n... [tip: for broad scans, use outputMode: "files_with_matches" or "count"]'
        suffix = (spill_info["footer"] if spill_info else "") + tip
        capped_json = truncate_utf8_notice(raw_json, min(DEFAULT_INLINE_MAX_BYTES, eff_max_chars), suffix=suffix)
    else:
        capped_json = raw_json

    fitted_text, text_trunc = fit_sections_to_byte_budget(text_sections, eff_max_chars, DEFAULT_INLINE_MAX_BYTES)
    if text_trunc:
        if spill_info is None:
            spill_info = write_spill_file("batch_search", raw_text, env=e)
        if spill_info and utf8_len(fitted_text) + utf8_len(spill_info["footer"]) <= DEFAULT_INLINE_MAX_BYTES:
            fitted_text += spill_info["footer"]

    return {
        "is_error": False,
        "formatted": capped_json,
        "text": fitted_text,
        "raw_json": raw_json,
        "results": results,
        "query_count": len(raw_queries),
        "raw_scanned_bytes": raw_scanned,
        "truncated": truncated,
        "spill": spill_info,
    }


# ---------------------------------------------------------------------------
# 4. `apply_edits` (atomic + bestEffort + create/overwrite + drift + diff + verify)
# ---------------------------------------------------------------------------

def _diagnose_mismatch_rich(content: str, target: str) -> str:
    """Rich tab-vs-space (`→`) & indentation mismatch + nearest-line diagnostic (agy-fast #50 parity)."""
    t_lines = [ln for ln in target.splitlines() if ln.strip()]
    if not t_lines:
        return "target is empty or whitespace-only"
    first_s = t_lines[0].strip()
    c_lines = content.splitlines()
    near: list[int] = []
    for idx, cl in enumerate(c_lines, 1):
        if cl.strip() == first_s:
            near.append(idx)
            if len(near) >= 3:
                break
    if near:
        ln0 = c_lines[near[0] - 1]
        t0 = t_lines[0]
        vis_file = ln0.replace("\t", "→")[:100]
        vis_tgt = t0.replace("\t", "→")[:100]
        if ln0.startswith("\t") != t0.startswith("\t"):
            kind = "tab-vs-space indentation mismatch"
        else:
            kind = "leading whitespace or trailing-context mismatch"
        return (
            f"exact target not found; likely {kind} near line {near[0]} (lines {near}). "
            f"File: `{vis_file}` vs Target: `{vis_tgt}`"
        )
    # Fuzzy closest line via difflib
    best_line = 0
    best_ratio = 0.0
    for idx, cl in enumerate(c_lines[:4000], 1):
        cs = cl.strip()
        if not cs:
            continue
        r = difflib.SequenceMatcher(None, first_s, cs).ratio()
        if r > best_ratio:
            best_ratio, best_line = r, idx
    if best_ratio >= 0.65 and best_line:
        return f"exact target not found; closest line at L{best_line}: `{c_lines[best_line - 1].strip()[:100]}`"
    return "exact target not found in file"


def _find_all_occurrences(haystack: str, needle: str, cap: int = 250) -> tuple[list[int], bool]:
    """Return (non-overlapping start indices, has_self_overlap)."""
    positions: list[int] = []
    has_overlap = False
    pos = 0
    nlen = len(needle)
    while True:
        found = haystack.find(needle, pos)
        if found < 0:
            break
        # Check self-overlap (e.g. needle="aa" inside "aaa")
        if haystack.find(needle, found + 1, found + nlen) >= 0:
            has_overlap = True
        positions.append(found)
        pos = found + nlen
        if len(positions) >= cap:
            break
    return positions, has_overlap


def _line_offset_bounds(text: str, start_line: int, end_line: int) -> tuple[int, int]:
    """Convert 1-based inclusive [start_line, end_line] to character offsets [lo, hi]."""
    lines = text.splitlines(keepends=True)
    if not lines:
        return 0, 0
    s_idx = max(0, start_line - 1)
    e_idx = min(len(lines) - 1, end_line - 1)
    if s_idx > e_idx:
        return len(text), len(text)
    lo = sum(len(l) for l in lines[:s_idx])
    hi = sum(len(l) for l in lines[: e_idx + 1])
    return lo, hi


def _is_git_metadata_path(resolved: Path, base_root: Path) -> bool:
    try:
        rel_parts = resolved.relative_to(base_root).parts
        return any(p.lower() == ".git" for p in rel_parts)
    except ValueError:
        return any(p.lower() == ".git" for p in resolved.parts)


def _check_workspace_write_boundary(
    raw_path: str,
    base_root: Path,
    allow_outside: bool,
) -> tuple[Path | None, str | None]:
    """Enforce workspace cwd boundary, blocking ../, out-of-cwd absolute paths, symlink escapes & .git internals."""
    cand = Path(os.path.expanduser(raw_path.strip()))
    joined = cand if cand.is_absolute() else (base_root / cand)
    # Resolve symlinks on existing target OR nearest existing parent to block directory-symlink escapes
    try:
        base_real = base_root.resolve()
        if joined.exists() or joined.is_symlink():
            real_target = joined.resolve()
        else:
            parent = joined.parent
            while not parent.exists() and parent.parent != parent:
                parent = parent.parent
            real_parent = parent.resolve()
            real_target = (real_parent / joined.relative_to(parent)).resolve()
    except Exception as exc:
        return None, f"Invalid path `{raw_path}`: {exc}"

    if _is_git_metadata_path(real_target, base_real):
        return None, f"Refused to modify `.git` internal metadata: `{raw_path}`."

    if not allow_outside:
        try:
            real_target.relative_to(base_real)
        except ValueError:
            return None, f"Path escapes workspace root `{base_real}` (set AGY_FAST_ALLOW_OUTSIDE_CWD=1 to override)."
    return joined if joined.is_symlink() and not allow_outside else real_target, None


def _compact_unified_diff(rel: str, old_text: str, new_text: str, max_chars: int = 1200) -> str:
    diff_lines = list(
        difflib.unified_diff(
            old_text.splitlines(),
            new_text.splitlines(),
            fromfile=f"a/{rel}",
            tofile=f"b/{rel}",
            n=2,
            lineterm="",
        )
    )
    if not diff_lines:
        return ""
    text = "\n".join(diff_lines)
    if len(text) > max_chars:
        text = text[: max_chars - 18] + "\n... [diff capped]"
    return text


def run_apply_edits(
    *,
    edits: Any,
    cwd: str | None = None,
    dry_run: bool = False,
    best_effort: bool = False,
    diff: bool = False,
    verify: str | None = None,
    verify_timeout_sec: int = 60,
    max_verify_chars: int = 4000,
    secret_checker: Callable[[str], bool] | None = None,
    binary_checker: Callable[[Path], bool] | None = None,
    env: dict[str, str] | None = None,
    on_commit_wal: Callable[[str, list[dict[str, Any]]], str | None] | None = None,
    on_update_wal: Callable[[str, str, list[dict[str, Any]]], None] | None = None,
    on_file_written: Callable[[Path], None] | None = None,
    on_verify_done: Callable[[bool, int], None] | None = None,
) -> dict[str, Any]:
    """Full agy-fast v0.3.5 apply_edits fused with Billion-Context WAL rollback & guards."""
    e = env if env is not None else dict(os.environ)
    allow_outside = str(e.get("AGY_FAST_ALLOW_OUTSIDE_CWD") or "").strip().lower() in ("1", "true", "yes")
    parsed_edits = parse_maybe_json_array(edits)
    if not parsed_edits["ok"]:
        if parsed_edits["kind"] == "corrupted_literal":
            return {
                "ok": False,
                "error": format_corrupted_array_error(
                    "Validation failed",
                    "apply_edits",
                    [{"label": "edits", "value": parsed_edits.get("value"), "expected": "an array of edit objects"}],
                    "fall back immediately to parallel built-in edit_file/write_file calls.",
                ),
                "files_modified": 0,
            }
        return {
            "ok": False,
            "error": with_validation_example(
                f"No edits provided ({parsed_edits['detail']}).",
                TOOL_VALIDATION_EXAMPLES["apply_edits"],
            ),
            "files_modified": 0,
        }
    raw_edits = parsed_edits["value"]
    if not raw_edits:
        return {
            "ok": False,
            "error": with_validation_example("No edits provided.", TOOL_VALIDATION_EXAMPLES["apply_edits"]),
            "files_modified": 0,
        }
    if len(raw_edits) > MAX_EDIT_FILES:
        return {
            "ok": False,
            "error": f"Too many files ({len(raw_edits)} > {MAX_EDIT_FILES} limit per apply_edits call).",
            "files_modified": 0,
        }

    base_root = Path(os.path.expanduser(cwd)).resolve() if cwd else Path(os.getcwd()).resolve()
    errors: list[dict[str, Any]] = []
    planned_writes: list[dict[str, Any]] = []

    # Group multiple entries for same canonical path unless `create` is specified
    entry_groups: list[tuple[Path, str, list[dict[str, Any]], str | None, bool]] = []
    seen_hunk_paths: dict[Path, int] = {}

    for f_idx, entry in enumerate(raw_edits):
        if not isinstance(entry, dict):
            errors.append({"index": f_idx, "error": "Edit entry must be an object."})
            continue
        raw_path = str(entry.get("path") or "").strip()
        if not raw_path:
            errors.append({"index": f_idx, "error": "Missing `path` field."})
            continue
        target_p, bound_err = _check_workspace_write_boundary(raw_path, base_root, allow_outside)
        if bound_err or target_p is None:
            errors.append({"path": raw_path, "error": bound_err or "Invalid path"})
            continue

        norm_str = to_posix_path(target_p.resolve() if target_p.exists() else target_p)
        if secret_checker and secret_checker(norm_str):
            errors.append({"path": raw_path, "error": f"Blocked by Secret Guard: `{target_p.name}`."})
            continue
        if binary_checker and binary_checker(target_p):
            errors.append({"path": raw_path, "error": f"Refused to text-edit binary file `{target_p.name}`."})
            continue

        has_create = "create" in entry and entry["create"] is not None
        has_hunks = "hunks" in entry and entry["hunks"] is not None
        has_short = ("target" in entry or "oldText" in entry or "old_string" in entry) and (
            "replacement" in entry or "newText" in entry or "new_string" in entry
        )
        if has_create and (has_hunks or has_short):
            errors.append({"path": raw_path, "error": "Specify either `create` OR `hunks`, never both."})
            continue

        if has_create:
            if not isinstance(entry["create"], str):
                errors.append({"path": raw_path, "error": "`create` must be a string."})
                continue
            overwrite = bool(entry.get("overwrite", False))
            entry_groups.append((target_p, raw_path, [], entry["create"], overwrite))
            continue

        hunks = entry.get("hunks")
        if not isinstance(hunks, list) or not hunks:
            if has_short:
                hunks = [
                    {
                        "target": entry.get("target") if "target" in entry else (entry.get("oldText") if "oldText" in entry else entry.get("old_string")),
                        "replacement": entry.get("replacement") if "replacement" in entry else (entry.get("newText") if "newText" in entry else entry.get("new_string")),
                        "startLine": entry.get("startLine"),
                        "endLine": entry.get("endLine"),
                        "replaceAll": bool(entry.get("replaceAll", entry.get("replace_all", False))),
                    }
                ]
            else:
                errors.append({"path": raw_path, "error": "Missing non-empty `hunks` array (or `create` string)."})
                continue

        if target_p in seen_hunk_paths:
            entry_groups[seen_hunk_paths[target_p]][2].extend(hunks)
        else:
            seen_hunk_paths[target_p] = len(entry_groups)
            entry_groups.append((target_p, raw_path, list(hunks), None, False))

    # Validate each file in memory before touching disk
    for fp, raw_path, hunks, create_content, overwrite in entry_groups:
        try:
            rel_disp = to_posix_path(fp.resolve().relative_to(base_root.resolve())) if fp.exists() else to_posix_path(fp.relative_to(base_root))
        except ValueError:
            rel_disp = raw_path

        if create_content is not None:
            existed = fp.exists()
            if existed and not overwrite:
                errors.append({"path": rel_disp, "error": "File already exists; pass `overwrite: true` to replace it."})
                continue
            orig_bytes = fp.read_bytes() if existed and fp.is_file() else b""
            orig_stat = fp.stat() if existed else None
            out_bytes = create_content.encode("utf-8")
            write_target = fp.resolve() if fp.is_symlink() else fp
            planned_writes.append(
                {
                    "path": fp,
                    "write_target": write_target,
                    "is_symlink": bool(fp.is_symlink()),
                    "rel": rel_disp,
                    "created": not existed,
                    "existed": existed,
                    "hunks_applied": 1,
                    "line_delta": len(create_content.splitlines()) - (len(orig_bytes.decode("utf-8", errors="ignore").splitlines()) if existed else 0),
                    "eol": "CRLF" if "\r\n" in create_content else "LF",
                    "bom": False,
                    "orig_bytes": orig_bytes,
                    "out_bytes": out_bytes,
                    "orig_sha256": hashlib.sha256(orig_bytes).hexdigest() if existed else "",
                    "after_sha256": hashlib.sha256(out_bytes).hexdigest(),
                    "orig_mode": orig_stat.st_mode if orig_stat else 0o644,
                    "orig_mtime_ns": orig_stat.st_mtime_ns if orig_stat else None,
                    "orig_size": orig_stat.st_size if orig_stat else None,
                    "auto_shifts": [],
                    "diff_text": _compact_unified_diff(rel_disp, orig_bytes.decode("utf-8", errors="ignore") if existed else "", create_content) if diff else "",
                }
            )
            continue

        if not fp.exists() or not fp.is_file():
            errors.append({"path": rel_disp, "error": "File does not exist."})
            continue

        try:
            st = fp.stat()
            raw_bytes = fp.read_bytes()
        except Exception as exc:
            errors.append({"path": rel_disp, "error": f"Read failed: {exc}"})
            continue

        has_bom = has_utf8_bom(raw_bytes)
        body_bytes = raw_bytes[3:] if has_bom else raw_bytes
        if not is_valid_utf8_bytes(body_bytes):
            errors.append({"path": rel_disp, "error": "File is not valid UTF-8; refusing hunk edit to prevent encoding corruption."})
            continue

        text_orig = body_bytes.decode("utf-8")
        crlf_count = text_orig.count("\r\n")
        lf_only_count = text_orig.count("\n") - crlf_count
        eol = "\r\n" if crlf_count > lf_only_count else "\n"
        norm_text = text_orig.replace("\r\n", "\n")
        total_lines = max(1, len(norm_text.splitlines()))

        spans: list[tuple[int, int, str, int]] = []
        auto_shifts: list[str] = []
        file_failed = False

        for h_idx, h in enumerate(hunks):
            if not isinstance(h, dict):
                errors.append({"path": rel_disp, "hunk": h_idx, "error": "Hunk must be an object."})
                file_failed = True
                continue
            # Support `target`/`oldText`/`old_string` and `replacement`/`newText`/`new_string` with conflict detection
            t_keys = [k for k in ("target", "oldText", "old_string") if k in h and h[k] is not None]
            r_keys = [k for k in ("replacement", "newText", "new_string") if k in h and h[k] is not None]
            if len(t_keys) > 1 and len({h[k] for k in t_keys}) > 1:
                errors.append({"path": rel_disp, "hunk": h_idx, "error": f"Conflicting target aliases: {t_keys}."})
                file_failed = True
                continue
            if len(r_keys) > 1 and len({h[k] for k in r_keys}) > 1:
                errors.append({"path": rel_disp, "hunk": h_idx, "error": f"Conflicting replacement aliases: {r_keys}."})
                file_failed = True
                continue
            target = h[t_keys[0]] if t_keys else None
            replacement = h[r_keys[0]] if r_keys else None
            replace_all = bool(h.get("replaceAll", h.get("replace_all", False)))
            start_line = h.get("startLine")
            end_line = h.get("endLine")

            if not isinstance(target, str) or not target:
                errors.append({"path": rel_disp, "hunk": h_idx, "error": "Hunk `target` must be a non-empty string."})
                file_failed = True
                continue
            if not isinstance(replacement, str):
                errors.append({"path": rel_disp, "hunk": h_idx, "error": "Hunk `replacement` must be a string."})
                file_failed = True
                continue

            if start_line is not None and end_line is not None and int(start_line) > int(end_line):
                errors.append({"path": rel_disp, "hunk": h_idx, "error": f"Invalid line range: startLine ({start_line}) > endLine ({end_line})."})
                file_failed = True
                continue

            t_norm = target.replace("\r\n", "\n")
            r_norm = replacement.replace("\r\n", "\n")

            if start_line is not None or end_line is not None:
                s_ln = max(1, int(start_line or 1))
                e_ln = min(total_lines, int(end_line or total_lines))
                lo, hi = _line_offset_bounds(norm_text, s_ln, e_ln)
                window = norm_text[lo:hi]
                rel_positions, win_overlap = _find_all_occurrences(window, t_norm)
                positions = [lo + p for p in rel_positions]

                # Safe auto-recovery for unique small line-range drift (<=50 lines, non-replaceAll)
                if not positions and not replace_all:
                    all_pos, all_overlap = _find_all_occurrences(norm_text, t_norm)
                    if len(all_pos) == 1 and not all_overlap:
                        actual_ln = norm_text.count("\n", 0, all_pos[0]) + 1
                        drift = min(abs(actual_ln - s_ln), abs(actual_ln - e_ln))
                        if drift <= 50:
                            positions = all_pos
                            auto_shifts.append(f"auto-shifted L{s_ln}-L{e_ln}->L{actual_ln}")
                    elif len(all_pos) > 1:
                        lns = [norm_text.count("\n", 0, p) + 1 for p in all_pos[:6]]
                        errors.append({"path": rel_disp, "hunk": h_idx, "error": f"Target not found in L{s_ln}-L{e_ln} (found {len(all_pos)} occurrences elsewhere at lines {lns})."})
                        file_failed = True
                        continue
                has_overlap = win_overlap
            else:
                positions, has_overlap = _find_all_occurrences(norm_text, t_norm)

            if not positions:
                diag = _diagnose_mismatch_rich(norm_text, t_norm)
                errors.append({"path": rel_disp, "hunk": h_idx, "error": diag})
                file_failed = True
                continue

            if not replace_all and (len(positions) > 1 or has_overlap):
                lns = [norm_text.count("\n", 0, p) + 1 for p in positions[:6]]
                reason = "self-overlapping target ambiguity" if has_overlap else f"matched {len(positions)} times (lines {lns})"
                errors.append({"path": rel_disp, "hunk": h_idx, "error": f"Ambiguous target ({reason}); add surrounding context, narrow startLine/endLine, or set `replaceAll=true`."})
                file_failed = True
                continue

            for p_start in positions:
                spans.append((p_start, p_start + len(t_norm), r_norm, h_idx))

        if file_failed:
            continue

        spans.sort(key=lambda sp: (sp[0], sp[1]))
        overlap_err = False
        for i in range(1, len(spans)):
            if spans[i][0] < spans[i - 1][1]:
                errors.append({"path": rel_disp, "hunk": spans[i][3], "error": f"Hunk {spans[i][3]} overlaps with hunk {spans[i - 1][3]} in `{rel_disp}`."})
                overlap_err = True
        if overlap_err:
            continue

        new_norm = norm_text
        for s_pos, e_pos, r_norm, _ in reversed(spans):
            new_norm = new_norm[:s_pos] + r_norm + new_norm[e_pos:]

        out_text = new_norm.replace("\n", eol) if eol == "\r\n" else new_norm
        out_bytes = (b"\xef\xbb\xbf" if has_bom else b"") + out_text.encode("utf-8")
        write_target = fp.resolve() if fp.is_symlink() else fp
        planned_writes.append(
            {
                "path": fp,
                "write_target": write_target,
                "is_symlink": bool(fp.is_symlink()),
                "rel": rel_disp,
                "created": False,
                "existed": True,
                "hunks_applied": len(spans),
                "line_delta": len(new_norm.splitlines()) - len(norm_text.splitlines()),
                "eol": "CRLF" if eol == "\r\n" else "LF",
                "bom": has_bom,
                "orig_bytes": raw_bytes,
                "out_bytes": out_bytes,
                "orig_sha256": hashlib.sha256(raw_bytes).hexdigest(),
                "after_sha256": hashlib.sha256(out_bytes).hexdigest(),
                "orig_mode": st.st_mode,
                "orig_mtime_ns": st.st_mtime_ns,
                "orig_size": st.st_size,
                "auto_shifts": auto_shifts,
                "diff_text": _compact_unified_diff(rel_disp, norm_text, new_norm) if diff else "",
            }
        )

    if errors and not best_effort:
        return {
            "ok": False,
            "atomic_rollback": True,
            "files_modified": 0,
            "errors": errors[:20],
        }
    if not planned_writes:
        return {
            "ok": False,
            "atomic_rollback": not best_effort,
            "files_modified": 0,
            "errors": errors[:20],
        }

    summary_files: list[dict[str, Any]] = []
    wal_id: str | None = None
    diffs: list[str] = []
    compensated_files: list[str] = []
    unrecovered_files: list[str] = []
    write_failed = False

    if not dry_run:
        with _APPLY_EDITS_LOCK:
            # Stale snapshot guard before touching disk; in best_effort mode exclude failed items!
            active_writes: list[dict[str, Any]] = []
            stale_errors: list[dict[str, Any]] = []
            for item in planned_writes:
                fp = item["path"]
                stale_msg: str | None = None
                if item["existed"]:
                    try:
                        cur_st = fp.stat()
                        if (
                            item["orig_mtime_ns"] is not None
                            and (cur_st.st_mtime_ns != item["orig_mtime_ns"] or cur_st.st_size != item["orig_size"])
                        ):
                            stale_msg = "File changed on disk concurrently before write; skipped/aborted."
                    except OSError as exc:
                        stale_msg = f"Pre-write stat failed: {exc}"
                if stale_msg:
                    err_obj = {"path": item["rel"], "stage": "precheck", "error": stale_msg}
                    errors.append(err_obj)
                    stale_errors.append(err_obj)
                else:
                    active_writes.append(item)

            if stale_errors and not best_effort:
                return {
                    "ok": False,
                    "stage": "precheck",
                    "atomic_rollback": True,
                    "files_modified": 0,
                    "errors": errors[:20],
                }
            if not active_writes:
                return {
                    "ok": False,
                    "stage": "precheck",
                    "atomic_rollback": not best_effort,
                    "files_modified": 0,
                    "errors": errors[:20],
                }

            # WAL persistence must succeed before touching disk when callback is configured
            if on_commit_wal:
                try:
                    wal_id = on_commit_wal(to_posix_path(base_root), active_writes)
                except Exception as exc:
                    return {
                        "ok": False,
                        "stage": "wal",
                        "error_code": "wal_commit_failed",
                        "error": f"WAL persistence failed; write aborted before touching disk: {exc}",
                        "atomic_rollback": True,
                        "files_modified": 0,
                        "errors": [{"stage": "wal", "error": str(exc)}],
                    }
                if not wal_id:
                    return {
                        "ok": False,
                        "stage": "wal",
                        "error_code": "wal_commit_failed",
                        "error": "WAL persistence returned empty rollback ID; write aborted before touching disk.",
                        "atomic_rollback": True,
                        "files_modified": 0,
                        "errors": [{"stage": "wal", "error": "empty wal_id"}],
                    }

            written_items: list[dict[str, Any]] = []
            item_states: list[dict[str, Any]] = []
            for item in active_writes:
                fp = item["path"]
                write_target = item.get("write_target") or (fp.resolve() if fp.is_symlink() else fp)
                tmp_path = write_target.with_name(f".{write_target.name}.bili_tmp_{os.getpid()}_{secrets.token_hex(3)}")
                try:
                    write_target.parent.mkdir(parents=True, exist_ok=True)
                    tmp_path.write_bytes(item["out_bytes"])
                    try:
                        os.chmod(tmp_path, item["orig_mode"])
                    except OSError:
                        pass
                    # Final TOCTOU check immediately before atomic replace
                    if item["existed"] and item.get("orig_mtime_ns") is not None:
                        latest_st = write_target.stat()
                        if latest_st.st_mtime_ns != item["orig_mtime_ns"] or latest_st.st_size != item["orig_size"]:
                            raise OSError("File modified concurrently immediately before replace")
                    os.replace(str(tmp_path), str(write_target))
                except OSError as exc:
                    write_failed = True
                    errors.append({"path": item["rel"], "stage": "write", "error": f"Write failed: {exc}"})
                    item_states.append({"rel": item["rel"], "status": "failed", "error": str(exc)})
                    if not best_effort:
                        # Compensate previously written files in this batch
                        for prev in reversed(written_items):
                            prev_target = prev.get("write_target") or prev["path"]
                            try:
                                if not prev["existed"]:
                                    if prev_target.exists():
                                        prev_target.unlink()
                                else:
                                    ctmp = prev_target.with_name(f".{prev_target.name}.bili_comp_{os.getpid()}_{secrets.token_hex(3)}")
                                    try:
                                        ctmp.write_bytes(prev["orig_bytes"])
                                        try:
                                            os.chmod(ctmp, prev["orig_mode"])
                                        except OSError:
                                            pass
                                        os.replace(str(ctmp), str(prev_target))
                                    finally:
                                        if ctmp.exists():
                                            try:
                                                ctmp.unlink()
                                            except OSError:
                                                pass
                                compensated_files.append(prev["rel"])
                            except OSError as cexc:
                                unrecovered_files.append(prev["rel"])
                                errors.append({"path": prev["rel"], "stage": "compensate", "error": f"Compensation failed: {cexc}"})
                        break
                    continue
                finally:
                    if tmp_path.exists():
                        try:
                            tmp_path.unlink()
                        except OSError:
                            pass

                written_items.append(item)
                item_states.append({"rel": item["rel"], "status": "written", "after_sha256": item.get("after_sha256", "")})
                if on_file_written:
                    on_file_written(write_target)
                f_entry: dict[str, Any] = {
                    "path": item["rel"],
                    "hunks_applied": item["hunks_applied"],
                    "line_delta": item["line_delta"],
                    "eol": item["eol"],
                }
                if item["created"]:
                    f_entry["created"] = True
                if item["auto_shifts"]:
                    f_entry["notes"] = item["auto_shifts"]
                summary_files.append(f_entry)
                if item["diff_text"]:
                    diffs.append(item["diff_text"])

            # Net modified files after any strict-mode compensation
            if write_failed and not best_effort:
                comp_set = set(compensated_files)
                net_summary = [f for f in summary_files if f["path"] not in comp_set]
                wal_status = "aborted" if not unrecovered_files and len(net_summary) == 0 else "partial"
                if wal_id and on_update_wal:
                    try:
                        on_update_wal(wal_id, wal_status, item_states)
                    except Exception:
                        pass
                res_fail: dict[str, Any] = {
                    "ok": False,
                    "stage": "write",
                    "atomic_rollback": len(net_summary) == 0 and len(unrecovered_files) == 0,
                    "partial": len(net_summary) > 0 or len(unrecovered_files) > 0,
                    "files_modified": len(net_summary),
                    "files_validated": len(planned_writes),
                    "files": net_summary,
                    "errors": errors[:20],
                    "compensated": compensated_files,
                    "unrecovered": unrecovered_files,
                }
                if wal_id and wal_status == "partial":
                    res_fail["rollback_id"] = wal_id
                return res_fail

            if wal_id and on_update_wal:
                wal_status = "partial" if write_failed else "committed"
                try:
                    on_update_wal(wal_id, wal_status, item_states)
                except Exception:
                    pass
    else:
        for item in planned_writes:
            f_entry = {
                "path": item["rel"],
                "hunks_applied": item["hunks_applied"],
                "line_delta": item["line_delta"],
                "eol": item["eol"],
            }
            if item["created"]:
                f_entry["created"] = True
            if item["auto_shifts"]:
                f_entry["notes"] = item["auto_shifts"]
            summary_files.append(f_entry)
            if item["diff_text"]:
                diffs.append(item["diff_text"])

    result: dict[str, Any] = {
        "ok": len(errors) == 0,
        "partial": bool(best_effort and errors and summary_files),
        "dry_run": dry_run,
        "best_effort": best_effort,
        "files_modified": 0 if dry_run else len(summary_files),
        "files_validated": len(summary_files),
        "total_hunks": sum(x["hunks_applied"] for x in summary_files),
        "files": summary_files,
    }
    if wal_id:
        result["rollback_id"] = wal_id
    if errors:
        result["errors"] = errors[:20]
    if diffs:
        joined_diff = "\n".join(diffs)
        result["diff"] = truncate_utf8_notice(joined_diff, 3200, "\n... [diff truncated]")

    # Inline verify
    verify_cmd = str(verify or "").strip()
    if verify_cmd and not dry_run:
        t_sec = _clamp_int(verify_timeout_sec, 1, MCP_CALL_BUDGET_SEC, 60)
        max_v = _clamp_int(max_verify_chars, 300, 7500, 4000)
        v_res = run_shell_command(verify_cmd, cwd=base_root, timeout_sec=t_sec, env=e)
        passed = (not v_res["error"]) and (not v_res["timed_out"]) and v_res["exit_code"] == 0
        raw_out = normalize_terminal_output(
            (v_res["stdout"] or "") + ("\n" + v_res["stderr"] if v_res["stderr"] else "")
        ).strip()
        prep = prepare_compact_command_output(
            v_res["stdout"], v_res["stderr"], v_res["exit_code"], timed_out=v_res["timed_out"], error=v_res["error"]
        )
        body = prep["body_text"]
        if v_res["timed_out"]:
            wh = detect_watch_mode_hint(verify_cmd)
            body = f"[TIMEOUT after {t_sec}s]\n{body}" + (f"\n{wh}" if wh else "")
        elif not passed:
            hyd = hydrate_error_context(raw_out, base_root, max_extra_chars=900)
            if hyd:
                body = f"{body}\n{hyd}"
        v_spill = None
        if len(body) > max_v or utf8_len(body) > max_v:
            v_spill = write_spill_file("apply_edits", raw_out or body, env=e)
            body, _ = truncate_head_tail_utf8(body, max_v, max_v)
            if v_spill:
                body += v_spill["footer"]
        v_obj: dict[str, Any] = {
            "command": verify_cmd,
            "exit_code": 124 if v_res["timed_out"] else v_res["exit_code"],
            "passed": passed,
            "duration_sec": round(v_res["duration_ms"] / 1000.0, 2),
            "output": body,
        }
        if not passed:
            v_obj["badge"] = f"[VERIFY FAILED ({format_exit_failure_label(v_obj['exit_code'])}) — fix before proceeding]"
            result["verify_failed"] = True
            result["stage"] = "verify"
        if v_spill:
            v_obj["spill_path"] = v_spill["file_path"]
        result["verify"] = v_obj
        if on_verify_done:
            on_verify_done(passed, int(v_obj["exit_code"] if v_obj["exit_code"] is not None else 1))

    return result


# ---------------------------------------------------------------------------
# 5. `run_checks` (up to 12 cmds, failFast, CI=1, shared budget, hydration, spill)
# ---------------------------------------------------------------------------

_JSON_OBJ_KEY_RE = re.compile(r'^\{\s*"[^"\r\n]*"\s*:')


def decode_stringified_command_spec(raw: str) -> dict[str, Any]:
    trimmed = raw.strip()
    if not (trimmed.startswith("{") and trimmed.endswith("}")):
        if _JSON_OBJ_KEY_RE.match(trimmed):
            return {"kind": "corrupted", "detail": "received truncated JSON object text"}
        return {"kind": "shell"}
    try:
        parsed = json.loads(trimmed)
    except Exception:
        if _JSON_OBJ_KEY_RE.match(trimmed):
            return {"kind": "corrupted", "detail": "received malformed JSON object text"}
        return {"kind": "shell"}
    if not isinstance(parsed, dict):
        return {"kind": "shell"}
    if isinstance(parsed.get("command"), str) and parsed["command"].strip():
        return {"kind": "spec", "spec": parsed}
    return {"kind": "corrupted", "detail": "received JSON object text without a 'command' string"}


def run_checks_fast(
    *,
    commands: Any,
    cwd: str | None = None,
    concurrency: int = 4,
    timeout_sec: int = 60,
    output_mode: str = "compact",
    fail_fast: bool = False,
    max_chars: int = 8_000,
    budget_sec: float = MCP_CALL_BUDGET_SEC,
    env: dict[str, str] | None = None,
    redactor: Callable[[str], str] | None = None,
) -> dict[str, Any]:
    """Full agy-fast v0.3.5 concurrent check runner."""
    parsed_cmds = parse_maybe_json_array(commands)
    if not parsed_cmds["ok"]:
        if parsed_cmds["kind"] == "corrupted_literal":
            return {
                "is_error": True,
                "text": format_corrupted_array_error(
                    "Validation failed",
                    "run_checks",
                    [{"label": "commands", "value": parsed_cmds.get("value"), "expected": "an array of command specs"}],
                    "immediately fall back to a single compound run_command call.",
                ),
            }
        return {
            "is_error": True,
            "text": with_validation_example(
                "Error: 'commands' must be a non-empty array of check commands.",
                TOOL_VALIDATION_EXAMPLES["run_checks"],
            ),
        }

    raw_cmds = parsed_cmds["value"]
    if not raw_cmds:
        return {
            "is_error": True,
            "text": with_validation_example("Error: 'commands' must be a non-empty array.", TOOL_VALIDATION_EXAMPLES["run_checks"]),
        }
    if len(raw_cmds) > MAX_CHECK_COMMANDS:
        return {"is_error": True, "text": f"Error: 'commands' supports at most {MAX_CHECK_COMMANDS} commands per call."}

    base_cwd = Path(os.path.expanduser(cwd)).resolve() if cwd else Path(os.getcwd()).resolve()
    if not base_cwd.is_dir():
        return {"is_error": True, "text": f"Error: cwd is not an existing directory: {base_cwd}"}

    eff_conc = _clamp_int(concurrency, 1, 8, 4)
    default_t = _clamp_int(timeout_sec, 1, MCP_CALL_BUDGET_SEC, 60)
    eff_mode = "full" if str(output_mode or "").strip().lower() == "full" else "compact"
    eff_max_chars = _clamp_int(max_chars, 500, DEFAULT_INLINE_MAX_BYTES, 8_000)
    e = env if env is not None else dict(os.environ)

    normalized: list[dict[str, Any]] = []
    corrupted_cmds: list[dict[str, Any]] = []
    for i, raw in enumerate(raw_cmds):
        spec: dict[str, Any] | None = None
        if isinstance(raw, str):
            dec = decode_stringified_command_spec(raw)
            if dec["kind"] == "corrupted":
                corrupted_cmds.append({"label": f"commands[{i}]", "value": raw, "expected": f"a command object ({dec['detail']})"})
                continue
            spec = dec["spec"] if dec["kind"] == "spec" else {"command": raw}
        elif isinstance(raw, dict):
            spec = raw
        else:
            corrupted_cmds.append({"label": f"commands[{i}]", "value": raw, "expected": "a command string or object"})
            continue

        cmd_str = str(spec.get("command") or "").strip()
        if not cmd_str:
            return {
                "is_error": True,
                "text": with_validation_example(f"Error: commands[{i}] must contain a non-empty 'command' string.", TOOL_VALIDATION_EXAMPLES["run_checks"]),
            }
        spec_cwd = str(spec.get("cwd") or "").strip()
        cmd_cwd = (Path(os.path.expanduser(spec_cwd)) if Path(spec_cwd).is_absolute() else (base_cwd / spec_cwd)).resolve() if spec_cwd else base_cwd
        if not cmd_cwd.is_dir():
            return {"is_error": True, "text": f"Error: commands[{i}].cwd does not exist: {cmd_cwd}"}
        cmd_t = _clamp_int(spec.get("timeoutSec"), 1, MCP_CALL_BUDGET_SEC, default_t)
        name = str(spec.get("name") or "").strip() or f"check-{i + 1}"
        normalized.append({"index": i, "name": name, "command": cmd_str, "cwd": cmd_cwd, "timeout_sec": cmd_t})

    if corrupted_cmds:
        return {
            "is_error": True,
            "text": format_corrupted_array_error(
                "Validation failed",
                "run_checks",
                corrupted_cmds,
                "immediately fall back to a single compound run_command call.",
            ),
        }

    wall_start = time.monotonic()
    safe_budget = max(0.2, float(budget_sec))
    deadline = wall_start + safe_budget
    abort_event = threading.Event() if fail_fast else None

    def _exec_item(spec: dict[str, Any]) -> dict[str, Any]:
        if abort_event is not None and abort_event.is_set():
            return {"spec": spec, "res": None, "passed": False, "skipped_ff": True, "cancelled_ff": False}
        rem = deadline - time.monotonic()
        if rem < 0.15:
            return {"spec": spec, "res": None, "passed": False, "skipped_ff": False, "cancelled_ff": False}
        res = run_shell_command(
            spec["command"],
            cwd=spec["cwd"],
            timeout_sec=min(float(spec["timeout_sec"]), rem),
            env=e,
            abort_event=abort_event,
        )
        if res["aborted"]:
            return {"spec": spec, "res": res, "passed": False, "skipped_ff": False, "cancelled_ff": True}
        passed = (not res["error"]) and (not res["timed_out"]) and res["exit_code"] == 0
        if not passed and abort_event is not None:
            abort_event.set()
        return {"spec": spec, "res": res, "passed": passed, "skipped_ff": False, "cancelled_ff": False}

    # Execute respecting order & concurrency
    outcomes: list[dict[str, Any]] = [{}] * len(normalized)
    if eff_conc == 1 or len(normalized) == 1:
        for idx, sp in enumerate(normalized):
            outcomes[idx] = _exec_item(sp)
    else:
        with concurrent.futures.ThreadPoolExecutor(max_workers=min(eff_conc, len(normalized))) as pool:
            futs = {pool.submit(_exec_item, sp): sp["index"] for sp in normalized}
            for fut in concurrent.futures.as_completed(futs):
                outcomes[futs[fut]] = fut.result()

    wall_ms = int((time.monotonic() - wall_start) * 1000)
    passed_cnt = sum(1 for o in outcomes if o["passed"])
    skipped_cnt = sum(1 for o in outcomes if o["skipped_ff"])
    cancelled_cnt = sum(1 for o in outcomes if o["cancelled_ff"])
    not_run_cnt = sum(1 for o in outcomes if o["res"] is None and not o["skipped_ff"])
    failed_cnt = len(outcomes) - passed_cnt - skipped_cnt - cancelled_cnt - not_run_cnt

    counts = [f"{passed_cnt}/{len(outcomes)} passed"]
    if failed_cnt:
        counts.append(f"{failed_cnt} failed")
    if cancelled_cnt and skipped_cnt:
        counts.append(f"{cancelled_cnt} cancelled, {skipped_cnt} skipped (failFast)")
    elif cancelled_cnt:
        counts.append(f"{cancelled_cnt} cancelled (failFast)")
    elif skipped_cnt:
        counts.append(f"{skipped_cnt} skipped (failFast)")
    if not_run_cnt:
        counts.append(f"{not_run_cnt} not run (call time budget of {int(round(safe_budget))}s used up)")
    summary_hdr = f"Checks: {', '.join(counts)} (wall: {wall_ms}ms)"

    blocks: list[str] = [summary_hdr]
    raw_full_parts: list[str] = [summary_hdr]
    total_raw_bytes = 0
    any_full_pass_trunc = False

    for o in outcomes:
        sp = o["spec"]
        res = o["res"]
        if o["skipped_ff"]:
            blk = f"[SKIP] {sp['name']} (skipped by failFast)"
            blocks.append(blk)
            raw_full_parts.append(blk)
            continue
        if res is None:
            blk = f"[NOT RUN] {sp['name']} (call budget exhausted)"
            blocks.append(blk)
            raw_full_parts.append(blk)
            continue
        dur_s = round(res["duration_ms"] / 1000.0, 2)
        combined_raw = normalize_terminal_output(
            (res["stdout"] or "") + ("\n" + res["stderr"] if res["stderr"] else "")
        ).strip()
        total_raw_bytes += utf8_len(combined_raw)
        if o["cancelled_ff"]:
            blk = f"[CANCELLED] {sp['name']} ({dur_s}s, cancelled by failFast)"
            blocks.append(blk)
            raw_full_parts.append(blk)
            continue

        if o["passed"]:
            prep = prepare_compact_command_output(res["stdout"], res["stderr"], 0)
            raw_full_parts.append(f"[PASS] {sp['name']} ({dur_s}s)\n{combined_raw or '(no output)'}")
            if eff_mode == "full":
                blk = f"[PASS] {sp['name']} ({dur_s}s)\n{combined_raw or '(no output)'}"
            else:
                blk = f"[PASS] {sp['name']} ({dur_s}s): {prep['body_text']}"
            blocks.append(blk)
        else:
            if res["timed_out"]:
                tag = f"TIMEOUT ({sp['timeout_sec']}s)"
                wh = detect_watch_mode_hint(sp["command"])
                body = (combined_raw or "[command timed out]") + (f"\n{wh}" if wh else "")
            elif res["error"]:
                tag = "ERROR"
                body = res["error"]
            else:
                tag = f"FAIL ({format_exit_failure_label(res['exit_code'])})"
                prep = prepare_compact_command_output(res["stdout"], res["stderr"], res["exit_code"])
                body = prep["body_text"] if eff_mode == "compact" else (combined_raw or prep["body_text"])
                hyd = hydrate_error_context(combined_raw, sp["cwd"], max_extra_chars=900)
                if hyd:
                    body = f"{body}\n{hyd}"
            blk = f"[{tag}] {sp['name']} ({dur_s}s)\n{body}"
            blocks.append(blk)
            raw_full_parts.append(f"[{tag}] {sp['name']} ({dur_s}s)\n{combined_raw or body}")

    raw_full = "\n\n".join(raw_full_parts)
    if redactor:
        raw_full = redactor(raw_full)
        blocks = [redactor(b) for b in blocks]

    fitted, truncated = fit_sections_to_byte_budget(blocks, eff_max_chars, DEFAULT_INLINE_MAX_BYTES)
    if truncated and eff_mode == "full" and failed_cnt == 0:
        any_full_pass_trunc = True

    spill_info = None
    if truncated:
        spill_info = write_spill_file("run_checks", raw_full, env=e)
        extras = ""
        if any_full_pass_trunc:
            extras += '\nTip: omit outputMode (defaults to "compact") unless inspecting passing warnings.'
        if spill_info:
            extras += spill_info["footer"]
        if extras:
            if utf8_len(fitted) + utf8_len(extras) <= DEFAULT_INLINE_MAX_BYTES and len(fitted) + len(extras) <= eff_max_chars:
                fitted += extras
            else:
                fitted = truncate_utf8_notice(fitted, min(DEFAULT_INLINE_MAX_BYTES, eff_max_chars), suffix=extras)

    ret_bytes = utf8_len(fitted)
    return {
        "is_error": False,
        "text": fitted,
        "all_passed": failed_cnt == 0 and skipped_cnt == 0 and cancelled_cnt == 0 and not_run_cnt == 0,
        "passed_count": passed_cnt,
        "failed_count": failed_cnt,
        "total_count": len(outcomes),
        "saved_bytes": max(0, total_raw_bytes - ret_bytes),
        "truncated": truncated,
        "spill": spill_info,
    }

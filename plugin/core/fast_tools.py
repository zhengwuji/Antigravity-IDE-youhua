"""Fast-Batch Accelerator Engine for Billion-Context Studio (Pure Python 3.12 Stdlib).

Integrates the highest-leverage latency & quota optimizations inspired by `INK-Q/agy-fast`
directly into Billion-Context's zero-dependency Python architecture:
  1. `apply_edits_fast`: Atomic or best-effort multi-file hunk edits (up to 50 files),
     workspace boundary & secret guard, <=50-line unique drift recovery, CRLF/BOM preservation,
     whitespace mismatch diagnostics, compact diffs, and optional inline `verify`.
  2. `quick_outline_file` / `quick_outline_batch`: 15+ language/format symbol & section outliner
     with Python AST precision + brace/tag/heading tracking and water-fill byte budgeting.
  3. `batch_search_fast`: Up to 20 concurrent queries (`text`, `regex`, `glob`, `fuzzy`, read-only
     `git`), ripgrep-first with automatic Python fallback, fileType/glob auto-recovery, mtime sort,
     and water-fill <= 8.8 KB UTF-8 budgeting.
  4. `read_slices_fast`: Outlines + targeted line slices + compact `lineRanges` ("path:10-20,30-40").
  5. `run_checks_fast`: Up to 12 concurrent verification commands sharing a <=150s MCP budget,
     Windows PowerShell wrapper unwrapping, UTF-8/codepage mixed decoding, process-tree timeout
     termination, and Head-Tail adaptive compact/full output folding.
  6. `build_workspace_snapshot`: <=250ms circuit-broken SessionStart snapshot (2-level tree,
     git branch/dirty summary, package/project scripts, and >24KB oversized rule file warnings).
"""

from __future__ import annotations

import concurrent.futures
import difflib
import fnmatch
import json
import locale
import os
import re
import shlex
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

from core.smart_compressor import (
    MAX_INLINE_UTF8_BYTES,
    _extract_python_ast_skeleton,
    compress_semantic_cli,
    is_binary_media_file,
    truncate_utf8_safe,
)

MCP_CALL_BUDGET_SEC = 150
ANTIGRAVITY_RULE_FILE_MAX_BYTES = 24_000
MAX_DRIFT_RECOVERY_LINES = 50

DEFAULT_IGNORE_DIRS: frozenset[str] = frozenset(
    {
        ".git",
        ".hg",
        ".svn",
        "node_modules",
        "__pycache__",
        ".venv",
        "venv",
        ".tox",
        "dist",
        "build",
        "target",
        ".next",
        ".nuxt",
        ".pytest_cache",
        ".mypy_cache",
        ".ruff_cache",
        ".gradle",
        ".idea",
        ".vs",
        ".gemini",
        "coverage",
    }
)

FILE_TYPE_EXTENSIONS: dict[str, tuple[str, ...]] = {
    "py": (".py", ".pyi"),
    "python": (".py", ".pyi"),
    "ts": (".ts", ".tsx", ".mts", ".cts"),
    "typescript": (".ts", ".tsx", ".mts", ".cts"),
    "js": (".js", ".jsx", ".mjs", ".cjs"),
    "javascript": (".js", ".jsx", ".mjs", ".cjs"),
    "vue": (".vue",),
    "svelte": (".svelte",),
    "html": (".html", ".htm"),
    "css": (".css", ".scss", ".sass", ".less"),
    "go": (".go",),
    "rust": (".rs",),
    "rs": (".rs",),
    "java": (".java",),
    "kotlin": (".kt", ".kts"),
    "kt": (".kt", ".kts"),
    "csharp": (".cs",),
    "cs": (".cs",),
    "c": (".c", ".h"),
    "cpp": (".cpp", ".cc", ".cxx", ".hpp", ".hh", ".hxx", ".h"),
    "swift": (".swift",),
    "gdscript": (".gd",),
    "gd": (".gd",),
    "sh": (".sh", ".bash", ".zsh"),
    "shell": (".sh", ".bash", ".zsh", ".ps1"),
    "ps1": (".ps1", ".psm1"),
    "md": (".md", ".mdx", ".markdown"),
    "markdown": (".md", ".mdx", ".markdown"),
    "json": (".json", ".jsonc"),
    "yaml": (".yaml", ".yml"),
    "yml": (".yaml", ".yml"),
    "toml": (".toml",),
    "sql": (".sql",),
}

# Read-only git allowlist (strictly blocks write/exec/config injection flags)
READONLY_GIT_SUBCOMMANDS: frozenset[str] = frozenset(
    {
        "status",
        "diff",
        "log",
        "show",
        "branch",
        "rev-parse",
        "ls-files",
        "blame",
        "shortlog",
        "describe",
        "tag",
        "remote",
    }
)

FORBIDDEN_GIT_FLAGS: frozenset[str] = frozenset(
    {
        "-c",
        "--config",
        "--config-env",
        "--exec-path",
        "--ext-diff",
        "--textconv",
        "--output",
        "--exec",
        "--upload-pack",
        "--git-dir",
        "--work-tree",
    }
)

FORBIDDEN_GIT_BRANCH_FLAGS: frozenset[str] = frozenset(
    {
        "-d",
        "-D",
        "--delete",
        "-m",
        "-M",
        "--move",
        "-c",
        "-C",
        "--copy",
        "-f",
        "--force",
        "-u",
        "--set-upstream-to",
        "--unset-upstream",
        "--edit-description",
    }
)

FORBIDDEN_GIT_TAG_FLAGS: frozenset[str] = frozenset(
    {
        "-d",
        "--delete",
        "-a",
        "--annotate",
        "-s",
        "--sign",
        "-u",
        "--local-user",
        "-f",
        "--force",
        "-m",
        "--message",
        "-F",
        "--file",
    }
)

ALLOWED_GIT_REMOTE_SUBS: frozenset[str] = frozenset({"show", "get-url"})

ALLOWLISTED_UNWRAP_BINS: frozenset[str] = frozenset(
    {
        "git",
        "python",
        "python3",
        "py",
        "pytest",
        "ruff",
        "mypy",
        "flake8",
        "node",
        "npm",
        "npx",
        "pnpm",
        "yarn",
        "tsc",
        "eslint",
        "vitest",
        "jest",
        "rg",
        "cargo",
        "rustc",
        "go",
        "dotnet",
        "mvn",
        "gradle",
        "make",
        "cmake",
    }
)

_RG_BIN_CACHE: str | None | bool = False


# ------------------------------------------------------------------
# Water-Fill Budgeting, Head-Tail Folding & Decoding Utilities
# ------------------------------------------------------------------


def compute_water_fill_budgets(needs: list[int], total_budget: int, min_share: int = 120) -> list[int]:
    """Distribute byte/char budget fairly across items so small items never starve."""
    n = len(needs)
    if n == 0:
        return []
    budget = max(0, int(total_budget))
    if sum(needs) <= budget:
        return list(needs)

    alloc = [0] * n
    remaining_indices = set(range(n))
    rem_budget = budget

    while remaining_indices and rem_budget > 0:
        fair = rem_budget // len(remaining_indices)
        if fair <= 0:
            for idx in sorted(remaining_indices):
                if rem_budget <= 0:
                    break
                take = min(needs[idx] - alloc[idx], 1)
                alloc[idx] += take
                rem_budget -= take
            break

        progressed = False
        for idx in list(remaining_indices):
            left = needs[idx] - alloc[idx]
            if left <= fair:
                alloc[idx] += left
                rem_budget -= left
                remaining_indices.remove(idx)
                progressed = True
        if not progressed:
            for idx in sorted(remaining_indices):
                alloc[idx] += fair
                rem_budget -= fair
            for idx in sorted(remaining_indices):
                if rem_budget <= 0:
                    break
                if alloc[idx] < needs[idx]:
                    alloc[idx] += 1
                    rem_budget -= 1
            break

    return [max(min(needs[i], min_share), alloc[i]) if budget >= min_share * n else alloc[i] for i in range(n)]


def truncate_head_tail_utf8(
    text: str,
    max_bytes: int = MAX_INLINE_UTF8_BYTES,
    head_ratio: float = 0.58,
) -> tuple[str, bool]:
    """Preserve both leading root-cause lines and trailing stack/summary within UTF-8 byte cap."""
    raw = text.encode("utf-8", errors="replace")
    if len(raw) <= max_bytes:
        return text, False

    marker_tmpl = "\n... [head-tail folded: {omitted:,} bytes omitted] ...\n"
    est_marker = len(marker_tmpl.format(omitted=len(raw)).encode("utf-8"))
    avail = max(128, max_bytes - est_marker)
    head_budget = max(64, int(avail * head_ratio))
    tail_budget = max(64, avail - head_budget)

    head = raw[:head_budget].decode("utf-8", errors="ignore")
    tail = raw[-tail_budget:].decode("utf-8", errors="ignore")
    # Snap head/tail to line boundaries when convenient so lines don't split mid-word
    nl_head = head.rfind("\n")
    if nl_head > len(head) * 0.65:
        head = head[:nl_head]
    nl_tail = tail.find("\n")
    if 0 <= nl_tail < len(tail) * 0.35:
        tail = tail[nl_tail + 1 :]

    omitted = max(1, len(raw) - len(head.encode("utf-8")) - len(tail.encode("utf-8")))
    result = f"{head}{marker_tmpl.format(omitted=omitted)}{tail}"
    return truncate_utf8_safe(result, max_bytes=max_bytes), True


def decode_process_output(raw: bytes) -> str:
    """Decode subprocess bytes as strict UTF-8 first, falling back per-line to OS codepage (e.g. GB18030)."""
    if not raw:
        return ""
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        fallback = "gb18030" if sys.platform == "win32" else (locale.getpreferredencoding(False) or "utf-8")
        if fallback.lower().replace("-", "") == "utf8":
            return raw.decode("utf-8", errors="replace")
        parts: list[str] = []
        for chunk in raw.splitlines(keepends=True):
            try:
                parts.append(chunk.decode("utf-8"))
            except UnicodeDecodeError:
                parts.append(chunk.decode(fallback, errors="replace"))
        return "".join(parts)


def get_ripgrep_bin() -> str | None:
    global _RG_BIN_CACHE
    if _RG_BIN_CACHE is False:
        _RG_BIN_CACHE = shutil.which("rg")
    return _RG_BIN_CACHE if isinstance(_RG_BIN_CACHE, str) else None


# ------------------------------------------------------------------
# Safe Workspace Path Resolution & Windows Subprocess Helpers
# ------------------------------------------------------------------


def resolve_safe_workspace_path(
    root: Path,
    target_path: str,
    allow_outside: bool = False,
    forbid_git_internals: bool = True,
) -> Path:
    """Resolve target_path relative to workspace root and enforce boundary & symlink safety."""
    root_resolved = root.resolve()
    raw = Path(target_path)
    candidate = raw if raw.is_absolute() else (root_resolved / raw)

    # Resolve parent or existing target to detect symlink escapes
    resolved = candidate.resolve()
    if forbid_git_internals:
        norm_parts = [p.lower() for p in resolved.parts]
        if ".git" in norm_parts:
            raise ValueError(f"Refusing to modify .git internals: {target_path}")

    if not allow_outside:
        try:
            resolved.relative_to(root_resolved)
        except ValueError as exc:
            raise ValueError(
                f"Path escapes workspace boundary ('{target_path}' -> '{resolved}', root='{root_resolved}'). "
                "Set BILLION_CONTEXT_ALLOW_OUTSIDE_CWD=1 to override."
            ) from exc
    return resolved


def unwrap_windows_powershell(command: str) -> str:
    """Unwrap trivial `powershell -Command "..."` wrappers around allowlisted binaries on Windows."""
    if sys.platform != "win32":
        return command
    s = command.strip()
    m = re.match(
        r"""^(?:["']?(?:pwsh|powershell)(?:\.exe)?["']?)\s+(?:-(?:NoProfile|NonInteractive|ExecutionPolicy\s+\S+)\s+)*-(?:Command|c)\s+(.+)$""",
        s,
        re.I,
    )
    if not m:
        return command
    inner = m.group(1).strip()
    if len(inner) >= 2 and inner[0] == inner[-1] and inner[0] in ("'", '"'):
        inner = inner[1:-1].strip()
    if not inner:
        return command
    # Keep complex PowerShell syntax / cmdlets / variables untouched
    if re.search(r"(\$env:|\$\(|\b(?:Get|Set|New|Remove|Test|Select|Where|ForEach|Invoke|Write|Out)-[A-Z])", inner):
        return command
    if re.search(r"[|><;&`\r\n]", inner):
        return command
    first_tok = inner.split()[0].strip("'\"").lower()
    base_bin = Path(first_tok).stem.lower()
    if base_bin in ALLOWLISTED_UNWRAP_BINS:
        return inner
    return command


def _kill_process_tree(proc: subprocess.Popen[bytes]) -> None:
    try:
        if sys.platform == "win32":
            subprocess.run(
                ["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                capture_output=True,
                timeout=4,
                check=False,
                creationflags=subprocess.CREATE_NO_WINDOW,
            )
        else:
            proc.kill()
    except Exception:
        try:
            proc.kill()
        except Exception:
            pass


def run_shell_command_safe(
    command: str,
    cwd: str,
    timeout_sec: float = 30.0,
) -> dict[str, Any]:
    """Run a shell command with Windows PS unwrapping, mixed UTF-8/CP decoding, and tree kill on timeout."""
    effective_cmd = unwrap_windows_powershell(command)
    t0 = time.monotonic()
    creationflags = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
    env = dict(os.environ)
    env.setdefault("PYTHONIOENCODING", "utf-8")
    env.setdefault("GIT_TERMINAL_PROMPT", "0")

    proc = subprocess.Popen(
        effective_cmd,
        shell=True,
        cwd=cwd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=env,
        creationflags=creationflags,
    )
    try:
        out_b, err_b = proc.communicate(timeout=max(1.0, float(timeout_sec)))
        elapsed = round(time.monotonic() - t0, 2)
        stdout = decode_process_output(out_b)
        stderr = decode_process_output(err_b)
        combined = stdout + ("\n" + stderr if stderr else "")
        return {
            "exit_code": int(proc.returncode or 0),
            "duration_sec": elapsed,
            "timed_out": False,
            "raw": combined.strip(),
            "unwrapped": effective_cmd != command,
        }
    except subprocess.TimeoutExpired:
        _kill_process_tree(proc)
        try:
            out_b, err_b = proc.communicate(timeout=2)
        except Exception:
            out_b, err_b = b"", b""
        elapsed = round(time.monotonic() - t0, 2)
        partial = (decode_process_output(out_b) + "\n" + decode_process_output(err_b)).strip()
        msg = f"[TIMEOUT after {timeout_sec:.1f}s]" + (f"\n{partial}" if partial else "")
        return {
            "exit_code": 124,
            "duration_sec": elapsed,
            "timed_out": True,
            "raw": msg,
            "unwrapped": effective_cmd != command,
        }


# ------------------------------------------------------------------
# 1. Multi-Language `quick_outline` (15+ Languages/Formats)
# ------------------------------------------------------------------

_JS_TS_EXTS = {".ts", ".tsx", ".mts", ".cts", ".js", ".jsx", ".mjs", ".cjs"}
_C_LIKE_EXTS = {".go", ".rs", ".java", ".kt", ".kts", ".cs", ".swift", ".c", ".h", ".cpp", ".cc", ".cxx", ".hpp"}
_MARKUP_EXTS = {".html", ".htm", ".vue", ".svelte"}
_STYLE_EXTS = {".css", ".scss", ".sass", ".less"}
_SHELL_EXTS = {".sh", ".bash", ".zsh", ".ps1", ".psm1"}

_JS_SYMBOL_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("fn", re.compile(r"^\s*(?:export\s+)?(?:default\s+)?(?:async\s+)?function\s*\*?\s+([A-Za-z_$][\w$]*)\s*[<(]")),
    ("class", re.compile(r"^\s*(?:export\s+)?(?:default\s+)?(?:abstract\s+)?class\s+([A-Za-z_$][\w$]*)")),
    ("interface", re.compile(r"^\s*(?:export\s+)?interface\s+([A-Za-z_$][\w$]*)")),
    ("type", re.compile(r"^\s*(?:export\s+)?type\s+([A-Za-z_$][\w$]*)\s*(?:<[^>]*>)?\s*=")),
    ("enum", re.compile(r"^\s*(?:export\s+)?(?:const\s+)?enum\s+([A-Za-z_$][\w$]*)")),
    (
        "const_fn",
        re.compile(
            r"^\s*(?:export\s+)?(?:const|let|var)\s+([A-Za-z_$][\w$]*)\s*(?::[^=]+)?=\s*(?:async\s*)?(?:\([^)]*\)|[A-Za-z_$][\w$]*)\s*=>"
        ),
    ),
    (
        "route",
        re.compile(
            r"""^\s*(?:app|router|fastify|server)\.(get|post|put|patch|delete|options|all|use)\s*\(\s*(['"`][^'"`]+['"`])"""
        ),
    ),
    ("test", re.compile(r"""^\s*(?:describe|it|test)(?:\.(?:only|skip|each))?\s*\(\s*(['"`][^'"`]{1,60}['"`])""")),
]

_C_LIKE_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("fn", re.compile(r"^\s*(?:pub(?:\([^)]+\))?\s+)?(?:async\s+)?(?:unsafe\s+)?fn\s+([A-Za-z_]\w*)\s*[<(]")),
    ("type", re.compile(r"^\s*(?:pub(?:\([^)]+\))?\s+)?(?:struct|enum|trait|impl|mod)\s+([A-Za-z_][\w<>: ]{0,50})")),
    ("func", re.compile(r"^\s*func\s+(?:\([^)]+\)\s*)?([A-Za-z_]\w*)\s*[(\[]")),
    ("type", re.compile(r"^\s*type\s+([A-Za-z_]\w*)\s+(?:struct|interface)\b")),
    (
        "decl",
        re.compile(
            r"^\s*(?:public|private|protected|internal|static|final|abstract|override|virtual|async|suspend|\s)*"
            r"(?:class|interface|enum|record|struct|protocol|extension)\s+([A-Za-z_]\w*)"
        ),
    ),
    (
        "method",
        re.compile(
            r"^\s*(?:public|private|protected|internal|static|final|override|virtual|async|inline|constexpr|extern)\s+"
            r"[A-Za-z_][\w<>,\[\]\s\*&:]*?\s+([A-Za-z_~]\w*)\s*\([^;]*\)\s*(?:const\s*)?(?:\{|=>)"
        ),
    ),
]


def _find_brace_block_end(lines: list[str], start_idx: int, max_scan: int = 1200) -> int:
    """Find the 1-based end line of a `{ ... }` block starting on or shortly after start_idx."""
    depth = 0
    seen_open = False
    limit = min(len(lines), start_idx + max_scan)
    for idx in range(start_idx, limit):
        line = lines[idx]
        # Quick comment strip for // lines
        code = line.split("//", 1)[0]
        in_str: str | None = None
        esc = False
        for ch in code:
            if esc:
                esc = False
                continue
            if in_str:
                if ch == "\\":
                    esc = True
                elif ch == in_str:
                    in_str = None
                continue
            if ch in ("'", '"', "`"):
                in_str = ch
                continue
            if ch == "{":
                depth += 1
                seen_open = True
            elif ch == "}":
                depth -= 1
                if seen_open and depth <= 0:
                    return idx + 1
        if not seen_open and idx >= start_idx + 3:
            return start_idx + 1
    return min(len(lines), start_idx + 1)


def _outline_js_ts(lines: list[str], max_lines: int) -> list[str]:
    out: list[str] = []
    for idx, line in enumerate(lines):
        if len(out) >= max_lines:
            break
        stripped = line.strip()
        if not stripped or stripped.startswith(("//", "*", "/*")):
            continue
        for kind, pat in _JS_SYMBOL_PATTERNS:
            m = pat.match(line)
            if m:
                end_ln = _find_brace_block_end(lines, idx)
                span = f"L{idx + 1}-{end_ln}" if end_ln > idx + 1 else f"L{idx + 1}"
                out.append(f"{span}: {stripped[:130]}")
                break
    return out


def _outline_c_like(lines: list[str], max_lines: int) -> list[str]:
    out: list[str] = []
    for idx, line in enumerate(lines):
        if len(out) >= max_lines:
            break
        stripped = line.strip()
        if not stripped or stripped.startswith(("//", "*", "/*", "#include", "import ", "package ", "using ")):
            continue
        for _kind, pat in _C_LIKE_PATTERNS:
            if pat.match(line):
                end_ln = _find_brace_block_end(lines, idx)
                span = f"L{idx + 1}-{end_ln}" if end_ln > idx + 1 else f"L{idx + 1}"
                out.append(f"{span}: {stripped[:130]}")
                break
    return out


def _outline_markup(lines: list[str], max_lines: int) -> list[str]:
    out: list[str] = []
    tag_re = re.compile(r"^\s*<(template|script|style|head|body|main|header|footer|section|nav|form)\b[^>]*>", re.I)
    id_re = re.compile(r"""^\s*<([a-zA-Z][\w-]*)[^>]*\bid=["']([^"']+)["']""")
    for idx, line in enumerate(lines):
        if len(out) >= max_lines:
            break
        m_tag = tag_re.match(line)
        if m_tag:
            tag = m_tag.group(1).lower()
            close_pat = re.compile(rf"</{tag}\s*>", re.I)
            end_ln = idx + 1
            for j in range(idx, min(len(lines), idx + 2000)):
                if close_pat.search(lines[j]):
                    end_ln = j + 1
                    break
            span = f"L{idx + 1}-{end_ln}" if end_ln > idx + 1 else f"L{idx + 1}"
            out.append(f"{span}: {line.strip()[:120]}")
            continue
        m_id = id_re.match(line)
        if m_id:
            out.append(f"L{idx + 1}: <{m_id.group(1)} id=\"{m_id.group(2)}\">")
    return out


def _outline_css(lines: list[str], max_lines: int) -> list[str]:
    out: list[str] = []
    sel_re = re.compile(r"^\s*(@media\b|@keyframes\b|@layer\b|@supports\b|:root\b|[.#][A-Za-z_][\w\-]*[^{]*)\{")
    for idx, line in enumerate(lines):
        if len(out) >= max_lines:
            break
        if sel_re.match(line):
            end_ln = _find_brace_block_end(lines, idx, max_scan=300)
            span = f"L{idx + 1}-{end_ln}" if end_ln > idx + 1 else f"L{idx + 1}"
            out.append(f"{span}: {line.strip()[:120]}")
    return out


def _outline_gdscript(lines: list[str], max_lines: int) -> list[str]:
    out: list[str] = []
    gd_re = re.compile(r"^\s*(?:class_name|extends|signal|enum|class|static\s+func|func)\s+.+")
    for idx, line in enumerate(lines):
        if len(out) >= max_lines:
            break
        if gd_re.match(line):
            out.append(f"L{idx + 1}: {line.strip()[:130]}")
    return out


def _outline_shell(lines: list[str], max_lines: int) -> list[str]:
    out: list[str] = []
    sh_re = re.compile(r"^\s*(?:function\s+([A-Za-z_][\w\-]*)|([A-Za-z_]\w*)\s*\(\s*\)\s*\{)")
    for idx, line in enumerate(lines):
        if len(out) >= max_lines:
            break
        if sh_re.match(line):
            end_ln = _find_brace_block_end(lines, idx, max_scan=400)
            span = f"L{idx + 1}-{end_ln}" if end_ln > idx + 1 else f"L{idx + 1}"
            out.append(f"{span}: {line.strip()[:120]}")
    return out


def _outline_markdown(lines: list[str], max_lines: int) -> list[str]:
    out: list[str] = []
    in_fence = False
    for idx, line in enumerate(lines):
        if len(out) >= max_lines:
            break
        s = line.strip()
        if s.startswith("```") or s.startswith("~~~"):
            in_fence = not in_fence
            continue
        if not in_fence and re.match(r"^#{1,4}\s+\S", s):
            out.append(f"L{idx + 1}: {s[:130]}")
    return out


def _outline_json_yaml(lines: list[str], suffix: str, max_lines: int) -> list[str]:
    out: list[str] = []
    if suffix in (".json", ".jsonc"):
        key_re = re.compile(r'^  "([^"]+)"\s*:\s*(.*)$')
        for idx, line in enumerate(lines):
            if len(out) >= max_lines:
                break
            m = key_re.match(line)
            if m:
                val_preview = m.group(2).strip()[:50]
                out.append(f'L{idx + 1}: "{m.group(1)}": {val_preview}')
    else:
        key_re = re.compile(r"^([A-Za-z0-9_.\-]+)\s*:(.*)$")
        for idx, line in enumerate(lines):
            if len(out) >= max_lines:
                break
            m = key_re.match(line)
            if m:
                out.append(f"L{idx + 1}: {m.group(1)}: {m.group(2).strip()[:60]}")
    return out


def quick_outline_file(file_path: str | Path, max_lines: int = 75) -> dict[str, Any]:
    """Extract multi-language symbol/section outline across 15+ formats with exact line ranges."""
    p = Path(file_path)
    if not p.exists() or not p.is_file():
        return {"path": str(file_path), "exists": False, "total_lines": 0, "outline": [], "mode": "missing"}

    raw_bytes = p.stat().st_size
    if is_binary_media_file(p):
        return {
            "path": str(p).replace("\\", "/"),
            "exists": True,
            "size_bytes": raw_bytes,
            "total_lines": 0,
            "symbols_count": 0,
            "outline": [f"[Binary media file: {p.name}, {raw_bytes:,} bytes]"],
            "mode": "binary",
        }

    text = p.read_text(encoding="utf-8", errors="replace")
    lines = text.splitlines()
    suf = p.suffix.lower()

    outline: list[str] | None = None
    mode = "structural_regex"
    if suf in (".py", ".pyi"):
        outline = _extract_python_ast_skeleton(text, max_lines=max_lines)
        if outline:
            mode = "python_ast_skeleton"
    elif suf in _JS_TS_EXTS:
        outline = _outline_js_ts(lines, max_lines=max_lines)
        mode = "js_ts_outline"
    elif suf in _C_LIKE_EXTS:
        outline = _outline_c_like(lines, max_lines=max_lines)
        mode = "c_like_outline"
    elif suf in _MARKUP_EXTS:
        outline = _outline_markup(lines, max_lines=max_lines)
        mode = "markup_outline"
    elif suf in _STYLE_EXTS:
        outline = _outline_css(lines, max_lines=max_lines)
        mode = "style_outline"
    elif suf == ".gd":
        outline = _outline_gdscript(lines, max_lines=max_lines)
        mode = "gdscript_outline"
    elif suf in _SHELL_EXTS:
        outline = _outline_shell(lines, max_lines=max_lines)
        mode = "shell_outline"
    elif suf in (".md", ".mdx", ".markdown"):
        outline = _outline_markdown(lines, max_lines=max_lines)
        mode = "markdown_outline"
    elif suf in (".json", ".jsonc", ".yaml", ".yml", ".toml"):
        outline = _outline_json_yaml(lines, suf, max_lines=max_lines)
        mode = "config_outline"

    if not outline:
        # Generic fallback
        fallback_pats = (
            re.compile(r"^\s*(?:async\s+)?(?:def|function|func|fn|class|struct|enum|interface|type)\s+\S+"),
            re.compile(r"^\s*#{1,4}\s+\S+"),
            re.compile(r"^(?:diff --git|@@\s+-\d+)"),
        )
        outline = []
        for idx, line in enumerate(lines, 1):
            s = line.strip()
            if not s or len(s) > 190:
                continue
            if any(pat.match(line) for pat in fallback_pats):
                outline.append(f"L{idx}: {s[:130]}")
                if len(outline) >= max_lines:
                    break
        mode = "structural_regex"

    return {
        "path": str(p).replace("\\", "/"),
        "exists": True,
        "size_bytes": raw_bytes,
        "total_lines": len(lines),
        "symbols_count": len(outline),
        "outline": outline,
        "mode": mode,
    }


def quick_outline_batch(
    paths: list[str],
    cwd: str | None = None,
    max_chars: int = MAX_INLINE_UTF8_BYTES,
    protect_secrets: bool = True,
    is_sensitive_fn: Any = None,
    redact_fn: Any = None,
) -> tuple[str, int]:
    """Outline up to 40 files in one call using breadth-first water-fill byte budgeting."""
    base = Path(cwd or os.getcwd()).resolve()
    cap_bytes = max(1000, min(MAX_INLINE_UTF8_BYTES, int(max_chars or MAX_INLINE_UTF8_BYTES)))
    items = [str(p) for p in (paths or [])[:40] if str(p).strip()]
    if not items:
        return "Error: 'paths' must be a non-empty array of file paths (1..40).", 0

    sections: list[str] = []
    raw_total = 0
    for opath in items:
        fp = Path(opath) if Path(opath).is_absolute() else (base / opath)
        if protect_secrets and callable(is_sensitive_fn) and is_sensitive_fn(str(fp)):
            sections.append(f"=== OUTLINE {fp.name} (BLOCKED BY SECRET GUARD) ===")
            continue
        info = quick_outline_file(fp, max_lines=65)
        raw_total += int(info.get("size_bytes") or 0)
        if not info.get("exists"):
            sections.append(f"=== OUTLINE {opath} (NOT FOUND) ===")
            continue
        try:
            disp = str(fp.resolve().relative_to(base)).replace("\\", "/")
        except Exception:
            disp = info["path"]
        hdr = f"=== OUTLINE {disp} ({info['total_lines']}L, {info['mode']}) ==="
        body = "\n".join(info["outline"]) or "(empty / no top-level symbols)"
        sections.append(f"{hdr}\n{body}")

    needs = [len(s.encode("utf-8")) for s in sections]
    budgets = compute_water_fill_budgets(needs, max(512, cap_bytes - 4 * len(sections)), min_share=140)
    fitted = [truncate_utf8_safe(sec, max_bytes=b, suffix="\n... [outline capped]") for sec, b in zip(sections, budgets)]
    joined = "\n\n".join(fitted)
    if callable(redact_fn):
        joined = redact_fn(joined)
    capped = truncate_utf8_safe(joined, max_bytes=cap_bytes)
    saved = max(0, raw_total - len(capped.encode("utf-8")))
    return capped, saved


# ------------------------------------------------------------------
# 2. Upgraded `batch_search_fast` (20 Concurrent Queries, rg + Fuzzy + Read-Only Git)
# ------------------------------------------------------------------


def _normalize_glob_pattern(glob_str: str) -> str:
    """Auto-recover common LLM glob mistakes like `*.ts|*.tsx` -> `{*.ts,*.tsx}`."""
    s = (glob_str or "*").strip()
    if not s or s == "*":
        return "*"
    if "|" in s and "{" not in s:
        parts = [p.strip() for p in s.split("|") if p.strip()]
        if len(parts) > 1:
            return "{" + ",".join(parts) + "}"
    return s


def _expand_brace_globs(pattern: str) -> list[str]:
    """Expand a single `{a,b,c}` brace group into multiple fnmatch patterns."""
    m = re.search(r"\{([^{}]+)\}", pattern)
    if not m:
        return [pattern]
    prefix = pattern[: m.start()]
    suffix = pattern[m.end() :]
    out: list[str] = []
    for part in m.group(1).split(","):
        out.extend(_expand_brace_globs(prefix + part.strip() + suffix))
    return out


def _matches_any_glob(rel_posix: str, filename: str, glob_str: str) -> bool:
    if not glob_str or glob_str == "*":
        return True
    pats = _expand_brace_globs(_normalize_glob_pattern(glob_str))
    for p in pats:
        if fnmatch.fnmatch(filename, p) or fnmatch.fnmatch(rel_posix, p):
            return True
        if p.startswith("**/") and (fnmatch.fnmatch(filename, p[3:]) or fnmatch.fnmatch(rel_posix, p[3:])):
            return True
    return False


def validate_readonly_git_args(pattern: str) -> list[str]:
    """Validate and tokenize a read-only git query, rejecting any write/exec/config flags."""
    tokens = shlex.split(pattern.strip(), posix=True)
    if tokens and tokens[0].lower() == "git":
        tokens = tokens[1:]
    if not tokens:
        raise ValueError("Empty git query. Example: 'status --short' or 'log -n 5 --oneline'")
    sub = tokens[0]
    if sub.startswith("-"):
        raise ValueError(f"Git query must start with a read-only subcommand, got '{sub}'")
    if sub not in READONLY_GIT_SUBCOMMANDS:
        raise ValueError(f"Git subcommand '{sub}' is not allowed (read-only allowlist only).")

    for tok in tokens[1:]:
        flag_name = tok.split("=", 1)[0]
        if flag_name in FORBIDDEN_GIT_FLAGS:
            raise ValueError(f"Forbidden git flag: '{flag_name}'")
        if sub == "branch" and (flag_name in FORBIDDEN_GIT_BRANCH_FLAGS or (tok.startswith("-") and not tok.startswith("--") and any(c in tok[1:] for c in "dDmMcCfFu"))):
            raise ValueError(f"Mutating git branch flag blocked: '{tok}'")
        if sub == "tag" and (flag_name in FORBIDDEN_GIT_TAG_FLAGS or (tok.startswith("-") and not tok.startswith("--") and any(c in tok[1:] for c in "dasufmF"))):
            raise ValueError(f"Mutating git tag flag blocked: '{tok}'")

    if sub == "remote" and len(tokens) > 1:
        arg1 = tokens[1]
        if not arg1.startswith("-") and arg1 not in ALLOWED_GIT_REMOTE_SUBS:
            raise ValueError(f"Mutating git remote subcommand blocked: '{arg1}'")
    if sub == "branch" and any(not t.startswith("-") for t in tokens[1:]):
        if "--list" not in tokens and "-l" not in tokens:
            raise ValueError("Positional args to `git branch` require `--list` to guarantee read-only execution.")
    if sub == "tag" and any(not t.startswith("-") for t in tokens[1:]):
        if "--list" not in tokens and "-l" not in tokens:
            raise ValueError("Positional args to `git tag` require `--list` to guarantee read-only execution.")

    return tokens


def _fuzzy_score(pattern: str, candidate: str) -> int:
    """Compute IDE-style fuzzy path score (higher is better, <=0 means no match)."""
    q = pattern.strip().lower()
    if not q:
        return 0
    cand_low = candidate.lower()
    terms = [t for t in re.split(r"[\s/\\_-]+", q) if t]
    if not terms:
        return 0

    total = 0
    basename = Path(cand_low).name
    for term in terms:
        if term in basename:
            total += 120 + (40 if basename.startswith(term) else 0)
            continue
        if term in cand_low:
            total += 80
            continue
        # Ordered subsequence match
        pos = 0
        streak = 0
        sub_score = 0
        for ch in term:
            idx = cand_low.find(ch, pos)
            if idx == -1:
                return 0
            if idx == pos:
                streak += 1
                sub_score += 8 + streak * 2
            elif idx == 0 or cand_low[idx - 1] in "/_- .":
                streak = 1
                sub_score += 12
            else:
                streak = 0
                sub_score += 2
            pos = idx + 1
        total += sub_score
    # Prefer shorter, tighter paths on ties
    return max(1, total - min(30, len(candidate) // 6))


def _walk_workspace_files(root: Path, max_files: int = 8000, timeout_sec: float = 8.0) -> list[Path]:
    deadline = time.monotonic() + timeout_sec
    files: list[Path] = []
    for dirpath, dirnames, filenames in os.walk(root):
        if time.monotonic() > deadline:
            break
        dirnames[:] = [d for d in dirnames if d not in DEFAULT_IGNORE_DIRS and not d.startswith(".gemini")]
        for fn in filenames:
            files.append(Path(dirpath) / fn)
            if len(files) >= max_files:
                return files
    return files


def _run_rg_query(
    rg_bin: str,
    q: dict[str, Any],
    search_root: Path,
    workspace_root: Path,
) -> dict[str, Any] | None:
    """Execute a text/regex query via ripgrep. Returns None if rg is unsuitable or fails to spawn."""
    qtype = str(q.get("type") or "text").lower()
    pattern = str(q.get("pattern") or "")
    output_mode = str(q.get("outputMode") or "content").lower()
    max_hits = max(1, min(200, int(q.get("maxResults") or q.get("max_results") or 20)))
    case_sensitive = q.get("caseSensitive")
    if case_sensitive is None and "case_insensitive" in q:
        case_sensitive = not bool(q.get("case_insensitive"))
    context_lines = max(0, min(10, int(q.get("contextLines") or 0)))
    multiline = bool(q.get("multiline", False))
    file_type = str(q.get("fileType") or "").strip().lower()
    file_glob = _normalize_glob_pattern(str(q.get("glob") or "*"))

    args = [rg_bin, "--no-heading", "--color=never", "--line-number", "--with-filename"]
    if qtype == "text":
        args.append("-F")
    if case_sensitive is False or case_sensitive is None:
        args.append("-i")
    if multiline:
        args.extend(["-U", "--multiline-dotall"])
    if output_mode == "files_with_matches":
        args.append("-l")
    elif output_mode == "count":
        args.append("-c")
    elif context_lines > 0:
        args.extend(["-C", str(context_lines)])

    if file_type:
        exts = FILE_TYPE_EXTENSIONS.get(file_type)
        if exts:
            for ext in exts:
                args.extend(["-g", f"*{ext}"])
        else:
            args.extend(["-t", file_type])

    if file_glob and file_glob != "*":
        for pat in _expand_brace_globs(file_glob):
            args.extend(["-g", pat])

    for ign in (".git", "node_modules", "__pycache__", ".venv", "venv", "dist", "build"):
        args.extend(["-g", f"!{ign}/**"])

    args.extend(["--max-filesize", "1M", "--", pattern, str(search_root)])
    creationflags = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
    try:
        proc = subprocess.run(
            args,
            cwd=str(workspace_root),
            capture_output=True,
            timeout=15,
            check=False,
            creationflags=creationflags,
        )
    except Exception:
        return None

    # rg exit 0 = matches, 1 = no matches, 2 = error
    if proc.returncode not in (0, 1):
        err_txt = decode_process_output(proc.stderr).strip()
        if "regex parse error" in err_txt.lower():
            return {"pattern": pattern, "type": qtype, "error": err_txt[:220]}
        return None

    stdout = decode_process_output(proc.stdout)
    raw_lines = [ln for ln in stdout.splitlines() if ln.strip()]
    matches: list[str] = []
    for ln in raw_lines[:max_hits]:
        # Relativize path prefix cleanly
        cleaned = ln
        try:
            ws_str = str(workspace_root)
            if cleaned.lower().startswith(ws_str.lower()):
                cleaned = cleaned[len(ws_str) :].lstrip("\\/")
        except Exception:
            pass
        cleaned = cleaned.replace("\\", "/")
        matches.append(cleaned[:180])

    return {
        "pattern": pattern,
        "type": qtype,
        "engine": "rg",
        "outputMode": output_mode,
        "hit_count": len(raw_lines),
        "shown": len(matches),
        "matches": matches,
    }


def batch_search_fast(
    queries: list[dict[str, Any]],
    cwd: str | None = None,
    max_chars: int = MAX_INLINE_UTF8_BYTES,
    force_python: bool = False,
    redact_fn: Any = None,
) -> dict[str, Any]:
    """Execute up to 20 heterogeneous queries (`text`/`regex`/`glob`/`fuzzy`/`git`) concurrently."""
    root = Path(cwd or os.getcwd()).resolve()
    cap_bytes = max(500, min(MAX_INLINE_UTF8_BYTES, int(max_chars or MAX_INLINE_UTF8_BYTES)))
    q_list = list(queries or [])[:20]
    if not q_list:
        return {"formatted": "Error: 'queries' must be a non-empty array (1..20).", "query_count": 0, "scanned_bytes": 0}

    rg_bin = None if force_python else get_ripgrep_bin()
    # Lazily walk files only if needed by glob/fuzzy/python fallback
    file_cache: dict[str, list[Path]] = {}

    def _get_files(sub_root: Path) -> list[Path]:
        key = str(sub_root)
        if key not in file_cache:
            file_cache[key] = _walk_workspace_files(sub_root)
        return file_cache[key]

    def _exec_query(q: dict[str, Any]) -> tuple[dict[str, Any], int]:
        qtype = str(q.get("type") or "text").lower()
        pattern = str(q.get("pattern") or "")
        if not pattern:
            return {"pattern": "", "type": qtype, "error": "Missing required 'pattern'."}, 0

        sub_path = str(q.get("path") or "").strip()
        search_root = root
        if sub_path:
            cand = Path(sub_path) if Path(sub_path).is_absolute() else (root / sub_path)
            search_root = cand.resolve()
            if not search_root.exists():
                return {"pattern": pattern, "type": qtype, "error": f"Path not found: {sub_path}"}, 0

        max_hits = max(1, min(200, int(q.get("maxResults") or q.get("max_results") or 20)))

        # 1) Read-only git query
        if qtype == "git":
            try:
                git_args = validate_readonly_git_args(pattern)
            except ValueError as exc:
                return {"pattern": pattern, "type": "git", "error": str(exc)}, 0
            cmd = [
                "git",
                "--no-optional-locks",
                "-c",
                "core.fsmonitor=false",
                "-c",
                "core.quotePath=false",
                "--no-pager",
                *git_args,
            ]
            creationflags = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
            try:
                proc = subprocess.run(
                    cmd,
                    cwd=str(search_root if search_root.is_dir() else search_root.parent),
                    capture_output=True,
                    timeout=12,
                    check=False,
                    creationflags=creationflags,
                )
                out_txt = decode_process_output(proc.stdout)
                err_txt = decode_process_output(proc.stderr)
                combined = (out_txt + ("\n" + err_txt if err_txt and proc.returncode != 0 else "")).strip()
                lines = combined.splitlines()
                return {
                    "pattern": pattern,
                    "type": "git",
                    "exit_code": proc.returncode,
                    "line_count": len(lines),
                    "matches": lines[:max_hits],
                }, len(combined.encode("utf-8"))
            except Exception as exc:
                return {"pattern": pattern, "type": "git", "error": str(exc)}, 0

        # 2) Glob path search (with optional sortBy='mtime')
        if qtype == "glob":
            files = _get_files(search_root) if search_root.is_dir() else [search_root]
            norm_pat = _normalize_glob_pattern(pattern)
            matched_paths: list[Path] = []
            for fp in files:
                try:
                    rel = str(fp.relative_to(root)).replace("\\", "/")
                except Exception:
                    rel = str(fp).replace("\\", "/")
                if _matches_any_glob(rel, fp.name, norm_pat):
                    matched_paths.append(fp)

            sort_by = str(q.get("sortBy") or "path").lower()
            if sort_by == "mtime":
                matched_paths.sort(key=lambda p: p.stat().st_mtime if p.exists() else 0.0, reverse=True)
            else:
                matched_paths.sort(key=lambda p: str(p).lower())

            out_list: list[str] = []
            for fp in matched_paths[:max_hits]:
                try:
                    out_list.append(str(fp.relative_to(root)).replace("\\", "/"))
                except Exception:
                    out_list.append(str(fp).replace("\\", "/"))
            return {
                "pattern": pattern,
                "type": "glob",
                "sortBy": sort_by,
                "hit_count": len(matched_paths),
                "matches": out_list,
            }, len(files) * 40

        # 3) Fuzzy path search
        if qtype == "fuzzy":
            files = _get_files(search_root) if search_root.is_dir() else [search_root]
            scored: list[tuple[int, str]] = []
            for fp in files:
                try:
                    rel = str(fp.relative_to(root)).replace("\\", "/")
                except Exception:
                    rel = str(fp).replace("\\", "/")
                sc = _fuzzy_score(pattern, rel)
                if sc > 0:
                    scored.append((sc, rel))
            scored.sort(key=lambda x: (-x[0], x[1]))
            return {
                "pattern": pattern,
                "type": "fuzzy",
                "hit_count": len(scored),
                "matches": [rel for _, rel in scored[:max_hits]],
            }, len(files) * 40

        # 4) text / regex: try ripgrep first
        if rg_bin and qtype in ("text", "regex"):
            rg_res = _run_rg_query(rg_bin, q, search_root, root)
            if rg_res is not None:
                return rg_res, 16384

        # 5) Pure Python fallback for text / regex
        case_sensitive = q.get("caseSensitive")
        if case_sensitive is None and "case_insensitive" in q:
            case_sensitive = not bool(q.get("case_insensitive"))
        flags = 0 if case_sensitive else re.I
        multiline = bool(q.get("multiline", False))
        if multiline:
            flags |= re.S | re.M
        try:
            rx = re.compile(pattern if qtype == "regex" else re.escape(pattern), flags)
        except re.error as exc:
            return {"pattern": pattern, "type": qtype, "error": str(exc)}, 0

        file_glob = str(q.get("glob") or "*")
        file_type = str(q.get("fileType") or "").strip().lower()
        allowed_exts = FILE_TYPE_EXTENSIONS.get(file_type) if file_type else None
        output_mode = str(q.get("outputMode") or "content").lower()
        context_lines = max(0, min(10, int(q.get("contextLines") or 0)))

        files = _get_files(search_root) if search_root.is_dir() else [search_root]
        hits: list[str] = []
        scanned = 0
        for fp in files:
            if is_binary_media_file(fp):
                continue
            if allowed_exts and fp.suffix.lower() not in allowed_exts:
                continue
            try:
                rel = str(fp.relative_to(root)).replace("\\", "/")
            except Exception:
                rel = str(fp).replace("\\", "/")
            if not _matches_any_glob(rel, fp.name, file_glob):
                continue
            try:
                st = fp.stat()
                if st.st_size > 512_000:
                    continue
                scanned += min(st.st_size, 8192)
                txt = fp.read_text(encoding="utf-8", errors="ignore")
            except Exception:
                continue

            if multiline:
                found = list(rx.finditer(txt))
                if not found:
                    continue
                if output_mode == "files_with_matches":
                    hits.append(rel)
                elif output_mode == "count":
                    hits.append(f"{rel}:{len(found)}")
                else:
                    for m in found:
                        lno = txt.count("\n", 0, m.start()) + 1
                        snippet = m.group(0).replace("\n", "\\n")[:150]
                        hits.append(f"{rel}:{lno}: {snippet}")
                        if len(hits) >= max_hits:
                            break
            else:
                lines = txt.splitlines()
                file_hit_lines = [i for i, ln in enumerate(lines) if rx.search(ln)]
                if not file_hit_lines:
                    continue
                if output_mode == "files_with_matches":
                    hits.append(rel)
                elif output_mode == "count":
                    hits.append(f"{rel}:{len(file_hit_lines)}")
                else:
                    for idx in file_hit_lines:
                        if context_lines > 0:
                            lo = max(0, idx - context_lines)
                            hi = min(len(lines), idx + context_lines + 1)
                            block = " | ".join(f"{k + 1}:{lines[k].strip()[:80]}" for k in range(lo, hi))
                            hits.append(f"{rel}:{idx + 1}: {block[:175]}")
                        else:
                            hits.append(f"{rel}:{idx + 1}: {lines[idx].strip()[:150]}")
                        if len(hits) >= max_hits:
                            break
            if len(hits) >= max_hits:
                break

        return {
            "pattern": pattern,
            "type": qtype,
            "engine": "python",
            "outputMode": output_mode,
            "hit_count": len(hits),
            "matches": hits,
        }, scanned

    max_workers = min(6, max(1, len(q_list)))
    with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as pool:
        outcomes = list(pool.map(_exec_query, q_list))

    results = [o[0] for o in outcomes]
    total_scanned = sum(o[1] for o in outcomes)

    # Water-fill formatting across queries so one huge query never starves the rest
    per_q_blocks: list[str] = []
    for idx, r in enumerate(results, 1):
        hdr = f"### Q{idx} [{r.get('type', '?')}] `{r.get('pattern', '')}`"
        if "error" in r:
            per_q_blocks.append(f"{hdr}\nERROR: {r['error']}")
            continue
        meta_bits = []
        if "hit_count" in r:
            meta_bits.append(f"hits={r['hit_count']}")
        if "engine" in r:
            meta_bits.append(f"engine={r['engine']}")
        if "exit_code" in r:
            meta_bits.append(f"exit={r['exit_code']}")
        meta = f" ({', '.join(meta_bits)})" if meta_bits else ""
        matches = r.get("matches") or []
        body = "\n".join(matches) if matches else "(no matches)"
        per_q_blocks.append(f"{hdr}{meta}\n{body}")

    needs = [len(b.encode("utf-8")) for b in per_q_blocks]
    root_hdr = f"[batch_search root={str(root).replace(chr(92), '/')} | queries={len(q_list)}]"
    avail = max(400, cap_bytes - len(root_hdr.encode("utf-8")) - 4 * len(per_q_blocks) - 32)
    budgets = compute_water_fill_budgets(needs, avail, min_share=140)
    fitted = [truncate_utf8_safe(blk, max_bytes=b, suffix="\n... [query capped]") for blk, b in zip(per_q_blocks, budgets)]
    final_txt = root_hdr + "\n\n" + "\n\n".join(fitted)
    if callable(redact_fn):
        final_txt = redact_fn(final_txt)
    capped = truncate_utf8_safe(final_txt, max_bytes=cap_bytes)
    return {
        "formatted": capped,
        "query_count": len(q_list),
        "scanned_bytes": total_scanned,
        "results": results,
    }


# ------------------------------------------------------------------
# 3. Upgraded `read_slices_fast` (Outlines + Slices + Compact `lineRanges`)
# ------------------------------------------------------------------


def _parse_line_range_shorthand(spec: str) -> tuple[str, list[list[int]]]:
    """Parse shorthand like `'src/app.py:10-30,55-80'` or `'C:/a/b.py:1-20'`."""
    s = spec.strip()
    # Split on the LAST colon so Windows drive letters (`C:\...`) stay intact
    colon_idx = s.rfind(":")
    if colon_idx <= 1:
        return s, [[1, 120]]
    path_part = s[:colon_idx].strip()
    ranges_part = s[colon_idx + 1 :].strip()
    ranges: list[list[int]] = []
    for tok in ranges_part.split(","):
        tok = tok.strip()
        if not tok:
            continue
        if "-" in tok:
            a, b = tok.split("-", 1)
            try:
                ranges.append([int(a.strip()), int(b.strip())])
            except ValueError:
                continue
        else:
            try:
                ln = int(tok)
                ranges.append([ln, ln])
            except ValueError:
                continue
    return path_part, (ranges or [[1, 120]])


def read_slices_fast(
    outlines: list[str] | None = None,
    slices: list[dict[str, Any]] | None = None,
    line_ranges: list[str] | None = None,
    cwd: str | None = None,
    max_chars: int = MAX_INLINE_UTF8_BYTES,
    protect_secrets: bool = True,
    is_sensitive_fn: Any = None,
    redact_fn: Any = None,
) -> tuple[str, int]:
    """Batch-extract multi-language outlines and/or targeted line slices with water-fill budgeting."""
    base = Path(cwd or os.getcwd()).resolve()
    cap_bytes = max(1000, min(MAX_INLINE_UTF8_BYTES, int(max_chars or MAX_INLINE_UTF8_BYTES)))
    sections: list[str] = []
    raw_total = 0

    for opath in (outlines or [])[:40]:
        fp = Path(opath) if Path(opath).is_absolute() else (base / opath)
        if protect_secrets and callable(is_sensitive_fn) and is_sensitive_fn(str(fp)):
            sections.append(f"=== OUTLINE {fp.name} (BLOCKED BY SECRET GUARD) ===")
            continue
        info = quick_outline_file(fp, max_lines=55)
        raw_total += int(info.get("size_bytes") or 0)
        hdr = f"=== OUTLINE {info['path']} ({info.get('total_lines', 0)} lines) ==="
        sections.append(hdr + "\n" + ("\n".join(info["outline"]) or "(empty/no symbols)"))

    combined_slices: list[dict[str, Any]] = list(slices or [])
    for lr in (line_ranges or []):
        if isinstance(lr, str) and lr.strip():
            p_str, rngs = _parse_line_range_shorthand(lr)
            combined_slices.append({"path": p_str, "ranges": rngs})

    for sl in combined_slices[:30]:
        if isinstance(sl, str):
            spath, rngs = _parse_line_range_shorthand(sl)
        else:
            spath = str(sl.get("path") or "")
            rngs = sl.get("ranges") or [[1, 120]]
        fp = Path(spath) if Path(spath).is_absolute() else (base / spath)
        if not fp.exists() or not fp.is_file():
            sections.append(f"=== SLICE {spath} (NOT FOUND) ===")
            continue
        if protect_secrets and callable(is_sensitive_fn) and is_sensitive_fn(str(fp)):
            sections.append(f"=== SLICE {fp.name} (BLOCKED BY SECRET GUARD) ===")
            continue
        raw_total += fp.stat().st_size
        lines = fp.read_text(encoding="utf-8", errors="replace").splitlines()
        for rng in rngs[:8]:
            s_idx = max(1, int(rng[0]))
            e_idx = min(len(lines), int(rng[1]))
            if s_idx > len(lines):
                sections.append(f"=== SLICE {fp.name}:{s_idx}-{e_idx} (EOF at L{len(lines)}) ===")
                continue
            body = "\n".join(f"{i}: {lines[i - 1]}" for i in range(s_idx, e_idx + 1))
            sections.append(f"=== SLICE {fp.name}:{s_idx}-{e_idx} ===\n{body}")

    if not sections:
        return "Provide at least one of 'outlines', 'slices', or 'lineRanges'.", 0

    needs = [len(s.encode("utf-8")) for s in sections]
    budgets = compute_water_fill_budgets(needs, max(512, cap_bytes - 4 * len(sections)), min_share=150)
    fitted = [truncate_utf8_safe(sec, max_bytes=b, suffix="\n... [slice capped]") for sec, b in zip(sections, budgets)]
    joined = "\n\n".join(fitted)
    if callable(redact_fn):
        joined = redact_fn(joined)
    capped = truncate_utf8_safe(joined, max_bytes=cap_bytes)
    saved = max(0, raw_total - len(capped.encode("utf-8")))
    return capped, saved


# ------------------------------------------------------------------
# 4. Atomic / Best-Effort Multi-File `apply_edits_fast` + Inline Verify
# ------------------------------------------------------------------


def _compute_line_starts(text: str) -> list[int]:
    starts = [0]
    pos = 0
    while True:
        nl = text.find("\n", pos)
        if nl == -1:
            break
        starts.append(nl + 1)
        pos = nl + 1
    return starts


def _offset_to_line(line_starts: list[int], offset: int) -> int:
    lo, hi = 0, len(line_starts) - 1
    while lo <= hi:
        mid = (lo + hi) >> 1
        if line_starts[mid] <= offset:
            lo = mid + 1
        else:
            hi = mid - 1
    return max(1, hi + 1)


def _find_all_occurrences(haystack: str, needle: str, start: int = 0, end: int | None = None) -> list[int]:
    if not needle:
        return []
    hi = len(haystack) if end is None else end
    positions: list[int] = []
    pos = start
    while pos <= hi - len(needle):
        idx = haystack.find(needle, pos, hi)
        if idx == -1:
            break
        positions.append(idx)
        pos = idx + max(1, len(needle))
    return positions


def _format_nearby_snippet(file_lines: list[str], center_start: int | None, center_end: int | None) -> str:
    if center_start is None and center_end is None:
        return ""
    lo = max(1, (center_start or center_end or 1) - 2)
    hi = min(len(file_lines), (center_end or center_start or 1) + 2)
    if lo > hi:
        return ""
    hi = min(hi, lo + 18)
    snippet = "\n".join(f"    {ln}: {file_lines[ln - 1][:140]}" for ln in range(lo, hi + 1))
    return f"\n  Nearby lines ({lo}-{hi}):\n{snippet}"


def _compact_unified_diff(old_text: str, new_text: str, rel_path: str, context: int = 2) -> str:
    """Generate a compact unified diff with autojunk=False so repeated lines never bloat diffs."""
    a = old_text.splitlines(keepends=True)
    b = new_text.splitlines(keepends=True)
    sm = difflib.SequenceMatcher(None, a, b, autojunk=False)
    groups = list(sm.get_grouped_opcodes(context))
    if not groups:
        return ""
    out = [f"--- a/{rel_path}\n", f"+++ b/{rel_path}\n"]
    for group in groups:
        first, last = group[0], group[-1]
        a_start, a_len = first[1] + 1, last[2] - first[1]
        b_start, b_len = first[3] + 1, last[4] - first[3]
        out.append(f"@@ -{a_start},{a_len} +{b_start},{b_len} @@\n")
        for tag, i1, i2, j1, j2 in group:
            if tag == "equal":
                for line in a[i1:i2]:
                    out.append(" " + line)
            else:
                if tag in ("replace", "delete"):
                    for line in a[i1:i2]:
                        out.append("-" + line)
                if tag in ("replace", "insert"):
                    for line in b[j1:j2]:
                        out.append("+" + line)
    return "".join(out)


def _diagnose_whitespace_mismatch(file_lines: list[str], norm_target: str) -> str:
    t_lines = [ln.strip() for ln in norm_target.splitlines() if ln.strip()]
    if not t_lines:
        return ""
    anchor = max(t_lines, key=len)
    for idx, fl in enumerate(file_lines):
        if fl.strip() == anchor:
            f_has_tab = "\t" in fl[: len(fl) - len(fl.lstrip())]
            t_first = next((ln for ln in norm_target.splitlines() if ln.strip() == anchor), "")
            t_has_tab = "\t" in t_first[: len(t_first) - len(t_first.lstrip())]
            if f_has_tab != t_has_tab:
                return f" Hint: indentation mismatch around L{idx + 1} (file uses {'tabs' if f_has_tab else 'spaces'})."
            return f" Hint: stripped text matches around L{idx + 1}; check exact leading/trailing whitespace."
    return ""


def _plan_single_file_edit(
    root: Path,
    spec: dict[str, Any],
    allow_outside: bool,
    protect_secrets: bool,
    is_sensitive_fn: Any,
    include_diff: bool,
) -> dict[str, Any]:
    path_str = str(spec.get("path") or "").strip()
    if not path_str:
        raise ValueError("Edit entry missing 'path'.")

    abs_path = resolve_safe_workspace_path(root, path_str, allow_outside=allow_outside, forbid_git_internals=True)
    if protect_secrets and callable(is_sensitive_fn) and is_sensitive_fn(str(abs_path)):
        raise ValueError(f"Blocked editing sensitive file: {abs_path.name}")

    try:
        rel_path = str(abs_path.relative_to(root.resolve())).replace("\\", "/")
    except Exception:
        rel_path = str(abs_path).replace("\\", "/")

    has_create = "create" in spec and spec.get("create") is not None
    has_hunks = "hunks" in spec and spec.get("hunks") is not None
    if has_create == has_hunks:
        raise ValueError(f"{rel_path}: specify exactly one of 'create' or 'hunks'.")

    existed = abs_path.exists()
    if has_create:
        if existed and not bool(spec.get("overwrite", False)):
            raise ValueError(f"{rel_path}: file already exists (pass overwrite=true to replace).")
        new_text = str(spec["create"])
        orig_text = abs_path.read_text(encoding="utf-8", errors="replace") if existed else ""
        diff_txt = _compact_unified_diff(orig_text, new_text, rel_path, context=2) if include_diff else ""
        return {
            "abs_path": abs_path,
            "rel_path": rel_path,
            "existed": existed,
            "created": not existed,
            "has_bom": False,
            "use_crlf": False,
            "new_content": new_text,
            "hunk_count": 1,
            "line_delta": len(new_text.splitlines()) - len(orig_text.splitlines()),
            "is_noop": existed and orig_text == new_text,
            "shifted": [],
            "diff_text": diff_txt,
        }

    if not existed or not abs_path.is_file():
        raise ValueError(f"{rel_path}: target file does not exist (use 'create' to create a new file).")

    raw_bytes = abs_path.read_bytes()
    has_bom = raw_bytes.startswith(b"\xef\xbb\xbf")
    text_raw = raw_bytes[3:].decode("utf-8") if has_bom else raw_bytes.decode("utf-8")
    crlf_count = text_raw.count("\r\n")
    lf_only_count = text_raw.count("\n") - crlf_count
    use_crlf = crlf_count > 0 and crlf_count >= lf_only_count
    norm_text = text_raw.replace("\r\n", "\n")

    hunks = spec.get("hunks")
    if not isinstance(hunks, list) or not hunks:
        raise ValueError(f"{rel_path}: 'hunks' must be a non-empty array.")

    line_starts = _compute_line_starts(norm_text)
    file_lines = norm_text.splitlines()
    total_lines = len(line_starts)
    spans: list[tuple[int, int, str, int]] = []
    shifted: list[str] = []

    for h_idx, h in enumerate(hunks):
        if not isinstance(h, dict):
            raise ValueError(f"{rel_path} hunk[{h_idx}]: expected object.")
        if "target" not in h or "replacement" not in h:
            raise ValueError(f"{rel_path} hunk[{h_idx}]: 'target' and 'replacement' are required.")
        norm_target = str(h["target"]).replace("\r\n", "\n")
        norm_repl = str(h["replacement"]).replace("\r\n", "\n")
        if not norm_target:
            raise ValueError(f"{rel_path} hunk[{h_idx}]: 'target' must not be empty.")

        s_line = int(h["startLine"]) if h.get("startLine") is not None else None
        e_line = int(h["endLine"]) if h.get("endLine") is not None else None
        replace_all = bool(h.get("replaceAll", False))

        if s_line is not None and s_line < 1:
            raise ValueError(f"{rel_path} hunk[{h_idx}]: startLine must be >= 1.")
        if e_line is not None and s_line is not None and e_line < s_line:
            raise ValueError(f"{rel_path} hunk[{h_idx}]: startLine ({s_line}) > endLine ({e_line}).")

        if s_line is not None or e_line is not None:
            sl = s_line or 1
            el = min(total_lines, e_line or total_lines)
            win_start = line_starts[sl - 1] if sl <= total_lines else len(norm_text)
            win_end = line_starts[el] if el < total_lines else len(norm_text)
        else:
            win_start, win_end = 0, len(norm_text)

        matches = _find_all_occurrences(norm_text, norm_target, win_start, win_end)

        # Auto-recover globally unique line drift <= MAX_DRIFT_RECOVERY_LINES
        if not matches and (s_line is not None or e_line is not None) and not replace_all:
            global_matches = _find_all_occurrences(norm_text, norm_target)
            if len(global_matches) == 1:
                actual_line = _offset_to_line(line_starts, global_matches[0])
                ref_line = s_line if s_line is not None else e_line or actual_line
                drift = abs(actual_line - ref_line)
                if drift <= MAX_DRIFT_RECOVERY_LINES:
                    matches = global_matches
                    shifted.append(f"hunk[{h_idx}] L{ref_line}->L{actual_line}")

        if not matches:
            ws_hint = _diagnose_whitespace_mismatch(file_lines, norm_target)
            nearby = _format_nearby_snippet(file_lines, s_line, e_line)
            raise ValueError(f"{rel_path} hunk[{h_idx}]: target not found.{ws_hint}{nearby}")

        if len(matches) > 1 and not replace_all:
            found_lines = ", ".join(f"L{_offset_to_line(line_starts, p)}" for p in matches[:6])
            raise ValueError(
                f"{rel_path} hunk[{h_idx}]: target matched {len(matches)} times ({found_lines}). "
                "Add surrounding context, pass startLine/endLine, or set replaceAll=true."
            )

        for pos in matches:
            spans.append((pos, pos + len(norm_target), norm_repl, h_idx))

    # Overlap validation
    spans.sort(key=lambda x: (x[0], x[1]))
    for i in range(1, len(spans)):
        if spans[i][0] < spans[i - 1][1]:
            raise ValueError(
                f"{rel_path}: overlapping hunks [{spans[i - 1][3]}] and [{spans[i][3]}]."
            )

    # Apply spans from back to front
    pieces: list[str] = []
    cursor = 0
    for st, ed, repl, _ in spans:
        pieces.append(norm_text[cursor:st])
        pieces.append(repl)
        cursor = ed
    pieces.append(norm_text[cursor:])
    new_norm = "".join(pieces)

    diff_txt = _compact_unified_diff(norm_text, new_norm, rel_path, context=2) if include_diff else ""

    final_text = new_norm.replace("\n", "\r\n") if use_crlf else new_norm
    return {
        "abs_path": abs_path,
        "rel_path": rel_path,
        "existed": True,
        "created": False,
        "has_bom": has_bom,
        "use_crlf": use_crlf,
        "new_content": final_text,
        "hunk_count": len(spans),
        "line_delta": len(new_norm.splitlines()) - len(norm_text.splitlines()),
        "is_noop": new_norm == norm_text,
        "shifted": shifted,
        "diff_text": diff_txt,
    }


def apply_edits_fast(
    edits: list[dict[str, Any]] | str,
    cwd: str | None = None,
    dry_run: bool = False,
    best_effort: bool = False,
    diff: bool = False,
    verify: str | dict[str, Any] | None = None,
    verify_timeout_sec: int = 45,
    max_verify_chars: int = 4000,
    protect_secrets: bool = True,
    allow_outside: bool | None = None,
    is_sensitive_fn: Any = None,
    redact_fn: Any = None,
) -> dict[str, Any]:
    """Atomically (or best-effort) apply up to 50 file edits with optional inline verification."""
    root = Path(cwd or os.getcwd()).resolve()
    allow_out = (
        bool(allow_outside)
        if allow_outside is not None
        else (os.environ.get("BILLION_CONTEXT_ALLOW_OUTSIDE_CWD") == "1")
    )

    if isinstance(edits, str):
        try:
            edits = json.loads(edits)
        except json.JSONDecodeError as exc:
            return {"ok": False, "modified_files": [], "formatted": f"Error: invalid JSON in 'edits': {exc}"}

    if not isinstance(edits, list) or not edits:
        return {"ok": False, "modified_files": [], "formatted": "Error: 'edits' must be a non-empty array (1..50)."}
    if len(edits) > 50:
        return {"ok": False, "modified_files": [], "formatted": "Error: 'edits' supports at most 50 files per call."}

    # Reject duplicate target paths in one batch to keep atomicity clean
    seen_targets: set[str] = set()
    plans: list[dict[str, Any]] = []
    errors: list[str] = []

    for idx, item in enumerate(edits):
        if not isinstance(item, dict):
            msg = f"edits[{idx}]: expected object."
            if best_effort:
                errors.append(msg)
                continue
            return {"ok": False, "modified_files": [], "formatted": f"Edit aborted (0 files written): {msg}"}
        try:
            plan = _plan_single_file_edit(
                root,
                item,
                allow_outside=allow_out,
                protect_secrets=protect_secrets,
                is_sensitive_fn=is_sensitive_fn,
                include_diff=diff,
            )
            key = str(plan["abs_path"]).lower() if sys.platform == "win32" else str(plan["abs_path"])
            if key in seen_targets:
                raise ValueError(f"{plan['rel_path']}: duplicate file entry in same edits batch (combine hunks into one entry).")
            seen_targets.add(key)
            plans.append(plan)
        except Exception as exc:
            if best_effort:
                errors.append(str(exc))
            else:
                return {
                    "ok": False,
                    "modified_files": [],
                    "formatted": truncate_utf8_safe(f"Edit aborted (0 files written):\n- {exc}", max_bytes=MAX_INLINE_UTF8_BYTES),
                }

    modified_files: list[str] = []
    written_summaries: list[str] = []
    if not dry_run:
        for plan in plans:
            if plan["is_noop"]:
                written_summaries.append(f"  = {plan['rel_path']} (no-op)")
                continue
            abs_p: Path = plan["abs_path"]
            abs_p.parent.mkdir(parents=True, exist_ok=True)
            data = plan["new_content"].encode("utf-8")
            if plan["has_bom"]:
                data = b"\xef\xbb\xbf" + data
            tmp_p = abs_p.with_name(f".{abs_p.name}.bc_tmp_{os.getpid()}")
            tmp_p.write_bytes(data)
            os.replace(tmp_p, abs_p)
            modified_files.append(str(abs_p))
            sign = "+" if plan["line_delta"] >= 0 else ""
            tag = "CREATE" if plan["created"] else "EDIT"
            drift_note = f" [auto-shifted: {', '.join(plan['shifted'])}]" if plan["shifted"] else ""
            written_summaries.append(
                f"  [{tag}] {plan['rel_path']} ({plan['hunk_count']} hunk(s), {sign}{plan['line_delta']}L){drift_note}"
            )
    else:
        for plan in plans:
            sign = "+" if plan["line_delta"] >= 0 else ""
            tag = "DRY-CREATE" if plan["created"] else "DRY-EDIT"
            written_summaries.append(f"  [{tag}] {plan['rel_path']} ({plan['hunk_count']} hunk(s), {sign}{plan['line_delta']}L)")

    header = (
        f"[apply_edits {'DRY-RUN' if dry_run else 'APPLIED'}] "
        f"ok={len(plans)}, failed={len(errors)}, modified={len(modified_files)}"
    )
    parts = [header] + written_summaries

    if errors:
        parts.append("\nFailed entries:")
        parts.extend(f"  - {e}" for e in errors)

    verify_passed: bool | None = None
    verify_status_str: str | None = None
    if verify and not dry_run and (len(plans) > 0):
        if isinstance(verify, dict):
            v_cmd = str(verify.get("command") or "").strip()
            v_cwd = str(verify.get("cwd") or root)
            v_timeout = max(2, min(120, int(verify.get("timeoutSec") or verify_timeout_sec)))
        else:
            v_cmd = str(verify).strip()
            v_cwd = str(root)
            v_timeout = max(2, min(120, int(verify_timeout_sec)))

        if v_cmd:
            v_cwd_path = resolve_safe_workspace_path(root, v_cwd, allow_outside=allow_out, forbid_git_internals=False)
            vres = run_shell_command_safe(v_cmd, cwd=str(v_cwd_path), timeout_sec=v_timeout)
            verify_passed = vres["exit_code"] == 0
            verify_status_str = "PASS" if verify_passed else f"FAIL (exit {vres['exit_code']})"
            v_budget = max(300, min(7500, int(max_verify_chars or 4000)))
            v_trimmed, _, _ = compress_semantic_cli(
                vres["raw"],
                cmd=v_cmd,
                exit_code=vres["exit_code"],
                max_bytes=v_budget,
                redact_fn=redact_fn,
            )
            if vres["exit_code"] != 0 and len(v_trimmed.encode("utf-8")) > v_budget:
                v_trimmed, _ = truncate_head_tail_utf8(v_trimmed, max_bytes=v_budget)
            v_exit = vres["exit_code"]
            v_tag = "PASS" if verify_passed else f"FAIL (exit {v_exit})"
            parts.append(
                f"\n[VERIFY {v_tag}] `{v_cmd}` ({vres['duration_sec']}s)\n{v_trimmed or '(no output)'}"
            )

    # Append optional compact diff AFTER verify so verification output is never truncated away
    if diff:
        diffs = [p["diff_text"] for p in plans if p.get("diff_text")]
        if diffs:
            parts.append("\nDiff:\n" + "\n".join(diffs))

    final_txt = "\n".join(parts)
    if callable(redact_fn):
        final_txt = redact_fn(final_txt)
    capped = truncate_utf8_safe(final_txt, max_bytes=MAX_INLINE_UTF8_BYTES)
    overall_ok = (len(errors) == 0) and (verify_passed is not False)
    return {
        "ok": overall_ok,
        "modified_files": modified_files,
        "verify_passed": verify_passed,
        "verify_status": verify_status_str,
        "formatted": capped,
    }


# ------------------------------------------------------------------
# 5. Upgraded `run_checks_fast` (12 Concurrent Commands, Head-Tail, 150s Budget)
# ------------------------------------------------------------------


def run_checks_fast(
    commands: list[dict[str, Any] | str],
    cwd: str | None = None,
    concurrency: int = 4,
    timeout_sec: int = 30,
    output_mode: str = "compact",
    max_chars: int = MAX_INLINE_UTF8_BYTES,
    call_budget_sec: int = MCP_CALL_BUDGET_SEC,
    redact_fn: Any = None,
) -> dict[str, Any]:
    """Run up to 12 independent checks concurrently with shared call budget & Head-Tail folding."""
    work_dir = str(Path(cwd or os.getcwd()).resolve())
    items_raw = list(commands or [])[:12]
    if not items_raw:
        return {"formatted": "Error: 'commands' must be a non-empty array (1..12).", "failing": 0, "total": 0, "saved_bytes": 0}

    cap_bytes = max(500, min(MAX_INLINE_UTF8_BYTES, int(max_chars or MAX_INLINE_UTF8_BYTES)))
    mode = "full" if str(output_mode or "compact").lower() == "full" else "compact"
    max_workers = max(1, min(8, int(concurrency or 4), len(items_raw)))
    deadline = time.monotonic() + max(5, min(MCP_CALL_BUDGET_SEC, int(call_budget_sec or MCP_CALL_BUDGET_SEC)))

    specs: list[dict[str, Any]] = []
    for idx, it in enumerate(items_raw):
        if isinstance(it, str):
            specs.append({"name": it[:48], "command": it, "cwd": work_dir, "timeoutSec": timeout_sec})
        else:
            cmd_s = str(it.get("command") or "")
            specs.append(
                {
                    "name": str(it.get("name") or cmd_s[:48] or f"check_{idx + 1}"),
                    "command": cmd_s,
                    "cwd": str(it.get("cwd") or work_dir),
                    "timeoutSec": max(2, min(150, int(it.get("timeoutSec") or timeout_sec or 30))),
                }
            )

    def _exec_one(spec: dict[str, Any]) -> dict[str, Any]:
        rem = deadline - time.monotonic()
        if rem <= 1.0:
            return {
                "name": spec["name"],
                "command": spec["command"],
                "exit_code": 124,
                "duration_sec": 0.0,
                "raw": "[SKIPPED: shared MCP call budget exhausted]",
            }
        eff_timeout = min(float(spec["timeoutSec"]), rem)
        res = run_shell_command_safe(spec["command"], cwd=spec["cwd"], timeout_sec=eff_timeout)
        return {
            "name": spec["name"],
            "command": spec["command"],
            "exit_code": res["exit_code"],
            "duration_sec": res["duration_sec"],
            "raw": res["raw"],
        }

    with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as pool:
        outcomes = list(pool.map(_exec_one, specs))

    failing = [o for o in outcomes if o["exit_code"] != 0]
    passing = [o for o in outcomes if o["exit_code"] == 0]
    total_saved = 0

    # Allocate byte budget: in compact mode, PASS gets compact 1-line summary so FAIL keeps max root-cause context
    sections: list[str] = []
    if mode == "compact":
        pass_reserve = min(len(passing) * 260, int(cap_bytes * 0.35)) if failing else cap_bytes
        fail_pool = max(800, cap_bytes - pass_reserve - 40) if failing else 0
        fail_share = max(800, fail_pool // max(1, len(failing))) if failing else 0
        pass_share = max(140, pass_reserve // max(1, len(passing))) if passing else 0

        for o in outcomes:
            raw_txt = o["raw"]
            if o["exit_code"] == 0:
                one_line = next((ln.strip() for ln in reversed(raw_txt.splitlines()) if ln.strip()), "ok")
                if callable(redact_fn):
                    one_line = redact_fn(one_line)
                line_capped = truncate_utf8_safe(one_line, max_bytes=max(80, pass_share - 60), suffix="...")
                total_saved += max(0, len(raw_txt.encode("utf-8")) - len(line_capped.encode("utf-8")))
                sections.append(f"[PASS] {o['name']} ({o['duration_sec']}s): {line_capped}")
            else:
                trimmed, saved, _ = compress_semantic_cli(
                    raw_txt,
                    cmd=o["command"],
                    exit_code=o["exit_code"],
                    max_bytes=fail_share,
                    redact_fn=redact_fn,
                )
                if len(trimmed.encode("utf-8")) > fail_share:
                    trimmed, _ = truncate_head_tail_utf8(trimmed, max_bytes=fail_share)
                total_saved += saved
                sections.append(f"[FAIL (exit {o['exit_code']})] {o['name']} ({o['duration_sec']}s)\n{trimmed}")
    else:
        raw_blocks = []
        for o in outcomes:
            tag = "PASS" if o["exit_code"] == 0 else f"FAIL (exit {o['exit_code']})"
            body = redact_fn(o["raw"]) if callable(redact_fn) else o["raw"]
            raw_blocks.append((f"[{tag}] {o['name']} ({o['duration_sec']}s)", body))
        needs = [len((h + "\n" + b).encode("utf-8")) for h, b in raw_blocks]
        budgets = compute_water_fill_budgets(needs, max(400, cap_bytes - 4 * len(raw_blocks)), min_share=180)
        for (hdr, body), b in zip(raw_blocks, budgets):
            avail = max(100, b - len(hdr.encode("utf-8")) - 2)
            folded, was_trunc = truncate_head_tail_utf8(body, max_bytes=avail)
            if was_trunc:
                total_saved += max(0, len(body.encode("utf-8")) - len(folded.encode("utf-8")))
            sections.append(f"{hdr}\n{folded}")

    formatted = truncate_utf8_safe("\n\n".join(sections), max_bytes=cap_bytes)
    return {
        "formatted": formatted,
        "failing": len(failing),
        "total": len(outcomes),
        "saved_bytes": total_saved,
    }


# ------------------------------------------------------------------
# 6. Fast Circuit-Broken `SessionStart` Workspace Snapshot (<= 250ms)
# ------------------------------------------------------------------


def _is_home_or_system_root(p: Path) -> bool:
    try:
        res = p.resolve()
        home = Path.home().resolve()
        if res == home or res == res.parent:
            return True
        if sys.platform == "win32":
            sys_root = Path(os.environ.get("SystemRoot", r"C:\Windows")).resolve()
            if res == sys_root:
                return True
    except Exception:
        pass
    return False


def build_workspace_snapshot(
    workspace_dir: str | Path | None,
    timeout_ms: int = 250,
    max_bytes: int = 1200,
) -> dict[str, Any]:
    """Generate a compact <=1.2KB SessionStart snapshot (2-level tree, git summary, scripts, >24KB rule check)."""
    if not workspace_dir:
        return {"layout_str": "", "rule_warning": ""}
    root = Path(workspace_dir)
    if not root.exists() or not root.is_dir() or _is_home_or_system_root(root):
        return {"layout_str": "", "rule_warning": ""}

    deadline = time.monotonic() + max(0.05, timeout_ms / 1000.0)
    top_dirs: list[str] = []
    manifests: list[str] = []
    scripts_preview: list[str] = []
    key_manifests = {
        "package.json",
        "pyproject.toml",
        "Cargo.toml",
        "go.mod",
        "pubspec.yaml",
        "plugin.json",
        "README.md",
        "requirements.txt",
        "Makefile",
    }

    try:
        entries = sorted(root.iterdir(), key=lambda x: x.name.lower())
    except Exception:
        return {"layout_str": "", "rule_warning": ""}

    for entry in entries:
        if time.monotonic() > deadline:
            break
        if entry.name in DEFAULT_IGNORE_DIRS:
            continue
        if entry.is_dir() and len(top_dirs) < 10:
            sub_items: list[str] = []
            try:
                for sub in sorted(entry.iterdir(), key=lambda x: x.name.lower()):
                    if sub.name in DEFAULT_IGNORE_DIRS or sub.name.startswith("."):
                        continue
                    sub_items.append(sub.name + ("/" if sub.is_dir() else ""))
                    if len(sub_items) >= 4:
                        break
            except Exception:
                pass
            if sub_items:
                top_dirs.append(f"{entry.name}/({','.join(sub_items)})")
            else:
                top_dirs.append(entry.name + "/")
        elif entry.is_file() and entry.name in key_manifests:
            manifests.append(entry.name)
            if entry.name == "package.json":
                try:
                    pkg = json.loads(entry.read_text(encoding="utf-8", errors="ignore"))
                    sc = pkg.get("scripts")
                    if isinstance(sc, dict):
                        scripts_preview.extend(list(sc.keys())[:6])
                except Exception:
                    pass

    # Fast git branch check via .git/HEAD (0 subprocesses!)
    git_branch = ""
    git_entry = root / ".git"
    try:
        if git_entry.is_dir() and (git_entry / "HEAD").is_file():
            head_txt = (git_entry / "HEAD").read_text(encoding="utf-8", errors="ignore").strip()
            if head_txt.startswith("ref: refs/heads/"):
                git_branch = head_txt[len("ref: refs/heads/") :]
            elif head_txt:
                git_branch = head_txt[:8]
    except Exception:
        pass

    # Detect >24KB workspace rule files that Antigravity silently truncates
    oversized_rules: list[str] = []
    rule_candidates = [root / "AGENTS.md", root / "GEMINI.md", root / "CLAUDE.md"]
    for rdir in (".agent/rules", ".agents/rules", ".gemini/rules"):
        rp = root / rdir
        if rp.is_dir():
            try:
                rule_candidates.extend(sorted(rp.glob("*.md"))[:12])
            except Exception:
                pass
    for rf in rule_candidates:
        if time.monotonic() > deadline:
            break
        try:
            if rf.is_file():
                sz = rf.stat().st_size
                if sz > ANTIGRAVITY_RULE_FILE_MAX_BYTES:
                    rel = str(rf.relative_to(root)).replace("\\", "/")
                    oversized_rules.append(f"{rel} ({sz / 1024:.1f}KB > 24KB)")
        except Exception:
            pass

    parts: list[str] = []
    if git_branch:
        parts.append(f"git={git_branch}")
    if top_dirs:
        parts.append("dirs=" + ", ".join(top_dirs))
    if manifests:
        parts.append("manifests=" + ", ".join(manifests))
    if scripts_preview:
        parts.append("npm_scripts=" + ",".join(scripts_preview))

    layout_str = truncate_utf8_safe(" | ".join(parts), max_bytes=max_bytes, suffix="...")
    rule_warning = (
        f"[Rule-Limit Warning] Oversized rule file(s) may be silently truncated by Antigravity (>24KB): {', '.join(oversized_rules[:3])}."
        if oversized_rules
        else ""
    )
    return {"layout_str": layout_str, "rule_warning": rule_warning}

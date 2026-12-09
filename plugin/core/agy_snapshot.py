"""Fast (<50ms, <=1.5KB) SessionStart workspace snapshot & 24KB rule-cap detector.

Ported from INK-Q/agy-fast v0.3.5 (`src/utils/snapshot.ts`):
  - Bounded 2-level workspace directory tree with 250ms scan circuit breaker
  - Rich manifest, package manager, test runner & Env anchor detection
    (line-start anchored TOML headers for pyproject.toml `[tool.*]` & Cargo.toml `[workspace]`)
  - Nested workspace-scoped Git summary with `git status -uno` timeout fallback
  - `<1ms` pure-`stat` detection of oversized workspace rule files exceeding Antigravity's 24,000 B cap
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

from core.agy_compat import detect_non_workspace_cwd
from core.agy_utils import DEFAULT_IGNORE_DIRS, to_posix_path, truncate_utf8_notice, utf8_len, with_non_interactive_git_env

ANTIGRAVITY_RULE_MAX_BYTES = 24_000

_KEY_MANIFESTS = frozenset(
    {
        "package.json",
        "pyproject.toml",
        "Cargo.toml",
        "go.mod",
        "pubspec.yaml",
        "plugin.json",
        "README.md",
        "requirements.txt",
        "Makefile",
        "CMakeLists.txt",
        "pom.xml",
        "build.gradle",
        "build.gradle.kts",
        "project.godot",
    }
)


def detect_oversized_workspace_rule_files(
    workspace_dir: str | Path,
    limit_bytes: int = ANTIGRAVITY_RULE_MAX_BYTES,
) -> list[dict[str, Any]]:
    """<1ms pure-stat check warning only when a workspace rule file exceeds Antigravity's 24,000 B silent cap."""
    root = Path(workspace_dir)
    if not root.is_dir():
        return []
    oversized: list[dict[str, Any]] = []
    rule_dirs = (
        root / ".agents" / "rules",
        root / ".agent" / "rules",
        root / ".gemini" / "rules",
        root / "rules",
    )
    single_files = (root / "AGENTS.md", root / "GEMINI.md", root / "CLAUDE.md")
    seen: set[str] = set()

    def _check(fp: Path) -> None:
        try:
            key = str(fp.resolve())
            if key in seen or not fp.is_file():
                return
            seen.add(key)
            sz = fp.stat().st_size
            if sz > limit_bytes:
                rel = to_posix_path(fp.relative_to(root))
                oversized.append({"path": rel, "bytes": sz, "limit": limit_bytes})
        except OSError:
            pass

    for sf in single_files:
        _check(sf)
    for rd in rule_dirs:
        if not rd.is_dir():
            continue
        try:
            for ent in rd.iterdir():
                if ent.suffix.lower() == ".md":
                    _check(ent)
        except OSError:
            continue
    oversized.sort(key=lambda x: -x["bytes"])
    return oversized


def format_rule_limit_notice(oversized: list[dict[str, Any]]) -> str | None:
    if not oversized:
        return None
    items = ", ".join(f"{x['path']} ({x['bytes']:,}B > {x['limit']:,}B)" for x in oversized[:3])
    more = f" +{len(oversized) - 3} more" if len(oversized) > 3 else ""
    return f"[rule-cap warning] Oversized workspace rule file(s) may be silently truncated by Antigravity: {items}{more}."


def _detect_env_and_scripts(root: Path, root_files: set[str]) -> tuple[list[str], list[str]]:
    """Detect scripts, package managers, test runners & compact Env cues (line-anchored TOML)."""
    scripts: list[str] = []
    env_cues: list[str] = []

    if "package.json" in root_files:
        try:
            pkg = json.loads((root / "package.json").read_text(encoding="utf-8", errors="ignore"))
            if isinstance(pkg, dict):
                sc = pkg.get("scripts")
                if isinstance(sc, dict) and sc:
                    keys = [k for k in ("dev", "build", "test", "lint", "typecheck", "check") if k in sc]
                    if not keys:
                        keys = list(sc.keys())[:5]
                    scripts.append("npm:" + ",".join(keys[:6]))
                deps = {**(pkg.get("dependencies") or {}), **(pkg.get("devDependencies") or {})}
                if "pnpm-lock.yaml" in root_files:
                    env_cues.append("pnpm")
                elif "yarn.lock" in root_files:
                    env_cues.append("yarn")
                elif "bun.lock" in root_files or "bun.lockb" in root_files:
                    env_cues.append("bun")
                else:
                    env_cues.append("node")
                if "typescript" in deps or "tsconfig.json" in root_files:
                    env_cues.append("ts")
                for tr in ("vitest", "jest", "mocha", "playwright"):
                    if tr in deps:
                        env_cues.append(tr)
                        break
        except Exception:
            pass

    if "pyproject.toml" in root_files:
        try:
            toml_txt = (root / "pyproject.toml").read_text(encoding="utf-8", errors="ignore")[:8192]
            # Line-start anchored TOML table headers (agy-fast #179) — prevents false positives from `uvicorn`/`pytest-cov`
            if re.search(r"^[ \t]*\[tool\.uv(?:\.|\])", toml_txt, re.M) or "uv.lock" in root_files:
                env_cues.append("uv")
            elif re.search(r"^[ \t]*\[tool\.poetry(?:\.|\])", toml_txt, re.M) or "poetry.lock" in root_files:
                env_cues.append("poetry")
            else:
                env_cues.append("python")
            if re.search(r"^[ \t]*\[tool\.pytest(?:\.ini_options)?\]", toml_txt, re.M) or "pytest.ini" in root_files:
                scripts.append("python:pytest")
            if re.search(r"^[ \t]*\[tool\.ruff(?:\.|\])", toml_txt, re.M):
                env_cues.append("ruff")
            if re.search(r"^[ \t]*\[tool\.mypy(?:\.|\])", toml_txt, re.M):
                env_cues.append("mypy")
        except Exception:
            scripts.append("python:pytest")
    elif "pytest.ini" in root_files:
        scripts.append("python:pytest")
        env_cues.append("python")
    elif (root / "tests").is_dir():
        scripts.append("python:unittest")
        if "python" not in env_cues:
            env_cues.append("python")

    if "Cargo.toml" in root_files:
        scripts.append("cargo:check,test")
        try:
            ct = (root / "Cargo.toml").read_text(encoding="utf-8", errors="ignore")[:4096]
            if re.search(r"^[ \t]*\[workspace\]", ct, re.M):
                env_cues.append("rust-ws")
            else:
                env_cues.append("rust")
        except Exception:
            env_cues.append("rust")

    if "go.mod" in root_files:
        scripts.append("go:test")
        env_cues.append("go")
    if "pubspec.yaml" in root_files:
        env_cues.append("dart/flutter")
    if "project.godot" in root_files:
        env_cues.append("godot")

    if "Makefile" in root_files:
        try:
            mk = (root / "Makefile").read_text(encoding="utf-8", errors="ignore")[:4096]
            targets: list[str] = []
            for ln in mk.splitlines():
                if ":" in ln and not ln.startswith(("\t", " ", "#", ".")):
                    t = ln.split(":", 1)[0].strip()
                    if t and t.replace("-", "").replace("_", "").isalnum() and t not in targets:
                        targets.append(t)
                        if len(targets) >= 5:
                            break
            if targets:
                scripts.append("make:" + ",".join(targets))
        except Exception:
            pass

    # Deduplicate env cues preserving order
    uniq_env: list[str] = []
    for c in env_cues:
        if c not in uniq_env:
            uniq_env.append(c)
    return scripts, uniq_env


def _get_git_summary(root: Path, git_timeout_s: float = 0.55) -> str:
    """Nested-workspace-safe git summary with `git status -uno` timeout fallback."""
    # Find enclosing .git up to 6 parents
    has_git = False
    cur = root
    for _ in range(7):
        if (cur / ".git").exists():
            has_git = True
            break
        if cur.parent == cur:
            break
        cur = cur.parent
    if not has_git:
        return ""

    git_exe = shutil.which("git")
    if not git_exe:
        return ""
    cflags = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
    git_env = with_non_interactive_git_env()

    def _run_git(args: list[str], timeout_s: float) -> tuple[int | None, str]:
        try:
            p = subprocess.run(
                [git_exe, "--no-optional-locks", "-c", "core.hooksPath=_disabled_", "-c", "core.fsmonitor=false", *args],
                cwd=str(root),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout_s,
                check=False,
                env=git_env,
                creationflags=cflags,
            )
            return p.returncode, p.stdout or ""
        except subprocess.TimeoutExpired:
            return None, ""
        except Exception:
            return -1, ""

    rc, out = _run_git(["status", "--porcelain=v1", "-b", "--", "."], git_timeout_s)
    if rc is None:
        # Timeout fallback: skip untracked files (`-uno`)
        rc, out = _run_git(["status", "--porcelain=v1", "-b", "-uno", "--", "."], git_timeout_s)
    branch = ""
    dirty_cnt = 0
    if rc == 0 and out:
        lines = out.splitlines()
        if lines and lines[0].startswith("## "):
            hdr = lines[0][3:].strip()
            branch = hdr.split("...", 1)[0].strip()
            if "No commits yet on " in branch:
                branch = branch.replace("No commits yet on ", "") + "(unborn)"
        dirty_cnt = sum(1 for ln in lines[1:] if ln.strip())
    else:
        rc_b, out_b = _run_git(["rev-parse", "--abbrev-ref", "HEAD"], 0.35)
        if rc_b == 0:
            branch = out_b.strip()

    if not branch:
        return ""
    rc_l, out_l = _run_git(["log", "-n", "3", "--pretty=format:%h %s"], 0.35)
    commits = [ln.strip()[:56] for ln in out_l.splitlines() if ln.strip()][:3] if rc_l == 0 else []

    s = f"git={branch}"
    if dirty_cnt:
        s += f"({dirty_cnt} dirty)"
    if commits:
        s += " [" + "; ".join(commits) + "]"
    return s


def build_workspace_snapshot(
    workspace_dir: str | Path,
    *,
    max_bytes: int = 1400,
    scan_timeout_s: float = 0.25,
    git_timeout_s: float = 0.55,
) -> str:
    """Build compact (<=1.5KB, <50ms) workspace snapshot: tree, manifests, scripts, Env, git."""
    root = Path(workspace_dir)
    if not root.exists() or not root.is_dir():
        return ""
    if detect_non_workspace_cwd(root) is not None:
        return ""

    deadline = time.monotonic() + max(0.05, scan_timeout_s)
    tree_entries: list[str] = []
    manifests: list[str] = []
    root_files: set[str] = set()
    skip_dirs = DEFAULT_IGNORE_DIRS | {".git", ".gemini"}

    try:
        top_entries = sorted(os.scandir(root), key=lambda e: e.name.lower())
    except OSError:
        return ""

    for ent in top_entries:
        if time.monotonic() > deadline:
            break
        name = ent.name
        if name in skip_dirs or name.startswith(".gemini"):
            continue
        try:
            if ent.is_dir(follow_symlinks=False):
                if len(tree_entries) < 10 and not name.startswith("."):
                    sub_dirs: list[str] = []
                    try:
                        for sub in sorted(os.scandir(ent.path), key=lambda e: e.name.lower()):
                            if time.monotonic() > deadline:
                                break
                            if sub.name in skip_dirs or sub.name.startswith("."):
                                continue
                            if sub.is_dir(follow_symlinks=False):
                                sub_dirs.append(sub.name)
                                if len(sub_dirs) >= 5:
                                    break
                    except OSError:
                        pass
                    tree_entries.append(f"{name}/({','.join(sub_dirs)})" if sub_dirs else f"{name}/")
            elif ent.is_file(follow_symlinks=False):
                root_files.add(name)
                if name in _KEY_MANIFESTS:
                    manifests.append(name)
        except OSError:
            continue

    parts: list[str] = []
    if tree_entries:
        parts.append("tree=" + ", ".join(tree_entries))
    if manifests:
        parts.append("manifests=" + ", ".join(manifests))
    scripts, env_cues = _detect_env_and_scripts(root, root_files)
    if scripts:
        parts.append("scripts=" + "; ".join(scripts))
    if env_cues:
        parts.append("Env=" + ",".join(env_cues[:8]))
    git_s = _get_git_summary(root, git_timeout_s=git_timeout_s)
    if git_s:
        parts.append(git_s)

    joined = " | ".join(parts)
    if utf8_len(joined) > max_bytes:
        joined = truncate_utf8_notice(joined, max_bytes, suffix="...")
    return joined

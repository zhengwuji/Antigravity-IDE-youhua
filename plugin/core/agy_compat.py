"""Host compatibility, smart CWD inference, schema minimization, and config persistence.

Ported from INK-Q/agy-fast v0.3.5 (`mcp-cwd.ts`, `host-compat.ts`, `session-workspace.ts`, `mcp-server-core.ts`).
Zero external dependencies (Python 3.12 stdlib only).
"""

from __future__ import annotations

import json
import os
import re
import sys
from pathlib import Path
from typing import Any

from core.agy_utils import (
    DEFAULT_INLINE_MAX_BYTES,
    MCP_CALL_BUDGET_SEC,
    resolve_cache_dir,
    split_symbol_shorthand_spec,
)

ALL_FAST_TOOLS = (
    "batch_search",
    "apply_edits",
    "read_slices",
    "quick_outline",
    "run_checks",
)

PROFILE_FAST_TOOLS: dict[str, tuple[str, ...]] = {
    "full": ALL_FAST_TOOLS,
    "readonly": ("batch_search", "quick_outline", "read_slices"),
    "minimal": ("batch_search", "quick_outline", "run_checks"),
}

MINIMAL_SCHEMA_STRIPPED_KEYWORDS = frozenset(
    {
        "minimum",
        "maximum",
        "exclusiveMinimum",
        "exclusiveMaximum",
        "minItems",
        "maxItems",
        "minLength",
        "maxLength",
        "pattern",
        "multipleOf",
    }
)

PROJECT_ROOT_MANIFESTS = (
    "package.json",
    "pyproject.toml",
    "Cargo.toml",
    "go.mod",
    "pom.xml",
    "build.gradle",
    "build.gradle.kts",
    "composer.json",
    "Gemfile",
    "Package.swift",
    "CMakeLists.txt",
    "Makefile",
    ".hg",
    ".svn",
)


# ---------------------------------------------------------------------------
# Schema minimization & tool filtering
# ---------------------------------------------------------------------------

def parse_schema_compat_mode(raw: Any) -> str | None:
    if not isinstance(raw, str):
        return None
    v = raw.strip().lower()
    return v if v in ("standard", "minimal") else None


def parse_search_engine_mode(raw: Any) -> str:
    if not isinstance(raw, str):
        return "auto"
    v = raw.strip().lower()
    if v in ("rg", "ripgrep"):
        return "rg"
    if v in ("python", "node", "fallback"):
        return "python"
    return "auto"


def parse_tool_filter(raw: str, valid_names: set[str] | tuple[str, ...], source_label: str = "--tools") -> set[str]:
    valid_set = set(valid_names)
    parts = [p.strip() for p in raw.split(",")]
    if not parts or any(not p for p in parts):
        raise ValueError(
            f"Invalid {source_label} value {raw!r}. Expected comma-separated tool names from: {', '.join(sorted(valid_set))}."
        )
    invalid = [p for p in parts if p not in valid_set]
    if invalid:
        raise ValueError(
            f"Unknown tool(s) in {source_label}: {', '.join(invalid)}. Valid tools: {', '.join(sorted(valid_set))}."
        )
    return set(parts)


def sanitize_schema_to_minimal_subset(node: dict[str, Any]) -> dict[str, Any]:
    """Recursively strip JSON Schema range/length constraint keywords while preserving property names like 'pattern'."""
    out: dict[str, Any] = {}
    for key, value in node.items():
        if key in MINIMAL_SCHEMA_STRIPPED_KEYWORDS:
            continue
        if key == "properties" and isinstance(value, dict):
            out["properties"] = {
                prop_name: sanitize_schema_to_minimal_subset(prop_schema)
                if isinstance(prop_schema, dict)
                else prop_schema
                for prop_name, prop_schema in value.items()
            }
        elif key == "items" and isinstance(value, dict):
            out["items"] = sanitize_schema_to_minimal_subset(value)
        elif isinstance(value, list):
            out[key] = [
                sanitize_schema_to_minimal_subset(item) if isinstance(item, dict) else item
                for item in value
            ]
        elif isinstance(value, dict):
            out[key] = sanitize_schema_to_minimal_subset(value)
        else:
            out[key] = value
    return out


# ---------------------------------------------------------------------------
# Persistent config.json (spill, profile, editsFormat, searchEngine)
# ---------------------------------------------------------------------------

def get_config_path(env: dict[str, str] | None = None) -> Path:
    return resolve_cache_dir(env) / "config.json"


def read_agy_config(env: dict[str, str] | None = None) -> dict[str, Any]:
    cfg_path = get_config_path(env)
    if not cfg_path.is_file() or cfg_path.is_symlink():
        return {}
    try:
        data = json.loads(cfg_path.read_text(encoding="utf-8-sig"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def write_agy_config(updates: dict[str, Any], env: dict[str, str] | None = None) -> dict[str, Any]:
    cfg_path = get_config_path(env)
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    current = read_agy_config(env)
    for k, v in updates.items():
        if v is None:
            current.pop(k, None)
        else:
            current[k] = v
    tmp = cfg_path.with_suffix(".tmp")
    tmp.write_text(json.dumps(current, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    os.replace(str(tmp), str(cfg_path))
    return current


def reset_agy_config(env: dict[str, str] | None = None) -> None:
    cfg_path = get_config_path(env)
    if cfg_path.exists():
        try:
            cfg_path.unlink()
        except OSError:
            pass


# ---------------------------------------------------------------------------
# Host identity & compatibility matrix (host-compat.ts parity)
# ---------------------------------------------------------------------------

_SEMVER_RE = re.compile(r"(?:^|[^0-9.])v?(\d+)\.(\d+)\.(\d+)(?:\.\d+)?(?:-([0-9A-Za-z.-]+))?(?:$|[^0-9.])")
_THIRD_PARTY_CLIENT_RE = re.compile(
    r"^(?:claude(?:[-_\s]|$)|cursor(?:[-_\s]|$)|windsurf(?:[-_\s]|$)|vscode(?:[-_\s]|$)|"
    r"visual[\s_-]+studio[\s_-]+code|codex(?:[-_\s]|$)|zed(?:[-_\s]|$)|cline(?:[-_\s]|$)|"
    r"roo[-_\s]?code|continue(?:[-_\s]|$)|opencode(?:[-_\s]|$)|aider(?:[-_\s]|$)|"
    r"goose(?:[-_\s]|$)|jetbrains(?:[-_\s]|$)|neovim(?:[-_\s]|$)|nvim(?:[-_\s]|$)|"
    r"emacs(?:[-_\s]|$)|mcp[-_\s]?inspector(?:[-_\s]|$))",
    re.I,
)


def parse_host_semver(raw: str) -> tuple[int, int, int] | None:
    m = _SEMVER_RE.search(raw.strip())
    if not m:
        return None
    return int(m.group(1)), int(m.group(2)), int(m.group(3))


def compare_host_semver(a: str, b: str) -> int:
    pa = parse_host_semver(a)
    pb = parse_host_semver(b)
    if pa is None or pb is None:
        return -1 if a < b else (1 if a > b else 0)
    return -1 if pa < pb else (1 if pa > pb else 0)


def parse_edits_format_mode(raw: Any) -> str | None:
    if not isinstance(raw, str):
        return None
    v = raw.strip().lower()
    return v if v in ("auto", "array", "string") else None


def _parse_surface_from_path(raw_path: Any, allow_trailing: bool = False) -> str | None:
    if not isinstance(raw_path, str) or not raw_path.strip():
        return None
    segs = [s.lower() for s in raw_path.strip().replace("\\", "/").split("/") if s]
    for i in range(len(segs) - 1):
        if segs[i] != ".gemini":
            continue
        nxt = segs[i + 1]
        if nxt == "antigravity-cli":
            return "cli"
        if nxt == "antigravity-ide":
            return "ide"
        if nxt == "antigravity":
            return "desktop"
    if allow_trailing and segs:
        tail = segs[-1]
        if tail == "antigravity-cli":
            return "cli"
        if tail == "antigravity-ide":
            return "ide"
        if tail == "antigravity":
            return "desktop"
    return None


def _parse_surface_from_client_name(raw_name: Any) -> str | None:
    if not isinstance(raw_name, str):
        return None
    s = raw_name.strip().lower()
    if not s or s.startswith(("agy-fast", "billion-context")):
        return None
    if re.match(r"^(?:google[-_\s]?)?antigravity[-_\s]?cli$|^agy(?:[-_\s]?cli)?$", s):
        return "cli"
    if re.match(r"^(?:google[-_\s]?)?antigravity[-_\s]?ide$", s):
        return "ide"
    if re.match(r"^(?:google[-_\s]?)?antigravity(?:[-_\s]?(?:2\.0|app|desktop|hub))?$|^hub$", s):
        return "desktop"
    return None


def detect_host_identity(
    *,
    client_info: dict[str, Any] | None = None,
    transcript_path: str | None = None,
    artifact_dir: str | None = None,
    model_name: str | None = None,
    env: dict[str, str] | None = None,
) -> dict[str, Any]:
    e = env if env is not None else dict(os.environ)
    raw_name = (client_info or {}).get("name")
    raw_ver = (client_info or {}).get("version")

    override = (e.get("AGY_FAST_HOST") or "").strip().lower()
    if override:
        m = re.match(r"^(cli|desktop|app|antigravity|ide|unknown)(?:[@\-/\s](.+))?$", override)
        if m:
            surf = "desktop" if m.group(1) in ("app", "antigravity") else m.group(1)
            ver_t = parse_host_semver(m.group(2)) if m.group(2) else None
            return {
                "surface": surf,
                "version": f"{ver_t[0]}.{ver_t[1]}.{ver_t[2]}" if ver_t else None,
                "source": "override",
                "model_name": model_name,
            }

    if isinstance(raw_name, str) and _THIRD_PARTY_CLIENT_RE.match(raw_name.strip()):
        return {"surface": "unknown", "version": None, "source": "mcp:client-info", "raw_client_name": raw_name.strip()}

    c_surf = _parse_surface_from_client_name(raw_name)
    c_ver = parse_host_semver(str(raw_ver)) if c_surf and isinstance(raw_ver, str) else None
    h_surf = _parse_surface_from_path(transcript_path) or _parse_surface_from_path(artifact_dir)
    ls_raw = (e.get("ANTIGRAVITY_LS_VERSION") or "").strip()
    ls_ver = parse_host_semver(ls_raw) if ls_raw else None
    ls_surf = None
    if re.match(r"^(?:antigravity[-_\s]?)?cli(?:[-_/@\s]|$)", ls_raw, re.I):
        ls_surf = "cli"
    elif re.match(r"^(?:antigravity[-_\s]?)?ide(?:[-_/@\s]|$)", ls_raw, re.I):
        ls_surf = "ide"
    elif re.match(r"^(?:antigravity[-_\s]?)?(?:desktop|app)?(?:[-_/@\s]|$)", ls_raw, re.I) and "antigravity" in ls_raw.lower():
        ls_surf = "desktop"
    ad_surf = _parse_surface_from_path(e.get("ANTIGRAVITY_APP_DATA_DIR"), allow_trailing=True)

    surface, source = "unknown", "unknown"
    if c_surf:
        surface, source = c_surf, "mcp:client-info"
    elif h_surf:
        surface, source = h_surf, "hook:path"
    elif ls_surf:
        surface, source = ls_surf, "env:ls-version"
    elif ad_surf:
        surface, source = ad_surf, "env:app-data-dir"

    version: str | None = None
    if c_surf == surface and c_ver:
        version = f"{c_ver[0]}.{c_ver[1]}.{c_ver[2]}"
    elif surface != "unknown" and ls_ver and (ls_surf is None or ls_surf == surface):
        version = f"{ls_ver[0]}.{ls_ver[1]}.{ls_ver[2]}"

    return {
        "surface": surface,
        "version": version,
        "source": source,
        "raw_client_name": raw_name,
        "model_name": model_name,
    }


def resolve_host_compat(
    *,
    client_info: dict[str, Any] | None = None,
    transcript_path: str | None = None,
    artifact_dir: str | None = None,
    model_name: str | None = None,
    env: dict[str, str] | None = None,
    config_edits_format: str | None = None,
) -> dict[str, Any]:
    e = env if env is not None else dict(os.environ)
    identity = detect_host_identity(
        client_info=client_info,
        transcript_path=transcript_path,
        artifact_dir=artifact_dir,
        model_name=model_name,
        env=e,
    )
    rule_edits: str | None = None
    matched: list[str] = []
    if identity["surface"] == "cli" and identity["version"]:
        if (
            compare_host_semver(identity["version"], "1.5.0") >= 0
            and compare_host_semver(identity["version"], "1.5.8") < 0
        ):
            rule_edits = "string"
            matched.append("agy-cli-1.5-call-mcp-tool-empty-edits")

    env_mode = parse_edits_format_mode(e.get("AGY_FAST_EDITS_FORMAT"))
    cfg_mode = parse_edits_format_mode(config_edits_format or read_agy_config(e).get("editsFormat"))

    edits_format = "array"
    edits_source = "token-saving-default"
    if env_mode in ("array", "string"):
        edits_format, edits_source = env_mode, "env-override"
    elif env_mode != "auto" and cfg_mode in ("array", "string"):
        edits_format, edits_source = cfg_mode, "config-override"
    elif rule_edits:
        edits_format, edits_source = rule_edits, "compat-rule"

    return {
        "identity": identity,
        "edits_format": edits_format,
        "edits_format_source": edits_source,
        "call_budget_sec": MCP_CALL_BUDGET_SEC,
        "inline_max_bytes": DEFAULT_INLINE_MAX_BYTES,
        "matched_rule_ids": matched,
    }


def format_session_start_compat_notice(compat: dict[str, Any]) -> str | None:
    if compat.get("edits_format") != "string":
        return None
    ident = compat["identity"]
    lbl = f"{ident['surface']}@{ident['version']}" if ident.get("version") else ident["surface"]
    return f"[agy-fast compat] host={lbl} | apply_edits.edits (lazy call_mcp_tool mode): pass as JSON array string (not native array) to avoid call_mcp_tool [] drops."


# ---------------------------------------------------------------------------
# Smart CWD safety & all-absolute inference (mcp-cwd.ts + session-workspace.ts)
# ---------------------------------------------------------------------------

def is_explicit_absolute_or_home_path(raw: Any, platform: str = sys.platform) -> bool:
    if not isinstance(raw, str):
        return False
    trimmed = raw.strip()
    if not trimmed:
        return False
    if trimmed == "~" or trimmed.startswith(("~/", "~\\")):
        return True
    if platform == "win32":
        return bool(re.match(r"^[A-Za-z]:[\\/]|^\\\\[^\\/]+\\[^\\/]+", trimmed))
    return trimmed.startswith("/")


def _same_dir(a: Path, b: Path) -> bool:
    sa, sb = str(a.resolve()), str(b.resolve())
    if sys.platform in ("win32", "darwin"):
        return sa.lower() == sb.lower()
    return sa == sb


def _within_or_same(target: Path, container: Path) -> bool:
    try:
        target.resolve().relative_to(container.resolve())
        return True
    except ValueError:
        return False


def detect_plugin_install_dir(
    current_cwd: str | Path,
    plugin_root: str | Path,
    env: dict[str, str] | None = None,
) -> str | None:
    cur = Path(current_cwd).resolve()
    candidates = [Path(plugin_root).resolve()]
    e = env if env is not None else dict(os.environ)
    for k in ("PLUGIN_ROOT", "AGY_PLUGIN_ROOT"):
        v = (e.get(k) or "").strip()
        if v:
            candidates.append(Path(v).resolve())
    for cand in candidates:
        if _within_or_same(cur, cand):
            return str(cand)
    return None


def detect_non_workspace_cwd(
    current_cwd: str | Path,
    env: dict[str, str] | None = None,
) -> dict[str, str] | None:
    cur = Path(current_cwd).resolve()
    if cur.parent == cur:
        return {"dir": str(cur), "place": "the filesystem root"}
    e = env if env is not None else dict(os.environ)
    homes: list[Path] = []
    for k in ("USERPROFILE", "HOME"):
        v = (e.get(k) or "").strip()
        if v and is_explicit_absolute_or_home_path(v):
            homes.append(Path(v).resolve())
    if not homes:
        try:
            homes.append(Path.home().resolve())
        except Exception:
            pass
    for home in homes:
        if home.parent == home:
            continue
        if _same_dir(cur, home):
            return {"dir": str(cur), "place": "the home directory"}
        if _within_or_same(home, cur):
            return {"dir": str(cur), "place": "an ancestor of the home directory"}
    return None


def _nearest_existing_dir(target: Path) -> Path | None:
    cur = target.resolve()
    for _ in range(64):
        try:
            if cur.is_dir():
                return cur
        except OSError:
            pass
        if cur.parent == cur:
            return None
        cur = cur.parent
    return None


def _infer_project_root(target: Path, env: dict[str, str] | None = None) -> Path | None:
    start = _nearest_existing_dir(target)
    if not start or detect_non_workspace_cwd(start, env) is not None:
        return None
    cur = start
    nearest_manifest: Path | None = None
    for _ in range(32):
        if detect_non_workspace_cwd(cur, env) is not None:
            break
        try:
            if (cur / ".git").exists():
                return cur
            if nearest_manifest is None:
                for mf in PROJECT_ROOT_MANIFESTS:
                    if (cur / mf).exists():
                        nearest_manifest = cur
                        break
        except OSError:
            pass
        if cur.parent == cur:
            break
        cur = cur.parent
    return nearest_manifest or start


def _extract_line_range_path(spec: Any) -> str | None:
    if not isinstance(spec, str):
        return None
    t = spec.strip()
    idx = t.rfind(":")
    if idx <= 0:
        return None
    suffix = t[idx + 1 :]
    if not re.match(r"^\d+(?:-\d+)?(?:\s*,\s*\d+(?:-\d+)?)*$", suffix):
        return None
    pref = t[:idx].strip()
    return pref or None


def _parse_list_or_json(raw: Any, allow_bare: bool = False) -> list[Any] | None:
    if isinstance(raw, list):
        return raw
    if isinstance(raw, str):
        t = raw.strip()
        if not t:
            return None
        if t.startswith("["):
            try:
                p = json.loads(t)
                return p if isinstance(p, list) else None
            except Exception:
                return None
        if allow_bare:
            return [t]
    return None


def infer_cwd_from_all_absolute_tool_args(
    tool_name: str,
    args: dict[str, Any],
    env: dict[str, str] | None = None,
) -> str | None:
    """Infer safe workspace cwd ONLY when every target path is explicit absolute/`~`."""
    abs_targets: list[Path] = []
    related_targets: list[Path] = []

    def _push(bucket: list[Path], raw: Any) -> bool:
        if not is_explicit_absolute_or_home_path(raw):
            return False
        bucket.append(Path(os.path.expanduser(str(raw).strip())).resolve())
        return True

    if tool_name == "quick_outline":
        raw_p = args.get("paths") if "paths" in args else (args.get("outlines") if "outlines" in args else args.get("files"))
        lst = _parse_list_or_json(raw_p, allow_bare=True)
        if not lst:
            return None
        for item in lst:
            if not _push(abs_targets, item):
                return None
    elif tool_name == "read_slices":
        if args.get("repo_map"):
            return None
        outlines = _parse_list_or_json(args.get("outlines"), True) if args.get("outlines") is not None else []
        slices = _parse_list_or_json(args.get("slices"), False) if args.get("slices") is not None else []
        lrs = _parse_list_or_json(args.get("lineRanges"), True) if args.get("lineRanges") is not None else []
        syms = _parse_list_or_json(args.get("symbols"), True) if args.get("symbols") is not None else []
        if outlines is None or slices is None or lrs is None or syms is None:
            return None
        if not (outlines or slices or lrs or syms):
            return None
        for p in outlines:
            if not _push(abs_targets, p):
                return None
        for s in slices:
            if isinstance(s, str):
                sp = _extract_line_range_path(s)
                if not sp or not _push(abs_targets, sp):
                    return None
            elif isinstance(s, dict):
                if not _push(abs_targets, s.get("path")):
                    return None
            else:
                return None
        for lr in lrs:
            sp = _extract_line_range_path(lr)
            if not sp or not _push(abs_targets, sp):
                return None
        for sym in syms:
            if isinstance(sym, str):
                sp_pair = split_symbol_shorthand_spec(sym)
                if not sp_pair or not _push(abs_targets, sp_pair[0]):
                    return None
            elif isinstance(sym, dict):
                if not _push(abs_targets, sym.get("path")):
                    return None
            else:
                return None
    elif tool_name == "apply_edits":
        if args.get("verify"):
            return None
        edits = _parse_list_or_json(args.get("edits"), False)
        if not edits:
            return None
        for item in edits:
            if not isinstance(item, dict) or not _push(abs_targets, item.get("path")):
                return None
    elif tool_name == "batch_search":
        queries = _parse_list_or_json(args.get("queries"), False)
        if not queries:
            return None
        for q in queries:
            if not isinstance(q, dict):
                return None
            qp = q.get("path")
            if isinstance(qp, str) and qp.strip():
                if not _push(abs_targets, qp):
                    return None
            elif str(q.get("type") or "").lower() == "related":
                if not _push(related_targets, q.get("pattern")):
                    return None
            else:
                return None
    elif tool_name == "run_checks":
        cmds = _parse_list_or_json(args.get("commands"), False)
        if not cmds:
            return None
        for c in cmds:
            if not isinstance(c, dict) or not _push(abs_targets, c.get("cwd")):
                return None
    else:
        return None

    if related_targets:
        inferred_root: Path | None = None
        for t in related_targets:
            r = _infer_project_root(t, env)
            if r is None:
                return None
            if inferred_root is None:
                inferred_root = r
        return str(inferred_root) if inferred_root else None

    if not abs_targets:
        return None

    if tool_name == "apply_edits":
        dirs: list[Path] = []
        for t in abs_targets:
            d = _nearest_existing_dir(t)
            if not d or detect_non_workspace_cwd(d, env) is not None:
                return None
            dirs.append(d)
        try:
            common = Path(os.path.commonpath([str(d) for d in dirs]))
            if detect_non_workspace_cwd(common, env) is None:
                return str(common)
        except ValueError:
            return None
        return None

    for t in abs_targets:
        d = _nearest_existing_dir(t)
        if d and detect_non_workspace_cwd(d, env) is None:
            return str(d)
    return None


def resolve_session_workspace_dir(
    payload: dict[str, Any],
    plugin_dir: Path,
    env: dict[str, str] | None = None,
) -> Path | None:
    """Prefer validated workspacePaths/workspaceRoots when host cwd points inside plugin dir."""
    raw_lists: list[Any] = [
        payload.get("workspacePaths"),
        payload.get("workspace_paths"),
        payload.get("workspaceRoots"),
        payload.get("workspace_roots"),
    ]
    candidates: list[str] = []
    for lst in raw_lists:
        if isinstance(lst, list):
            for x in lst:
                if isinstance(x, str) and x.strip():
                    candidates.append(x.strip())
    cwd_val = payload.get("cwd")
    if isinstance(cwd_val, str) and cwd_val.strip():
        candidates.append(cwd_val.strip())

    for cand in candidates:
        p = Path(cand)
        if not p.exists() or not p.is_dir():
            continue
        if detect_plugin_install_dir(p, plugin_dir, env):
            continue
        if detect_non_workspace_cwd(p, env):
            continue
        return p.resolve()
    return None

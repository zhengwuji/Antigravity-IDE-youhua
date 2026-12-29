"""Install or uninstall the billion-context plugin into Antigravity's global plugins directory.

Security & Atomicity guarantees (schema v2 SHA-256 manifest):
  1. Full read-only preflight before any write: ANY unverified/conflicting file aborts the
     entire install (zero writes, non-zero exit code, full conflict listing). No partial/mixed upgrades.
  2. Byte-identical content does NOT prove ownership: pre-existing files not recorded with a
     matching SHA-256 hash in the active manifest (or an explicit trusted --baseline-manifest)
     are treated as unmanaged conflicts and never adopted or deleted.
  3. Safe migration paths for legacy manifest-less installs:
       - `--baseline-manifest PATH`: verify every existing managed file against a trusted baseline
         SHA-256 manifest before upgrading (unknown non-colliding files remain untouched).
       - `--stage-dir PATH`: install cleanly into a fresh directory while leaving the old one intact.
  4. Write-failure rollback: if any copy/unlink/manifest write fails after preflight, all changes
     performed in that install transaction are rolled back in reverse order.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
from pathlib import Path
from typing import Any, Callable

SOURCE_DIR = Path(__file__).resolve().parent / "plugin"
TARGET_DIR = Path.home() / ".gemini" / "config" / "plugins" / "billion-context"

IGNORE_NAMES = {"__pycache__", ".pytest_cache", "data"}
CANDIDATE_CLIENT_DIRS = ("antigravity", "antigravity-ide", "antigravity-cli")
MANIFEST_NAME = ".billion-context-manifest.json"
MANIFEST_SCHEMA = 2


def _should_ignore(rel_parts: tuple[str, ...]) -> bool:
    return any(part in IGNORE_NAMES or part.endswith(".pyc") for part in rel_parts)


def _is_preserved_local_rule(rel_parts: tuple[str, ...]) -> bool:
    return len(rel_parts) == 2 and rel_parts[0] == "rules" and rel_parts[1].lower().endswith(".local.md")


def _detect_client_dirs() -> list[Path]:
    gemini_dir = Path.home() / ".gemini"
    found: list[Path] = []
    for name in CANDIDATE_CLIENT_DIRS:
        p = gemini_dir / name
        if p.exists():
            found.append(p)
    return found


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _safe_rel_path(rel_str: str) -> Path | None:
    """Validate a manifest relative path so it can never escape the plugin root."""
    if not rel_str or "\x00" in rel_str:
        return None
    norm = rel_str.replace("\\", "/")
    if norm.startswith("/") or (len(norm) >= 2 and norm[1] == ":"):
        return None
    p = Path(norm)
    if p.is_absolute() or any(part in ("", ".", "..") for part in p.parts):
        return None
    return p


def _parse_manifest_file(mpath: Path) -> tuple[str, dict[Path, str | None]]:
    """Parse a manifest JSON file returning `(status, {rel_path: sha256_or_None})`."""
    if not mpath.exists():
        return "missing", {}
    if not mpath.is_file():
        return "corrupt", {}
    try:
        raw = json.loads(mpath.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return "corrupt", {}
    if not isinstance(raw, dict):
        return "corrupt", {}
    files = raw.get("files")
    out: dict[Path, str | None] = {}
    if isinstance(files, dict):
        for k, v in files.items():
            if not isinstance(k, str):
                return "corrupt", {}
            rp = _safe_rel_path(k)
            if rp is None or _should_ignore(rp.parts) or _is_preserved_local_rule(rp.parts):
                continue
            sha: str | None = None
            if isinstance(v, dict) and isinstance(v.get("sha256"), str) and len(v["sha256"]) == 64:
                sha = v["sha256"].lower()
            elif isinstance(v, str) and len(v) == 64:
                sha = v.lower()
            out[rp] = sha
        return "valid", out
    if isinstance(files, list):
        for item in files:
            if not isinstance(item, str):
                return "corrupt", {}
            rp = _safe_rel_path(item)
            if rp is not None and not _should_ignore(rp.parts) and not _is_preserved_local_rule(rp.parts):
                out[rp] = None
        return "valid", out
    return "corrupt", {}


def _load_manifest_state(dst_root: Path) -> tuple[str, dict[Path, str | None]]:
    return _parse_manifest_file(dst_root / MANIFEST_NAME)


def _read_source_version() -> str:
    pj = SOURCE_DIR / "plugin.json"
    try:
        raw = json.loads(pj.read_text(encoding="utf-8"))
        return str(raw.get("version") or "").strip()
    except (OSError, json.JSONDecodeError):
        return ""


def _write_manifest(dst_root: Path, managed_hashes: dict[Path, str | None]) -> None:
    mpath = dst_root / MANIFEST_NAME
    payload: dict[str, Any] = {
        "schema": MANIFEST_SCHEMA,
        "name": "billion-context",
        "version": _read_source_version(),
        "release_epoch": 1,
        "files": {
            p.as_posix(): ({"sha256": h} if h else {"sha256": None})
            for p, h in sorted(managed_hashes.items(), key=lambda kv: kv[0].as_posix())
        },
    }
    tmp = dst_root / f".{MANIFEST_NAME}.tmp"
    tmp.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    tmp.replace(mpath)


def _prune_empty_parents(path: Path, stop_root: Path) -> None:
    cur = path.parent
    root_resolved = stop_root.resolve()
    while cur != stop_root:
        try:
            cur_resolved = cur.resolve()
            if cur_resolved == root_resolved or root_resolved not in cur_resolved.parents:
                break
            if cur.exists() and cur.is_dir() and not any(cur.iterdir()):
                cur.rmdir()
                cur = cur.parent
            else:
                break
        except OSError:
            break


def _collect_source_files(root: Path | None = None) -> list[tuple[Path, Path]]:
    base = root if root is not None else SOURCE_DIR
    out: list[tuple[Path, Path]] = []
    for src in base.rglob("*"):
        if not src.is_file():
            continue
        rel = src.relative_to(base)
        if _should_ignore(rel.parts) or rel.as_posix() == MANIFEST_NAME:
            continue
        out.append((src, rel))
    return out


def export_baseline_manifest(directory: Path, out_path: Path, *, version: str = "") -> dict[str, object]:
    """Generate a schema v2 SHA-256 baseline manifest from a trusted clean release directory."""
    src_root = Path(directory)
    if not src_root.is_dir():
        raise FileNotFoundError(f"Baseline directory not found: {src_root}")
    ver = version
    if not ver and (src_root / "plugin.json").is_file():
        try:
            ver = str(json.loads((src_root / "plugin.json").read_text(encoding="utf-8")).get("version") or "")
        except (OSError, json.JSONDecodeError):
            ver = ""
    entries: dict[str, dict[str, str]] = {}
    for fp, rel in sorted(_collect_source_files(src_root), key=lambda x: x[1].as_posix()):
        entries[rel.as_posix()] = {"sha256": _sha256_file(fp)}
    payload = {
        "schema": MANIFEST_SCHEMA,
        "name": "billion-context",
        "version": ver,
        "files": entries,
    }
    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return {"ok": True, "path": str(out_path), "files_count": len(entries), "version": ver}


def install(
    target_dir: Path | None = None,
    *,
    dry_run: bool = False,
    baseline_manifest: Path | None = None,
    _copy_hook: Callable[[Path, Path], None] | None = None,
) -> dict[str, object]:
    """Atomic-preflight plugin installer with strict SHA-256 ownership & rollback.

    If ANY conflict is detected during preflight (unmanaged file, byte-identical pre-existing
    file not in manifest, user-modified managed file, unverified legacy entry, or corrupt manifest),
    the ENTIRE installation aborts with zero writes and `ok=False`.
    """
    dst_root = Path(target_dir) if target_dir is not None else TARGET_DIR
    if not SOURCE_DIR.exists():
        raise FileNotFoundError(f"Plugin source directory not found: {SOURCE_DIR}")

    mf_status, prev_managed = _load_manifest_state(dst_root) if dst_root.exists() else ("missing", {})
    trusted_source = "manifest"
    conflicts: list[dict[str, str]] = []

    if mf_status == "corrupt":
        conflicts.append({"path": MANIFEST_NAME, "reason": "manifest_corrupt"})
    elif mf_status == "missing" and baseline_manifest is not None:
        bl_status, bl_files = _parse_manifest_file(Path(baseline_manifest))
        if bl_status != "valid":
            conflicts.append({"path": str(baseline_manifest), "reason": "baseline_manifest_invalid"})
        else:
            mf_status = "valid"
            prev_managed = bl_files
            trusted_source = "baseline_manifest"

    src_files = _collect_source_files()
    expected_files: set[Path] = {rel for _, rel in src_files}
    new_manifest: dict[Path, str | None] = {}
    to_write: list[tuple[Path, Path, str, bool]] = []  # (src, rel, src_sha, existed)
    to_delete: list[tuple[Path, str]] = []  # (rel, old_sha)
    unchanged = 0

    # --- Phase 1: Full read-only preflight ---
    for src, rel in src_files:
        dst = dst_root / rel
        src_sha = _sha256_file(src)
        if not dst.exists():
            to_write.append((src, rel, src_sha, False))
            new_manifest[rel] = src_sha
            continue

        if not dst.is_file():
            conflicts.append({"path": rel.as_posix(), "reason": "target_is_not_file"})
            continue

        dst_sha = _sha256_file(dst)
        # Ownership requires an explicit verified hash entry in the active/baseline manifest.
        # Byte-identical content alone NEVER proves ownership.
        if mf_status == "valid" and rel in prev_managed:
            old_sha = prev_managed[rel]
            if old_sha is not None and dst_sha == old_sha:
                if dst_sha == src_sha:
                    unchanged += 1
                else:
                    to_write.append((src, rel, src_sha, True))
                new_manifest[rel] = src_sha
                continue
            reason = "user_modified" if old_sha is not None else "unverified_ownership"
            conflicts.append({"path": rel.as_posix(), "reason": reason})
            continue

        if dst_sha == src_sha:
            conflicts.append({"path": rel.as_posix(), "reason": "unmanaged_identical_conflict"})
        else:
            conflicts.append({"path": rel.as_posix(), "reason": "unmanaged_name_conflict"})

    if mf_status == "valid":
        for rel in sorted(set(prev_managed.keys()) - expected_files, key=lambda p: len(p.parts), reverse=True):
            if _should_ignore(rel.parts) or _is_preserved_local_rule(rel.parts):
                continue
            cand = dst_root / rel
            if not cand.is_file():
                continue
            old_sha = prev_managed[rel]
            if old_sha is None:
                conflicts.append({"path": rel.as_posix(), "reason": "unverified_ownership"})
                continue
            if _sha256_file(cand) != old_sha:
                conflicts.append({"path": rel.as_posix(), "reason": "user_modified"})
                continue
            to_delete.append((rel, old_sha))

    # Abort entire transaction on ANY preflight conflict -> zero writes
    if conflicts:
        print(f"ABORTED install into {dst_root}: {len(conflicts)} conflict(s) detected (zero files written).")
        for cf in conflicts[:15]:
            print(f"  [conflict] {cf['path']} ({cf['reason']})")
        if len(conflicts) > 15:
            print(f"  ... and {len(conflicts) - 15} more conflict(s).")
        print("Safe migration options: (1) pass --baseline-manifest <trusted-old-hashes.json>, or (2) pass --stage-dir <new-empty-dir> to keep the old directory intact.")
        return {
            "ok": False,
            "aborted": True,
            "reason": "preflight_conflict",
            "target": str(dst_root),
            "copied": 0,
            "unchanged": unchanged,
            "removed": 0,
            "conflicts": conflicts,
            "manifest_status": mf_status,
            "manifest_present": mf_status == "valid",
            "trusted_source": trusted_source,
            "dry_run": dry_run,
        }

    if dry_run:
        print(f"[dry-run] Preflight OK: would write {len(to_write)} / unchanged {unchanged} / prune {len(to_delete)} file(s) in {dst_root}")
        return {
            "ok": True,
            "aborted": False,
            "target": str(dst_root),
            "copied": len(to_write),
            "unchanged": unchanged,
            "removed": len(to_delete),
            "conflicts": [],
            "manifest_status": mf_status,
            "manifest_present": mf_status == "valid",
            "trusted_source": trusted_source,
            "dry_run": True,
        }

    # --- Phase 2: Commit via staged temp files, checksum verify, atomic replace & verified rollback ---
    root_existed = dst_root.exists()
    mpath = dst_root / MANIFEST_NAME
    mpath_tmp = dst_root / f".{MANIFEST_NAME}.tmp"
    prev_manifest_bytes = mpath.read_bytes() if mpath.is_file() else None
    pre_snap: dict[str, str] = {}
    if root_existed:
        for p in sorted(dst_root.rglob("*")):
            if p.is_file():
                pre_snap[p.relative_to(dst_root).as_posix()] = _sha256_file(p)
    backups: dict[Path, tuple[bytes, int]] = {}  # rel -> (orig_bytes, orig_mode)
    created_files: list[Path] = []
    tmp_files: list[Path] = []
    deleted_backups: dict[Path, tuple[bytes, int]] = {}
    copied = 0
    removed = 0

    copier = _copy_hook or (lambda s, d: shutil.copy2(s, d))
    try:
        dst_root.mkdir(parents=True, exist_ok=True)
        for src, rel, src_sha, existed in to_write:
            dst = dst_root / rel
            if existed:
                st = dst.stat()
                backups[rel] = (dst.read_bytes(), st.st_mode)
            else:
                dst.parent.mkdir(parents=True, exist_ok=True)
            tmp_dst = dst.with_name(f".{dst.name}.bili_tmp_{os.getpid()}")
            # Track temp path BEFORE invoking copier so partial writes are ALWAYS rolled back
            tmp_files.append(tmp_dst)
            copier(src, tmp_dst)
            if not tmp_dst.is_file() or _sha256_file(tmp_dst) != src_sha:
                raise OSError(f"checksum mismatch after staging {rel.as_posix()}")
            os.replace(str(tmp_dst), str(dst))
            if tmp_dst in tmp_files:
                tmp_files.remove(tmp_dst)
            if not existed:
                created_files.append(rel)
            copied += 1

        for rel, _old_sha in to_delete:
            cand = dst_root / rel
            st = cand.stat()
            deleted_backups[rel] = (cand.read_bytes(), st.st_mode)
            cand.unlink()
            _prune_empty_parents(cand, dst_root)
            removed += 1

        tmp_files.append(mpath_tmp)
        _write_manifest(dst_root, new_manifest)
        if mpath_tmp in tmp_files:
            tmp_files.remove(mpath_tmp)
    except Exception as exc:
        rollback_errors: list[str] = []
        # 1) Remove any staged/partial temp files (including manifest temp)
        for tf in reversed(tmp_files):
            if tf.exists() or tf.is_symlink():
                try:
                    tf.unlink()
                    _prune_empty_parents(tf, dst_root)
                except OSError as rerr:
                    rollback_errors.append(f"tmp:{tf.name}:{rerr}")
        # 2) Remove files newly created in this transaction
        for rel in reversed(created_files):
            fp = dst_root / rel
            if fp.exists() or fp.is_symlink():
                try:
                    fp.unlink()
                    _prune_empty_parents(fp, dst_root)
                except OSError as rerr:
                    rollback_errors.append(f"created:{rel.as_posix()}:{rerr}")
        # 3) Restore modified managed files
        for rel, (orig_b, orig_mode) in backups.items():
            fp = dst_root / rel
            try:
                fp.parent.mkdir(parents=True, exist_ok=True)
                fp.write_bytes(orig_b)
                fp.chmod(orig_mode)
            except OSError as rerr:
                rollback_errors.append(f"restore:{rel.as_posix()}:{rerr}")
        # 4) Restore deleted obsolete managed files
        for rel, (orig_b, orig_mode) in deleted_backups.items():
            fp = dst_root / rel
            try:
                fp.parent.mkdir(parents=True, exist_ok=True)
                fp.write_bytes(orig_b)
                fp.chmod(orig_mode)
            except OSError as rerr:
                rollback_errors.append(f"undelete:{rel.as_posix()}:{rerr}")
        # 5) Restore manifest state
        if prev_manifest_bytes is not None:
            try:
                mpath.write_bytes(prev_manifest_bytes)
            except OSError as rerr:
                rollback_errors.append(f"manifest:{rerr}")
        elif mpath.exists():
            try:
                mpath.unlink()
            except OSError as rerr:
                rollback_errors.append(f"manifest_unlink:{rerr}")
        # 6) Remove newly created empty root if it did not exist beforehand
        if not root_existed and dst_root.exists():
            try:
                for sub in sorted(dst_root.rglob("*"), reverse=True):
                    if sub.is_dir() and not any(sub.iterdir()):
                        sub.rmdir()
                if not any(dst_root.iterdir()):
                    dst_root.rmdir()
            except OSError as rerr:
                rollback_errors.append(f"rmdir_root:{rerr}")

        # 7) Post-rollback integrity verification: NEVER claim rolled_back=True unless state matches!
        if root_existed:
            post_snap: dict[str, str] = {}
            if dst_root.exists():
                for p in sorted(dst_root.rglob("*")):
                    if p.is_file():
                        try:
                            post_snap[p.relative_to(dst_root).as_posix()] = _sha256_file(p)
                        except OSError as rerr:
                            rollback_errors.append(f"verify:{p.name}:{rerr}")
            if post_snap != pre_snap:
                rollback_errors.append("post_rollback_snapshot_mismatch")
        elif dst_root.exists():
            rem_files = [p.relative_to(dst_root).as_posix() for p in dst_root.rglob("*") if p.is_file()]
            if rem_files:
                rollback_errors.append(f"residual_files:{rem_files[:5]}")

        rollback_ok = len(rollback_errors) == 0
        status_msg = "rolled back and verified clean" if rollback_ok else f"ROLLBACK INCOMPLETE ({len(rollback_errors)} error(s))"
        print(f"FAILED install into {dst_root}: {exc} ({status_msg}).")
        for re_msg in rollback_errors[:10]:
            print(f"  [rollback_error] {re_msg}")
        return {
            "ok": False,
            "aborted": True,
            "rolled_back": rollback_ok,
            "rollback_ok": rollback_ok,
            "rollback_errors": rollback_errors,
            "reason": "write_failed",
            "error": str(exc),
            "target": str(dst_root),
            "copied": 0,
            "unchanged": unchanged,
            "removed": 0,
            "conflicts": [],
            "manifest_status": mf_status,
            "dry_run": False,
        }

    suffix = f" (pruned {removed} obsolete managed file(s))" if removed else ""
    print(f"Synced {copied} updated / {unchanged} unchanged file(s) for billion-context plugin to: {dst_root}{suffix}")
    clients = _detect_client_dirs()
    if len(clients) > 1:
        print(f"Detected client data dirs: {', '.join(c.name for c in clients)} (shared plugin target)")
    return {
        "ok": True,
        "aborted": False,
        "target": str(dst_root),
        "copied": copied,
        "unchanged": unchanged,
        "removed": removed,
        "conflicts": [],
        "manifest_status": mf_status,
        "manifest_present": True,
        "trusted_source": trusted_source,
        "dry_run": False,
    }


def uninstall(
    target_dir: Path | None = None,
    *,
    purge: bool = False,
    dry_run: bool = False,
) -> dict[str, object]:
    """Remove only hash-verified managed files; preserve user, modified, and unverified files."""
    dst_root = Path(target_dir) if target_dir is not None else TARGET_DIR
    if not dst_root.exists():
        print(f"Plugin directory not present: {dst_root}")
        return {
            "ok": True,
            "target": str(dst_root),
            "removed": 0,
            "preserved": 0,
            "conflicts": [],
            "manifest_status": "missing",
            "purged": False,
            "dry_run": dry_run,
        }

    if purge:
        if not dry_run:
            shutil.rmtree(dst_root)
        prefix = "[dry-run] Would purge" if dry_run else "Purged"
        print(f"{prefix} plugin directory (including data/, local rules, and unmanaged files): {dst_root}")
        return {
            "ok": True,
            "target": str(dst_root),
            "removed": -1,
            "preserved": 0,
            "conflicts": [],
            "manifest_status": "purged",
            "purged": True,
            "dry_run": dry_run,
        }

    mf_status, manifest = _load_manifest_state(dst_root)
    conflicts: list[dict[str, str]] = []
    removed = 0
    remaining_managed: dict[Path, str | None] = {}

    if mf_status == "missing":
        for item in sorted(dst_root.rglob("*")):
            if item.is_file():
                rel = item.relative_to(dst_root)
                if not _should_ignore(rel.parts) and not _is_preserved_local_rule(rel.parts):
                    conflicts.append({"path": rel.as_posix(), "reason": "no_manifest_unverified_ownership"})
        preserved = sum(1 for item in dst_root.rglob("*") if item.is_file())
        print(f"Refused to delete unverified files (no manifest) in: {dst_root} (preserved {preserved} file(s); pass --purge to wipe all)")
        for cf in conflicts[:10]:
            print(f"  [conflict:preserved] {cf['path']} ({cf['reason']})")
        return {
            "ok": False,
            "target": str(dst_root),
            "removed": 0,
            "preserved": preserved,
            "conflicts": conflicts,
            "used_manifest": False,
            "manifest_status": mf_status,
            "purged": False,
            "dry_run": dry_run,
        }

    if mf_status == "corrupt":
        conflicts.append({"path": MANIFEST_NAME, "reason": "manifest_corrupt"})
        preserved = sum(1 for item in dst_root.rglob("*") if item.is_file())
        print(f"Refused to delete files (corrupt manifest) in: {dst_root} (preserved {preserved} file(s); pass --purge to wipe all)")
        return {
            "ok": False,
            "target": str(dst_root),
            "removed": 0,
            "preserved": preserved,
            "conflicts": conflicts,
            "used_manifest": False,
            "manifest_status": mf_status,
            "purged": False,
            "dry_run": dry_run,
        }

    for rel in sorted(manifest.keys(), key=lambda p: len(p.parts), reverse=True):
        if _should_ignore(rel.parts) or _is_preserved_local_rule(rel.parts):
            continue
        cand = dst_root / rel
        if not cand.is_file():
            continue
        expected_sha = manifest[rel]
        if expected_sha is None:
            conflicts.append({"path": rel.as_posix(), "reason": "unverified_ownership"})
            remaining_managed[rel] = None
            continue
        cur_sha = _sha256_file(cand)
        if cur_sha != expected_sha:
            conflicts.append({"path": rel.as_posix(), "reason": "user_modified"})
            remaining_managed[rel] = expected_sha
            continue
        if not dry_run:
            try:
                cand.unlink()
                _prune_empty_parents(cand, dst_root)
            except OSError:
                conflicts.append({"path": rel.as_posix(), "reason": "unlink_failed"})
                remaining_managed[rel] = expected_sha
                continue
        removed += 1

    mpath = dst_root / MANIFEST_NAME
    if not dry_run:
        if remaining_managed:
            _write_manifest(dst_root, remaining_managed)
        elif mpath.is_file():
            try:
                mpath.unlink()
            except OSError:
                pass

    preserved = sum(1 for item in dst_root.rglob("*") if item.is_file())
    if not dry_run:
        try:
            if not any(dst_root.iterdir()):
                dst_root.rmdir()
        except OSError:
            pass

    prefix = "[dry-run] Would remove" if dry_run else "Removed"
    print(f"{prefix} {removed} hash-verified managed file(s) from: {dst_root} (preserved {preserved} unmanaged/modified/data/local-rule file(s); pass --purge to wipe all)")
    for cf in conflicts[:10]:
        print(f"  [conflict:preserved] {cf['path']} ({cf['reason']})")
    return {
        "ok": len(conflicts) == 0,
        "target": str(dst_root),
        "removed": removed,
        "preserved": preserved,
        "conflicts": conflicts,
        "used_manifest": True,
        "manifest_status": mf_status,
        "purged": False,
        "dry_run": dry_run,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Manage billion-context Antigravity plugin installation")
    parser.add_argument("--uninstall", action="store_true", help="Remove only hash-verified managed plugin files while preserving user, modified, unverified, data/, and rules/*.local.md")
    parser.add_argument("--purge", action="store_true", help="With --uninstall, delete the entire directory including data/, local rules, and unmanaged files")
    parser.add_argument("--target", type=Path, default=None, help="Override target plugin directory")
    parser.add_argument("--stage-dir", type=Path, default=None, help="Install cleanly into a separate new directory while keeping the old directory intact")
    parser.add_argument("--baseline-manifest", type=Path, default=None, help="Trusted SHA-256 baseline manifest for safe legacy migration")
    parser.add_argument("--export-baseline", type=Path, default=None, help="Export a trusted SHA-256 baseline manifest from --target directory and exit")
    parser.add_argument("--dry-run", action="store_true", help="Preview changes without modifying disk")
    args = parser.parse_args()
    if args.export_baseline is not None:
        src = args.target if args.target is not None else SOURCE_DIR
        res = export_baseline_manifest(src, args.export_baseline)
        print(f"Exported baseline manifest ({res['files_count']} files, v{res['version']}) to: {res['path']}")
        return 0
    if args.uninstall:
        res = uninstall(target_dir=args.target, purge=bool(args.purge), dry_run=bool(args.dry_run))
        return 0 if res.get("ok") else 1
    dst = args.stage_dir if args.stage_dir is not None else args.target
    res = install(target_dir=dst, dry_run=bool(args.dry_run), baseline_manifest=args.baseline_manifest)
    return 0 if res.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())

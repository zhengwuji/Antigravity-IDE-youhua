"""Transparent CLI Noise Filter & Vault Archiver (`PreToolUse.overwrite` target).

Executes a single safe foreground command, preserves its exact exit code, redacts secrets,
archives the full output into the local SQLite FTS5 vault if large, and prints only a
compact <=8.8KB error-anchor-preserving summary to stdout.
"""

from __future__ import annotations

import argparse
import base64
import subprocess
import sys
from pathlib import Path

PLUGIN_ROOT = Path(__file__).resolve().parent.parent
if str(PLUGIN_ROOT) not in sys.path:
    sys.path.insert(0, str(PLUGIN_ROOT))

from core.acp_store import ACPStore  # noqa: E402
from core.fast_tools import decode_process_output  # noqa: E402
from core.guard_engine import GuardEngine, compress_cli_output  # noqa: E402


def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        try:
            sys.stdout.reconfigure(encoding="utf-8")
        except Exception:
            pass

    parser = argparse.ArgumentParser(description="Billion-Context CLI Noise Filter")
    parser.add_argument("--cid", default="", help="Conversation ID")
    parser.add_argument("--data-dir", default=None, help="ACP plugin_data directory")
    parser.add_argument("--cmd", default=None, help="Original command string")
    parser.add_argument("--cmd-b64", default=None, help="UTF-8 Base64-encoded original command string (shell-safe)")
    args = parser.parse_args()

    orig_cmd = args.cmd
    if args.cmd_b64:
        orig_cmd = base64.b64decode(args.cmd_b64.encode("ascii")).decode("utf-8")
    if not orig_cmd:
        parser.error("One of --cmd or --cmd-b64 is required.")

    proc = subprocess.run(
        orig_cmd,
        shell=True,
        capture_output=True,
        check=False,
    )
    stdout_txt = decode_process_output(proc.stdout or b"")
    stderr_txt = decode_process_output(proc.stderr or b"")
    raw = stdout_txt + ("\n" + stderr_txt if stderr_txt else "")
    args.cmd = orig_cmd
    store = None
    guard = None
    try:
        store = ACPStore(data_dir=args.data_dir)
        guard = GuardEngine(store)
    except Exception:
        pass

    # SQZ-style session-level SHA-256 output deduplication (saves ~90% on repeated runs)
    dedup_ref = None
    if guard is not None and args.cid:
        try:
            dedup_ref = guard.check_and_record_cli_dedup(args.cid, args.cmd, raw, proc.returncode)
        except Exception:
            dedup_ref = None

    if dedup_ref is not None:
        trimmed = dedup_ref["inline_ref"]
        saved = dedup_ref["saved_bytes"]
        if guard is not None and saved > 0:
            try:
                guard.record_saving(args.cid or "global", "cli_dedup_ref", saved, args.cmd[:120])
            except Exception:
                pass
    else:
        trimmed, saved = compress_cli_output(raw, exit_code=proc.returncode, cmd=args.cmd)
        if saved > 0 and guard is not None:
            try:
                idx_res = guard.ctx_index(
                    text=raw,
                    label=f"cmd:{args.cmd[:50]}",
                    conversation_id=args.cid,
                )
                guard.update_cli_dedup_source(args.cid, raw, idx_res["source_id"])
                guard.record_saving(args.cid or "global", "cli_noise_filter", saved, args.cmd[:120])
                trimmed += f"\n[Full log archived in FTS5 vault `{idx_res['source_id']}` — saved {saved:,}B]"
            except Exception:
                pass

    sys.stdout.write(trimmed + ("\n" if trimmed and not trimmed.endswith("\n") else ""))
    sys.stdout.flush()
    return proc.returncode


if __name__ == "__main__":
    raise SystemExit(main())

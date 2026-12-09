"""Transparent CLI Noise Filter & Vault Archiver (`PreToolUse.overwrite` target).

Executes any safe foreground command (including PowerShell pipelines, `;`, `$vars`, and multi-line
scripts via Base64 `--cmd-b64`), preserves its exact exit code, redacts secrets, deduplicates
identical repeated outputs via SHA-256 `§ref`, archives full large outputs into the local SQLite
FTS5 vault, and prints only a compact error-anchor-preserving summary to stdout.
"""

from __future__ import annotations

import argparse
import base64
import os
import re
import subprocess
import sys
from pathlib import Path

PLUGIN_ROOT = Path(__file__).resolve().parent.parent
if str(PLUGIN_ROOT) not in sys.path:
    sys.path.insert(0, str(PLUGIN_ROOT))

from core.acp_store import ACPStore  # noqa: E402
from core.agy_utils import decode_process_output  # noqa: E402
from core.guard_engine import GuardEngine, MAX_INLINE_UTF8_BYTES, compress_cli_output  # noqa: E402


def _run_original_command(cmd_str: str) -> tuple[int, str, str]:
    env = dict(os.environ)
    env.setdefault("PYTHONIOENCODING", "utf-8")
    env.setdefault("PYTHONUTF8", "1")
    if sys.platform == "win32":
        # Execute via PowerShell -EncodedCommand (UTF-16LE Base64) so pipes, quotes, $,
        # Chinese characters, and column-0 here-strings run with 100% byte fidelity & UTF-8 output.
        ps_script = (
            "$ProgressPreference = 'SilentlyContinue'\n"
            "[Console]::OutputEncoding = [System.Text.Encoding]::UTF8\n"
            "$OutputEncoding = [System.Text.Encoding]::UTF8\n"
            "$LASTEXITCODE = 0\n"
            f"{cmd_str}\n"
            "if ($LASTEXITCODE -and $LASTEXITCODE -ne 0) { exit $LASTEXITCODE }\n"
            "if (-not $?) { exit 1 }\n"
        )
        encoded = base64.b64encode(ps_script.encode("utf-16-le")).decode("ascii")
        proc = subprocess.run(
            ["powershell.exe", "-NoProfile", "-OutputFormat", "Text", "-ExecutionPolicy", "Bypass", "-EncodedCommand", encoded],
            capture_output=True,
            check=False,
            env=env,
        )
        return proc.returncode, decode_process_output(proc.stdout or b""), decode_process_output(proc.stderr or b"")
    proc = subprocess.run(
        cmd_str,
        shell=True,
        capture_output=True,
        check=False,
        env=env,
    )
    return proc.returncode, decode_process_output(proc.stdout or b""), decode_process_output(proc.stderr or b"")


def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        try:
            sys.stdout.reconfigure(encoding="utf-8")
        except Exception:
            pass

    parser = argparse.ArgumentParser(description="Billion-Context CLI Noise Filter")
    parser.add_argument("--cid", default="", help="Conversation ID")
    parser.add_argument("--data-dir", default=None, help="ACP plugin_data directory")
    parser.add_argument("--cmd", default="", help="Original command string")
    parser.add_argument("--cmd-b64", default="", help="Base64-encoded UTF-8 original command string")
    parser.add_argument("--max-bytes", type=int, default=6144, help="Max inline UTF-8 bytes before semantic compression")
    args = parser.parse_args()

    cmd_str = args.cmd
    if args.cmd_b64:
        try:
            cmd_str = base64.b64decode(args.cmd_b64.encode("ascii")).decode("utf-8", errors="replace")
        except Exception:
            cmd_str = args.cmd
    if not cmd_str:
        return 0

    max_b = max(2048, min(MAX_INLINE_UTF8_BYTES, int(args.max_bytes or 6144)))
    returncode, stdout_txt, stderr_txt = _run_original_command(cmd_str)
    stderr_clean = re.sub(r"#<\s*CLIXML\s*\r?\n<Objs[\s\S]*?</Objs>\s*", "", stderr_txt or "").strip()
    raw = (stdout_txt or "") + ("\n" + stderr_clean if stderr_clean else "")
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
            dedup_ref = guard.check_and_record_cli_dedup(args.cid, cmd_str, raw, returncode)
        except Exception:
            dedup_ref = None

    if dedup_ref is not None:
        trimmed = dedup_ref["inline_ref"]
        saved = dedup_ref["saved_bytes"]
        if guard is not None and saved > 0:
            try:
                guard.record_saving(args.cid or "global", "cli_dedup_ref", saved, cmd_str[:120])
            except Exception:
                pass
    else:
        trimmed, saved = compress_cli_output(raw, exit_code=returncode, max_bytes=max_b, cmd=cmd_str)
        if saved > 0 and guard is not None:
            try:
                idx_res = guard.ctx_index(
                    text=raw,
                    label=f"cmd:{cmd_str[:50]}",
                    conversation_id=args.cid,
                )
                guard.update_cli_dedup_source(args.cid, raw, idx_res["source_id"])
                guard.record_saving(args.cid or "global", "cli_noise_filter", saved, cmd_str[:120])
                trimmed += f"\n[Billion-Context CLI Guard: archived full {len(raw.encode('utf-8')):,}B log in FTS5 vault `{idx_res['source_id']}`, saved {saved:,}B]"
            except Exception:
                pass

    sys.stdout.write(trimmed + ("\n" if trimmed and not trimmed.endswith("\n") else ""))
    sys.stdout.flush()
    return returncode


if __name__ == "__main__":
    raise SystemExit(main())

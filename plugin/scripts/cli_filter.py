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


def _drain_stream_bounded(stream: Any, out_chunks: list[bytes], max_capture_bytes: int = 2_097_152) -> None:
    """Drain one OS pipe cleanly without deadlocking sibling streams or buffering runaway output."""
    total = 0
    try:
        while True:
            chunk = stream.read(65536)
            if not chunk:
                break
            if total < max_capture_bytes:
                rem = max_capture_bytes - total
                out_chunks.append(chunk[:rem])
            total += len(chunk)
    except Exception:
        pass
    finally:
        try:
            stream.close()
        except Exception:
            pass


def _kill_process_tree(proc: subprocess.Popen[bytes]) -> None:
    if sys.platform == "win32":
        try:
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                capture_output=True,
                timeout=3,
                check=False,
                creationflags=subprocess.CREATE_NO_WINDOW,
            )
            return
        except Exception:
            pass
    try:
        proc.kill()
    except Exception:
        pass


def _run_original_command(cmd_str: str, timeout_sec: float | None = None) -> tuple[int, str, str, bool]:
    """Run command with isolated stdout/stderr readers & Windows pipe/tree timeout drain (`agy-dart #34`)."""
    import threading

    env = dict(os.environ)
    env.setdefault("PYTHONIOENCODING", "utf-8")
    env.setdefault("PYTHONUTF8", "1")
    eff_timeout = float(timeout_sec or os.environ.get("BILLION_CONTEXT_CLI_TIMEOUT_SEC") or 120.0)
    creationflags = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0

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
        cmd_args: Any = ["powershell.exe", "-NoProfile", "-OutputFormat", "Text", "-ExecutionPolicy", "Bypass", "-EncodedCommand", encoded]
        use_shell = False
    else:
        cmd_args = cmd_str
        use_shell = True

    proc = subprocess.Popen(
        cmd_args,
        shell=use_shell,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        stdin=subprocess.DEVNULL,
        env=env,
        creationflags=creationflags,
    )
    out_chunks: list[bytes] = []
    err_chunks: list[bytes] = []
    t_out = threading.Thread(target=_drain_stream_bounded, args=(proc.stdout, out_chunks), daemon=True)
    t_err = threading.Thread(target=_drain_stream_bounded, args=(proc.stderr, err_chunks), daemon=True)
    t_out.start()
    t_err.start()

    timed_out = False
    try:
        rc = int(proc.wait(timeout=max(1.0, eff_timeout)))
    except subprocess.TimeoutExpired:
        timed_out = True
        _kill_process_tree(proc)
        rc = 124
    # Give reader threads brief grace to drain pipe tails without hanging on inherited background handles
    t_out.join(timeout=1.5)
    t_err.join(timeout=1.5)
    incomplete = timed_out or t_out.is_alive() or t_err.is_alive()
    return (
        rc,
        decode_process_output(b"".join(out_chunks)),
        decode_process_output(b"".join(err_chunks)),
        incomplete,
    )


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
    parser.add_argument("--timeout", type=float, default=None, help="Optional command execution timeout in seconds")
    parser.add_argument("--min-saved-bytes", type=int, default=int(os.environ.get("BILLION_CONTEXT_CLI_MIN_SAVED", "256")), help="Minimum net bytes saved (after footer overhead) required before truncating/archiving")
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
    returncode, stdout_txt, stderr_txt, incomplete = _run_original_command(cmd_str, timeout_sec=args.timeout)
    stderr_clean = re.sub(r"#<\s*CLIXML\s*\r?\n<Objs[\s\S]*?</Objs>\s*", "", stderr_txt or "").strip()
    parts: list[str] = []
    if stdout_txt:
        parts.append(stdout_txt.rstrip("\n"))
    if stderr_clean:
        parts.append("[stderr]\n" + stderr_clean)
    if incomplete:
        parts.append("[Billion-Context CLI WARNING: stream incomplete or command timed out]")
    raw = "\n".join(parts)
    store = None
    guard = None
    try:
        store = ACPStore(data_dir=args.data_dir)
        guard = GuardEngine(store)
    except Exception:
        pass

    # SQZ-style session-level SHA-256 output deduplication (saves ~90% on repeated runs)
    dedup_ref = None
    if guard is not None and args.cid and not incomplete:
        try:
            dedup_ref = guard.check_and_record_cli_dedup(args.cid, cmd_str, raw, returncode)
        except Exception:
            dedup_ref = None

    vault_sid = ""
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
        raw_bytes = len(raw.encode("utf-8"))
        min_saved = max(0, int(args.min_saved_bytes))
        footer_est = 105
        net_saved = saved - footer_est if saved > 0 else 0
        if saved > 0 and net_saved >= min_saved:
            if guard is not None:
                try:
                    idx_res = guard.ctx_index(
                        text=raw,
                        label=f"cmd:{cmd_str[:50]}",
                        conversation_id=args.cid,
                    )
                    vault_sid = str(idx_res.get("source_id") or "")
                    guard.update_cli_dedup_source(args.cid, raw, vault_sid)
                    guard.record_saving(args.cid or "global", "cli_noise_filter", max(0, net_saved), cmd_str[:120])
                    footer = f"\n[Billion-Context CLI Guard: archived full {raw_bytes:,}B log in FTS5 vault `{vault_sid}`, saved {saved:,}B]"
                    if len((trimmed + footer).encode("utf-8")) < raw_bytes:
                        trimmed += footer
                except Exception:
                    pass
        else:
            trimmed = raw
            saved = 0

    if incomplete and "[Billion-Context CLI WARNING:" not in trimmed:
        trimmed += "\n[Billion-Context CLI WARNING: stream incomplete or command timed out]"

    if guard is not None and (incomplete or saved > 0 or returncode != 0):
        try:
            guard.record_cli_diagnostic(
                args.cid or "global",
                cmd_str=cmd_str,
                exit_code=returncode,
                incomplete=incomplete,
                truncated_bytes=int(saved or 0),
                source_id=vault_sid,
            )
        except Exception:
            pass

    sys.stdout.write(trimmed + ("\n" if trimmed and not trimmed.endswith("\n") else ""))
    sys.stdout.flush()
    return returncode


if __name__ == "__main__":
    raise SystemExit(main())

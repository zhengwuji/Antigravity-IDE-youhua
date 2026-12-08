"""Comprehensive unit & end-to-end integration tests for Billion-Context Studio v3.0."""

from __future__ import annotations

import hashlib
import io
import json
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import redirect_stdout
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent.parent
PLUGIN_DIR = ROOT_DIR / "plugin"
for p in (str(PLUGIN_DIR), str(ROOT_DIR)):
    if p not in sys.path:
        sys.path.insert(0, p)

from core.acp_store import ACPStore  # noqa: E402
from core.guard_engine import (  # noqa: E402
    MAX_INLINE_UTF8_BYTES,
    compress_cli_output,
    is_sensitive_file,
    redact_secrets,
    smart_crush_json,
    truncate_utf8_safe,
)
from scripts.hook_runner import process_hook  # noqa: E402
import bili  # noqa: E402


def _write_sample_transcript(
    folder: Path,
    num_turns: int = 12,
    input_tokens: int = 40000,
    model: str = "gemini-4-carbon-high",
) -> tuple[Path, Path]:
    logs_dir = folder / ".system_generated" / "logs"
    logs_dir.mkdir(parents=True, exist_ok=True)
    compact_path = logs_dir / "transcript.jsonl"
    full_path = logs_dir / "transcript_full.jsonl"

    compact_lines = []
    full_lines = []
    step = 0
    for t in range(num_turns):
        t_sec = (t * 12) % 60
        t_min = (t * 12) // 60
        u_content = f"<USER_REQUEST>\nTurn {t}: implement src/module_{t}.py and validate auth_token_{t}.\n</USER_REQUEST>"
        if t == 0:
            u_content += "\n<available_skills>acp-context-management</available_skills>"
        u = {
            "step_index": step,
            "source": "USER_EXPLICIT",
            "type": "USER_INPUT",
            "status": "DONE",
            "created_at": f"2026-11-26T10:{t_min:02d}:{t_sec:02d}Z",
            "content": u_content,
        }
        compact_lines.append(json.dumps(u))
        full_lines.append(json.dumps(u))
        step += 1

        total_in = input_tokens + t * 3000
        cached_in = int(total_in * 0.92)
        uncached_in = total_in - cached_in
        next_sec = (t * 12 + 5) % 60
        next_min = (t * 12 + 5) // 60
        p_full = {
            "step_index": step,
            "source": "MODEL",
            "type": "PLANNER_RESPONSE",
            "status": "DONE",
            "created_at": f"2026-11-26T10:{next_min:02d}:{next_sec:02d}Z",
            "model": model,
            "input_tokens": uncached_in,
            "cache_read_tokens": cached_in,
            "output_tokens": 420,
            "thinking": f"Internal chain of thought for turn {t} checking SECRET_TOKEN_{t}.",
            "content": f"Implemented src/module_{t}.py with helper fn_{t}() and verified tests." + (" padding " * 220),
            "tool_calls": [
                {"name": "write_file", "args": {"Path": f"d:/antigra/src/module_{t}.py"}},
                {"name": "run_command", "args": {"CommandLine": f"pytest tests/test_mod_{t}.py"}},
            ],
        }
        p_compact = dict(p_full)
        p_compact["truncated_fields"] = ["thinking"]
        p_compact["thinking"] = p_full["thinking"][:20]
        compact_lines.append(json.dumps(p_compact))
        full_lines.append(json.dumps(p_full))
        step += 1

    compact_path.write_text("\n".join(compact_lines) + "\n", encoding="utf-8")
    full_path.write_text("\n".join(full_lines) + "\n", encoding="utf-8")
    return compact_path, full_path


class TestACPKernelAndFusedGuards(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self.tmp.name)
        self.data_dir = self.tmp_path / "acp_data"
        self.store = ACPStore(data_dir=self.data_dir)
        self.tx_path, self.tx_full_path = _write_sample_transcript(
            self.tmp_path / "conv1", num_turns=12, input_tokens=45000
        )
        self.cid = "conv-test-001"
        self.store.register_session(
            conversation_id=self.cid,
            transcript_path=str(self.tx_path),
            artifact_dir=str(self.tmp_path / "conv1"),
            workspace_paths=[str(self.tmp_path)],
            cwd=str(self.tmp_path),
            model_name="gemini-4-carbon-high",
            context_window=100000,
        )

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_dual_window_512k_and_lsm_pipeline(self) -> None:
        st_before = self.store.get_status(self.cid, detail="full")
        self.assertEqual(st_before["telemetry"]["physical_window_tokens"], 512_000)

        cap = self.store.compress_steps(
            conversation_id=self.cid,
            range_ref="s00000..s00007",
            title="Bootstrap modules 0..3",
            summary="Built src/module_0.py..module_3.py.",
        )
        cap2 = self.store.compress_steps(
            conversation_id=self.cid,
            range_ref="s00008..s00015",
            title="Bootstrap modules 4..7",
            summary="Built src/module_4.py..module_7.py.",
        )
        m1 = self.store.compress_blocks(
            conversation_id=self.cid,
            block_ids=[cap["block_id"], cap2["block_id"]],
            title="Milestone 1",
            summary="Modules 0..7 complete.",
            operation="distill",
        )
        self.assertEqual(m1["tier"], "T2")
        st_after = self.store.get_status(self.cid, detail="compact")
        self.assertLess(st_after["telemetry"]["logical_working_tokens"], st_before["telemetry"]["logical_working_tokens"])

    def test_read_quota_guard_secret_block_dedup_and_edit_invalidation(self) -> None:
        guard = self.store.get_guard()

        # 1. Sensitive .env file is blocked; .env.example is allowed
        self.assertTrue(is_sensitive_file("d:/repo/.env"))
        self.assertFalse(is_sensitive_file("d:/repo/.env.example"))
        env_file = self.tmp_path / ".env"
        dummy_key = "sk-" + "testdummy0000000000000000"
        env_file.write_text(f"API_KEY={dummy_key}\n", encoding="utf-8")
        res_env = guard.evaluate_pre_read(self.cid, {"Path": str(env_file)})
        self.assertEqual(res_env["decision"], "deny")

        # 2. Oversized unranged read (>45KB) blocks on 1st strike with symbol outline, allows on 2nd strike!
        big_py = self.tmp_path / "big_service.py"
        big_py.write_text(
            "class AuthEngine:\n    pass\n\ndef verify_jwt(token: str) -> bool:\n    return True\n" + ("# pad line\n" * 4800),
            encoding="utf-8",
        )
        r_strike1 = guard.evaluate_pre_read(self.cid, {"Path": str(big_py)})
        self.assertEqual(r_strike1["decision"], "deny")
        self.assertIn("verify_jwt", r_strike1["reason"])
        r_strike2 = guard.evaluate_pre_read(self.cid, {"Path": str(big_py)})
        self.assertEqual(r_strike2["decision"], "allow")

        # 3. Unchanged duplicate read dedup (>=6KB, <=45KB) & edit invalidation
        med_py = self.tmp_path / "medium_mod.py"
        med_py.write_text("def compute_delta():\n    return 42\n" + ("# comment\n" * 800), encoding="utf-8")
        self.assertEqual(guard.evaluate_pre_read(self.cid, {"Path": str(med_py)})["decision"], "allow")
        dedup_hit = guard.evaluate_pre_read(self.cid, {"Path": str(med_py)})
        self.assertEqual(dedup_hit["decision"], "deny")
        self.assertIn("Duplicate-Read Guard", dedup_hit["reason"])

        # Editing the file invalidates read cache -> immediate allow!
        guard.invalidate_file_read(self.cid, str(med_py))
        self.assertEqual(guard.evaluate_pre_read(self.cid, {"Path": str(med_py)})["decision"], "allow")

    def test_cli_noise_trimmer_json_crusher_and_utf8_cap(self) -> None:
        # Multi-byte CJK safe truncation <= 8.8 KB
        cjk_heavy = "中文上下文压缩测试🚀" * 1200
        capped = truncate_utf8_safe(cjk_heavy, max_bytes=MAX_INLINE_UTF8_BYTES)
        self.assertLessEqual(len(capped.encode("utf-8")), MAX_INLINE_UTF8_BYTES)
        self.assertNotIn("\ufffd", capped)

        # Secret redaction + error anchor preservation in long test log
        dummy_token = "sk-" + "testdummyabcdefghijklmnopqrstuvwxyz"
        noisy_log = "\n".join(
            [f"Downloading pkg_{i}... 50% █████" for i in range(100)]
            + [f" token={dummy_token} "]
            + [f"test_case_{i} PASSED" for i in range(400)]
            + ["FAILED tests/test_auth.py::test_login - AssertionError: invalid signature"]
            + [f"test_tail_{i} PASSED" for i in range(200)]
        )
        trimmed, saved = compress_cli_output(noisy_log, exit_code=1)
        self.assertGreater(saved, 0)
        self.assertIn("AssertionError: invalid signature", trimmed)
        self.assertIn("sk-[REDACTED]", trimmed)
        self.assertLessEqual(len(trimmed.encode("utf-8")), MAX_INLINE_UTF8_BYTES)

        # Smart JSON crusher preserves error items
        huge_json = json.dumps(
            [{"id": i, "ok": True, "payload": "x" * 120} for i in range(150)]
            + [{"id": 999, "error": "DB_DEADLOCK_DETECTED"}]
        )
        crushed, was_json = smart_crush_json(huge_json)
        self.assertTrue(was_json)
        self.assertIn("DB_DEADLOCK_DETECTED", crushed)

    def test_watchdog_stall_rescue_and_auto_keepalive(self) -> None:
        guard = self.store.get_guard()
        guard.update_lease(
            self.cid,
            phase="LLM_INFLIGHT",
            detail="thinking",
            modified_file="src/auth.py",
            last_test_status="FAIL (exit 1)",
        )
        # Simulate stall (240s elapsed in LLM_INFLIGHT)
        w_sessions = guard.list_watchdog_sessions(now_ts=time.time() + 240)
        self.assertTrue(w_sessions[0]["stalled"])
        self.assertEqual(w_sessions[0]["phase"], "STALLED")

        # Build 1-click rescue brief
        rb = guard.build_rescue_brief(self.cid)
        self.assertIn("src/auth.py", rb["rescue_markdown"])
        self.assertIn("FAIL (exit 1)", rb["rescue_markdown"])

        # Auto-Keepalive test (with warm transcript timestamps & 1-ping cap)
        now_dt = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - 255))
        tx_warm = self.tmp_path / "warm_conv" / ".system_generated" / "logs" / "transcript.jsonl"
        tx_warm.parent.mkdir(parents=True, exist_ok=True)
        tx_warm.write_text(
            json.dumps(
                {
                    "step_index": 1,
                    "source": "MODEL",
                    "type": "PLANNER_RESPONSE",
                    "created_at": now_dt,
                    "model": "gemini-4-carbon-high",
                    "input_tokens": 1000,
                    "cache_read_tokens": 25000,
                    "output_tokens": 100,
                }
            ) + "\n",
            encoding="utf-8",
        )
        self.store.register_session("conv-warm", transcript_path=str(tx_warm))
        guard.update_lease("conv-warm", phase="IDLE")
        guard.set_session_keepalive_mode("conv-warm", "auto")

        sent_to: list[str] = []
        r1 = guard.tick_auto_keepalive("conv-warm", send_fn=lambda c, _m: (sent_to.append(c) or True))
        self.assertEqual(r1["pinged"], ["conv-warm"])
        # Second tick hits max_pings=1 cap -> does NOT spam!
        r2 = guard.tick_auto_keepalive("conv-warm", send_fn=lambda c, _m: (sent_to.append(c) or True))
        self.assertEqual(r2["pinged"], [])

    def test_fast_batch_and_fts5_vault_tools(self) -> None:
        guard = self.store.get_guard()
        sample_py = self.tmp_path / "sample_api.py"
        sample_py.write_text("class Router:\n    def dispatch(self, req):\n        return 'ok'\n", encoding="utf-8")

        bs = guard.batch_search([{"pattern": "dispatch", "type": "text"}], cwd=str(self.tmp_path), conversation_id=self.cid)
        self.assertIn("sample_api.py", bs["formatted"])

        rs = guard.read_slices(
            outlines=[str(sample_py)],
            slices=[{"path": str(sample_py), "ranges": [[1, 3]]}],
            cwd=str(self.tmp_path),
            conversation_id=self.cid,
        )
        self.assertIn("OUTLINE", rs)
        self.assertIn("Router", rs)

        rc = guard.run_checks(
            [{"name": "py-ver", "command": f'"{sys.executable}" -c "print(123)"'}],
            cwd=str(self.tmp_path),
            conversation_id=self.cid,
        )
        self.assertIn("[PASS] py-ver", rc)

        idx = guard.ctx_index(
            text="# Architecture\nUse WAL mode.\n## Caching\nKeep prefix deterministic.\n",
            label="arch-doc",
            conversation_id=self.cid,
        )
        self.assertEqual(idx["status"], "INDEXED")
        vhits = guard.ctx_vault_search("deterministic")
        self.assertGreater(len(vhits), 0)

        ex = guard.ctx_execute("print(sum(range(10)))", language="python", conversation_id=self.cid)
        self.assertEqual(ex["exit_code"], 0)
        self.assertIn("45", ex["output"])


class TestHooksMCPCLIAndHUD(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self.tmp.name)
        self.data_dir = self.tmp_path / "data"
        self.tx_path, _ = _write_sample_transcript(self.tmp_path / "conv_h", num_turns=10, input_tokens=280000)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_zero_prefix_pollution_hooks_and_stop_contract(self) -> None:
        common = {
            "conversationId": "conv-hook-v3",
            "workspacePaths": [str(self.tmp_path)],
            "transcriptPath": str(self.tx_path),
            "artifactDirectoryPath": str(self.tmp_path / "conv_h"),
            "modelName": "gemini-4-carbon-high",
            "cwd": str(self.tmp_path),
        }
        res_start = process_hook({**common, "hookEventName": "SessionStart"}, data_dir=self.data_dir)
        self.assertIn("v3.0 active", res_start["injectSteps"][0]["systemMessage"]["systemMessage"])

        # 280000 + 9*3000 = 307000 / 512000 = 60.0% -> SOFT -> UI-only zero-prefix alert (systemMessage == "")!
        res_pre = process_hook({**common, "hookEventName": "PreInvocation", "invocationNum": 1}, data_dir=self.data_dir)
        sys_obj = res_pre["injectSteps"][0]["systemMessage"]
        self.assertEqual(sys_obj["systemMessage"], "")
        self.assertIn("user_markdown", sys_obj["metadata"])

        # PreToolUse rewrites safe pytest command through cli_filter.py
        res_ptu = process_hook(
            {
                **common,
                "hookEventName": "PreToolUse",
                "toolCall": {"id": "t1", "name": "run_command", "args": {"CommandLine": "pytest tests/"}},
            },
            data_dir=self.data_dir,
        )
        self.assertEqual(res_ptu["decision"], "allow")
        self.assertIn("cli_filter.py", res_ptu["overwrite"]["CommandLine"])

        # Stop returns {"decision": "allow"} with 0 reason injection
        res_stop = process_hook({**common, "hookEventName": "Stop"}, data_dir=self.data_dir)
        self.assertEqual(res_stop, {"decision": "allow"})

    def test_mcp_deterministic_tools_zero_stderr_and_studio_ui(self) -> None:
        process_hook(
            {
                "hookEventName": "SessionStart",
                "conversationId": "conv-mcp-v3",
                "workspacePaths": [str(self.tmp_path)],
                "transcriptPath": str(self.tx_path),
                "artifactDirectoryPath": str(self.tmp_path / "conv_h"),
                "modelName": "gemini-4-carbon-high",
                "cwd": str(self.tmp_path),
            },
            data_dir=self.data_dir,
        )

        server_script = str(PLUGIN_DIR / "server" / "mcp_server.py")
        proc = subprocess.Popen(
            [sys.executable, server_script, "--data-dir", str(self.data_dir)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        try:
            assert proc.stdin and proc.stdout and proc.stderr

            def send(obj: dict) -> dict | None:
                proc.stdin.write((json.dumps(obj) + "\n").encode("utf-8"))
                proc.stdin.flush()
                if "id" not in obj:
                    return None
                return json.loads(proc.stdout.readline().decode("utf-8"))

            init_resp = send({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}})
            expected_ver = json.loads((PLUGIN_DIR / "plugin.json").read_text(encoding="utf-8"))["version"]
            self.assertEqual(init_resp["result"]["serverInfo"]["version"], expected_ver)

            l1 = send({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}})
            l2 = send({"jsonrpc": "2.0", "id": 3, "method": "tools/list", "params": {}})
            # Turn-0 SHA-256 prefix determinism check
            h1 = hashlib.sha256(json.dumps(l1["result"]["tools"], sort_keys=True).encode()).hexdigest()
            h2 = hashlib.sha256(json.dumps(l2["result"]["tools"], sort_keys=True).encode()).hexdigest()
            self.assertEqual(h1, h2)
            tool_names = [t["name"] for t in l1["result"]["tools"]]
            self.assertEqual(tool_names, sorted(tool_names))
            for expected in ("apply_edits", "batch_search", "quick_outline", "read_slices", "run_checks", "ctx_index", "ctx_execute", "ctx_rescue"):
                self.assertIn(expected, tool_names)

            # End-to-end JSON-RPC calls for newly added fast tools (quick_outline + apply_edits + batch_search)
            demo_ts = self.tmp_path / "mcp_demo.ts"
            demo_ts.write_text("export function hello(name: string) {\n  return `hi ${name}`;\n}\n", encoding="utf-8")
            qo_call = send(
                {
                    "jsonrpc": "2.0",
                    "id": 40,
                    "method": "tools/call",
                    "params": {
                        "name": "quick_outline",
                        "arguments": {"paths": ["mcp_demo.ts"], "cwd": str(self.tmp_path), "conversation_id": "conv-mcp-v3"},
                    },
                }
            )
            self.assertFalse(qo_call["result"]["isError"])
            self.assertIn("export function hello", qo_call["result"]["content"][0]["text"])

            ae_call = send(
                {
                    "jsonrpc": "2.0",
                    "id": 41,
                    "method": "tools/call",
                    "params": {
                        "name": "apply_edits",
                        "arguments": {
                            "cwd": str(self.tmp_path),
                            "conversation_id": "conv-mcp-v3",
                            "diff": True,
                            "edits": [
                                {
                                    "path": "mcp_demo.ts",
                                    "hunks": [{"target": "return `hi ${name}`;", "replacement": "return `hello ${name}`;"}],
                                }
                            ],
                        },
                    },
                }
            )
            self.assertFalse(ae_call["result"]["isError"])
            self.assertIn("APPLIED", ae_call["result"]["content"][0]["text"])
            self.assertIn("hello ${name}", demo_ts.read_text(encoding="utf-8"))

            res_read = send(
                {"jsonrpc": "2.0", "id": 4, "method": "resources/read", "params": {"uri": "ui://billion-context/dashboard.html"}}
            )
            self.assertIn("Billion Context Studio", res_read["result"]["contents"][0]["text"])

            ui_call = send(
                {"jsonrpc": "2.0", "id": 5, "method": "tools/call", "params": {"name": "context_estimator_ui", "arguments": {"conversation_id": "conv-mcp-v3"}}}
            )
            self.assertEqual(ui_call["result"]["structuredContent"]["estimator"]["sample_model_display"], "Gemini 4 Carbon 高")

            audit_call = send(
                {"jsonrpc": "2.0", "id": 6, "method": "tools/call", "params": {"name": "app_audit_prefix", "arguments": {}}}
            )
            self.assertGreater(audit_call["result"]["structuredContent"]["mcp_turn0_tokens"], 0)
            self.assertGreaterEqual(audit_call["result"]["structuredContent"]["skills_scanned"], 1)
        finally:
            if proc.stdin:
                proc.stdin.close()
            proc.wait(timeout=5)
            stderr_bytes = proc.stderr.read() if proc.stderr else b""
            if proc.stdout:
                proc.stdout.close()
            if proc.stderr:
                proc.stderr.close()
            # Exact 0-byte stderr invariant
            self.assertEqual(stderr_bytes, b"")

    def test_dwm_sdf_anti_aliased_hud_and_cli(self) -> None:
        from desktop_widget import ContextEstimatorApp
        from scripts.chatbar_widget import clamp_to_host_rect, render_aa_button_ppm

        ppm = render_aa_button_ppm(30, 42.0, True, (16, 185, 129), (56, 189, 248), False, False)
        self.assertTrue(ppm.startswith(b"P6\n30 30\n255\n"))
        # Strict Antigravity-window clamping check
        cx, cy = clamp_to_host_rect(10, 5, 30, (200, 100, 1400, 900), 1920, 1080)
        self.assertEqual((cx, cy), (208, 136))
        cx2, cy2 = clamp_to_host_rect(1800, 1050, 30, (200, 100, 1400, 900), 1920, 1080)
        self.assertEqual((cx2, cy2), (1400 - 30 - 8, 900 - 30 - 8))

        store = ACPStore(data_dir=self.data_dir)
        store.register_session(
            conversation_id="conv-hud-1",
            transcript_path=str(self.tx_path),
            artifact_dir=str(self.tmp_path / "conv_h"),
            workspace_paths=[str(self.tmp_path)],
            model_name="gemini-4-carbon-high",
        )
        app = ContextEstimatorApp(data_dir=self.data_dir, poll_ms=60000, auto_dock=False)
        try:
            app.open_popover()
            self.assertTrue(app.popover_open)
            self.assertEqual(app.val_labels["sample_model"].cget("text"), "Gemini 4 Carbon 高")
            app.cycle_keepalive_mode()
            self.assertIn("自适应", app.btn_keepalive.cget("text"))
            app.copy_rescue_brief_now()
            app.close_popover()
            self.assertFalse(app.popover_open)
        finally:
            app.quit()

        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = bili.main(["--data-dir", str(self.data_dir), "mode", "fast-32k"])
        self.assertEqual(rc, 0)
        self.assertIn("fast-32k", buf.getvalue())

        buf_audit = io.StringIO()
        with redirect_stdout(buf_audit):
            rc_audit = bili.main(["--data-dir", str(self.data_dir), "audit", "--workspace", str(PLUGIN_DIR)])
        self.assertEqual(rc_audit, 0)
        self.assertIn("MCP Turn-0 Budget", buf_audit.getvalue())

    def test_diff_read_guard_watchdog_sidecar_and_agentapi_audit(self) -> None:
        import os
        from sidecars.watchdog.watchdog_sidecar import run_once as sidecar_run_once

        store = ACPStore(data_dir=self.data_dir)
        store.register_session(
            conversation_id="conv-v3-diff",
            transcript_path=str(self.tx_path),
            artifact_dir=str(self.tmp_path / "conv_h"),
            workspace_paths=[str(self.tmp_path)],
            model_name="gemini-4-carbon-high",
        )
        guard = store.get_guard()
        guard.update_settings({"diff_read": True, "dedup_reads": True})

        src = self.tmp_path / "sample_mod.py"
        src.write_text("\n".join(f"line_{i} = {i}  # padding_for_diff_read_test" for i in range(220)) + "\n", encoding="utf-8")

        # 1st whole-file read allowed & recorded in file_snapshots
        d1 = guard.evaluate_pre_read("conv-v3-diff", {"Path": str(src)})
        self.assertEqual(d1["decision"], "allow")

        # Modify file with distinct mtime -> 2nd whole-file read triggers Diff-Read Guard with unified diff hunk
        src.write_text(
            "\n".join(f"line_{i} = {i if i != 10 else 999}  # padding_for_diff_read_test" for i in range(220)) + "\n",
            encoding="utf-8",
        )
        st_now = src.stat()
        os.utime(src, ns=(st_now.st_atime_ns, st_now.st_mtime_ns + 1_000_000_000))
        d2 = guard.evaluate_pre_read("conv-v3-diff", {"Path": str(src)})
        self.assertEqual(d2["decision"], "deny")
        self.assertIn("Diff-Read Guard", d2["reason"])
        self.assertIn("+line_10 = 999", d2["reason"])

        # 2nd strike passes through immediately
        d3 = guard.evaluate_pre_read("conv-v3-diff", {"Path": str(src)})
        self.assertEqual(d3["decision"], "allow")

        # Watchdog sidecar tick writes acp_rescue.md when stalled and updates heartbeat
        guard.update_lease("conv-v3-diff", phase="LLM_INFLIGHT")
        with store._connect() as conn:
            conn.execute(
                "UPDATE watchdog_leases SET updated_wall_ts = ? WHERE conversation_id = ?",
                (time.time() - 400.0, "conv-v3-diff"),
            )
        res_tick = sidecar_run_once(store, worker_id="sidecar:watchdog-test")
        self.assertGreaterEqual(res_tick["stalled"], 1)
        self.assertTrue((self.tmp_path / "conv_h" / "acp_rescue.md").exists())
        health = guard.get_watchdog_health()
        self.assertTrue(health["watchdog_active"])
        self.assertEqual(health["worker_id"], "sidecar:watchdog-test")

        # Turn-0 audit & agentapi probe
        audit = guard.audit_prefix_and_skills(str(PLUGIN_DIR))
        self.assertGreater(audit["mcp_turn0_tokens"], 0)
        self.assertGreaterEqual(audit["skills_scanned"], 1)
        cmd_probe = guard.resolve_agentapi_executable()
        if cmd_probe is not None:
            self.assertIsInstance(cmd_probe, list)
            self.assertGreater(len(cmd_probe), 0)

        # Recent-tail hard protection (acp-kernel parity)
        with self.assertRaises(ValueError) as ctx_err:
            store.compress_steps(
                conversation_id="conv-v3-diff",
                range_ref="s00000..s00028",
                title="Intrude tail",
                summary="Should be blocked by recent working tail protection.",
            )
        self.assertIn("protected recent working tail", str(ctx_err.exception))

        # Valid historical capture + Pin + Post-/compact automatic LSM rehydration
        cap = store.compress_steps(
            conversation_id="conv-v3-diff",
            range_ref="s00000..s00010",
            title="Initial setup",
            summary="Initialized WAL schema and verified 512K window.",
        )
        self.assertEqual(cap["status"], "COMPRESSED")
        store.pin(
            title="Zero-dep invariant",
            content="Use Python 3.12 stdlib only.",
            conversation_id="conv-v3-diff",
            scope="workspace",
            category="architecture",
        )
        res_rehyd = process_hook(
            {
                "hookEventName": "PreInvocation",
                "conversationId": "conv-v3-diff",
                "workspacePaths": [str(self.tmp_path)],
                "transcriptPath": str(self.tx_path),
                "artifactDirectoryPath": str(self.tmp_path / "conv_h"),
                "modelName": "gemini-4-carbon-high",
                "cwd": str(self.tmp_path),
                "lastUserInput": "/compact",
            },
            data_dir=self.data_dir,
        )
        rehyd_texts = [
            s["systemMessage"]["systemMessage"]
            for s in res_rehyd.get("injectSteps", [])
            if s.get("systemMessage", {}).get("systemMessage")
        ]
        self.assertTrue(any("<acp-memory-rehydration" in t and "Zero-dep invariant" in t for t in rehyd_texts))

        # Dashboard UI uses dropdown nav + live auto-refresh + strict window.sidecar check (no false HTTP/HTTPS match)
        html_ui = (PLUGIN_DIR / "ui" / "dashboard.html").read_text(encoding="utf-8")
        self.assertIn('id="navDropdown"', html_ui)
        self.assertIn('id="lblWindowCap"', html_ui)
        self.assertIn("window.sidecar.conversationId", html_ui)
        self.assertNotIn('location.protocol === "http:"', html_ui)
        self.assertNotIn('id="sessionSelect"', html_ui)
        self.assertNotIn('id="swTopWidget"', html_ui)
        self.assertNotIn('id="swAutoWidget"', html_ui)
        self.assertIn("setInterval", html_ui)
        self.assertNotIn("overflow-x: auto", html_ui)

        # Dynamic model context window detection (256K / 512K / 200K / 1M) & mid-session switch
        from core.acp_store import detect_physical_window, format_window_label

        self.assertEqual(format_window_label(detect_physical_window("gpt-5.4")), "256K")
        self.assertEqual(format_window_label(detect_physical_window("qwen3-coder-256k")), "256K")
        self.assertEqual(format_window_label(detect_physical_window("gemini-4-neon-medium")), "512K")
        self.assertEqual(format_window_label(detect_physical_window("claude-sonnet-4")), "200K")
        self.assertEqual(format_window_label(detect_physical_window("gemini-2.5-pro")), "1M")

        tx_256, _ = _write_sample_transcript(self.tmp_path / "conv_256", num_turns=4, input_tokens=64000)
        raw_lines = tx_256.read_text(encoding="utf-8").replace("gemini-4-carbon-high", "gpt-5.4")
        tx_256.write_text(raw_lines, encoding="utf-8")
        store.register_session("conv-256k", transcript_path=str(tx_256), model_name="gpt-5.4")
        snap_256 = store.get_estimator_snapshot("conv-256k")
        self.assertEqual(snap_256["estimator"]["window_label"], "256K")
        self.assertIn("/ 256K", snap_256["estimator"]["usage_display"])

        # Per-conversation isolation + regression test for is_widget_running with PID file present
        (self.data_dir / "chatbar_widget.pid").write_text(str(os.getpid()), encoding="utf-8")
        snap_with_pid = store.get_estimator_snapshot("conv-256k")
        self.assertTrue(snap_with_pid["guard"]["widget_running"])
        self.assertGreaterEqual(len(snap_with_pid.get("recent_sessions", [])), 1)
        (self.data_dir / "chatbar_widget.pid").unlink(missing_ok=True)

        snap_empty = store.get_estimator_snapshot("__empty__")
        self.assertIsNone(snap_empty["conversation_id"])
        self.assertTrue(snap_empty.get("is_empty_session"))
        self.assertEqual(snap_empty["estimator"]["usage_display"], "新会话待开始")
        self.assertEqual(snap_empty["blocks"], [])
        self.assertEqual(snap_empty["guard"]["combined_saved_display"], "0")

        snap_unseen = store.get_estimator_snapshot("conv-brand-new-unseen-999")
        self.assertIsNone(snap_unseen["conversation_id"])
        self.assertEqual(snap_unseen["blocks"], [])

        # Native Unified Watchdog+Studio Sidecar bridge strictly isolates per-conversation & blank new-chat state
        from sidecars.watchdog.bridge import handle_action as studio_bridge_action

        b_empty = studio_bridge_action(store, "snapshot", {"conversation_id": ""})
        self.assertIsNone(b_empty["conversation_id"])
        self.assertTrue(b_empty.get("is_empty_session"))
        b_256 = studio_bridge_action(store, "snapshot", {"conversation_id": "conv-256k"})
        self.assertEqual(b_256["conversation_id"], "conv-256k")
        self.assertEqual(b_256["estimator"]["window_label"], "256K")

        # Post-/compact CHECKPOINT boundary accuracy regression test:
        # Pre-compact 507K CHECKPOINT tokens & pre-compact steps MUST NOT pollute post-compact watermark!
        tx_cmp = self.tmp_path / "conv_cmp" / ".system_generated" / "logs" / "transcript.jsonl"
        tx_cmp.parent.mkdir(parents=True, exist_ok=True)
        cmp_steps = [
            {"step_index": 0, "type": "USER_INPUT", "content": "Old huge task " + ("x" * 20000), "created_at": "2026-11-27T09:00:00Z"},
            {"step_index": 1, "type": "PLANNER_RESPONSE", "model": "gemini-4-neon-high", "input_tokens": 4000, "cache_read_tokens": 500000, "output_tokens": 800, "content": "Old reply " + ("y" * 20000), "created_at": "2026-11-27T09:01:00Z"},
            {"step_index": 2, "type": "CHECKPOINT", "input_tokens": 3481, "cache_read_tokens": 504151, "output_tokens": 4200, "content": "# Summary after compact", "created_at": "2026-11-27T09:02:00Z"},
        ]
        tx_cmp.write_text("\n".join(json.dumps(x) for x in cmp_steps) + "\n", encoding="utf-8")
        store.register_session("conv-cmp-acc", transcript_path=str(tx_cmp), model_name="gemini-4-neon-high")
        # Immediately after CHECKPOINT (before next PLANNER_RESPONSE): must NOT show 507.6K (99.2%)!
        snap_just_cmp = store.get_estimator_snapshot("conv-cmp-acc")
        self.assertEqual(snap_just_cmp["estimator"]["measurement_source"], "post_compact")
        self.assertEqual(snap_just_cmp["estimator"]["compaction_count"], 1)
        self.assertLess(snap_just_cmp["estimator"]["physical_prompt_tokens"], 20_000)
        self.assertEqual(snap_just_cmp["estimator"]["pressure_level"], "OK")
        self.assertEqual(snap_just_cmp["unfolded_compressible_ranges"], [])

        # After first post-compact PLANNER_RESPONSE (2537 uncached + 92558 cached = 95095 exact):
        cmp_steps.append(
            {"step_index": 3, "type": "PLANNER_RESPONSE", "model": "gemini-4-neon-high", "input_tokens": 2537, "cache_read_tokens": 92558, "output_tokens": 500, "content": "Post-compact reply", "created_at": "2026-11-27T09:03:00Z"}
        )
        tx_cmp.write_text("\n".join(json.dumps(x) for x in cmp_steps) + "\n", encoding="utf-8")
        snap_post_cmp = store.get_estimator_snapshot("conv-cmp-acc")
        self.assertEqual(snap_post_cmp["estimator"]["measurement_source"], "exact")
        self.assertEqual(snap_post_cmp["estimator"]["physical_prompt_tokens"], 95_095)
        self.assertEqual(snap_post_cmp["estimator"]["remaining_tokens"], 512_000 - 95_095)
        self.assertEqual(snap_post_cmp["estimator"]["cached_tokens"], 92_558)
        self.assertEqual(snap_post_cmp["estimator"]["uncached_tokens"], 2_537)
        self.assertAlmostEqual(snap_post_cmp["estimator"]["physical_percent_num"], 18.6, places=1)
        self.assertEqual(snap_post_cmp["estimator"]["pressure_level"], "OK")
        self.assertIn('id="valHeroPct"', html_ui)
        self.assertIn('id="barCached"', html_ui)
        self.assertIn('id="valHeroRemain"', html_ui)
        self.assertIn("上下文窗口", html_ui)
        self.assertNotIn("上下文水位", html_ui)
        self.assertNotIn("物理:", html_ui)

        # Ultra-Fusion SOTA compression tests:
        # 1) Python AST skeleton + binary media pass-through
        from core.smart_compressor import compress_code_skeleton, compress_semantic_cli, is_binary_media_file

        ast_sample = self.tmp_path / "ast_demo.py"
        ast_sample.write_text(
            '"""Core payment engine."""\nimport os\n\nMAX_RETRY = 3\n\nclass Ledger:\n    def charge(self, uid: str, amount: float = 0.0) -> bool:\n        """Charge user."""\n        return True\n',
            encoding="utf-8",
        )
        skel = compress_code_skeleton(ast_sample)
        self.assertEqual(skel["mode"], "python_ast_skeleton")
        skel_text = "\n".join(skel["outline"])
        self.assertIn("class Ledger:", skel_text)
        self.assertIn("def charge(self, uid: str, amount: float=...) -> bool", skel_text)

        fake_png = self.tmp_path / "big_img.png"
        fake_png.write_bytes(b"\x89PNG\r\n\x1a\n" + (b"\x00" * 60000))
        self.assertTrue(is_binary_media_file(fake_png))
        self.assertEqual(guard.evaluate_pre_read("conv-v3-diff", {"Path": str(fake_png)})["decision"], "allow")

        # 2) RTK-style git diff adapter + pytest 0%-loss failure trace adapter + SQZ SHA-256 CLI dedup
        big_diff = (
            "diff --git a/src/app.py b/src/app.py\nindex 1111111..2222222 100644\n--- a/src/app.py\n+++ b/src/app.py\n@@ -1,5 +1,6 @@\n"
            + (" unchanged context line padding to exceed inline threshold 8800 bytes\n" * 180)
            + "-old_call()\n+new_call()\n"
        )
        c_diff, saved_diff, strat_diff = compress_semantic_cli(big_diff, cmd="git diff")
        self.assertEqual(strat_diff, "git_diff_adapter")
        self.assertGreater(saved_diff, 5000)
        self.assertIn("+new_call()", c_diff)

        big_pytest = (
            "=== test session starts ===\n"
            + "\n".join(f"tests/test_suite.py::test_ok_{i} PASSED" for i in range(450))
            + "\n=== FAILURES ===\nFAILED tests/test_suite.py::test_auth - AssertionError: bad jwt\n1 failed, 450 passed\n"
        )
        c_pt, saved_pt, strat_pt = compress_semantic_cli(big_pytest, cmd="pytest", exit_code=1)
        self.assertEqual(strat_pt, "test_runner_adapter")
        self.assertGreater(saved_pt, 5000)
        self.assertIn("AssertionError: bad jwt", c_pt)

        # SQZ SHA-256 session CLI dedup
        rep_out = "log line payload " * 200
        self.assertIsNone(guard.check_and_record_cli_dedup("conv-v3-diff", "pytest", rep_out, 0))
        dedup_hit = guard.check_and_record_cli_dedup("conv-v3-diff", "pytest", rep_out, 0)
        self.assertIsNotNone(dedup_hit)
        self.assertIn("§ref:", dedup_hit["inline_ref"])

        # 3) Zero-LLM extractive auto_fold + auto_distill with guaranteed convergence
        af1 = store.auto_fold_episode(conversation_id="conv-256k", range_ref="s00000..s00001", force=True)
        self.assertTrue(af1["zero_llm"])
        self.assertEqual(af1["status"], "COMPRESSED")
        af2 = store.auto_fold_episode(conversation_id="conv-256k", range_ref="s00002..s00003", force=True)
        self.assertTrue(af2["zero_llm"])
        ad = store.auto_distill_blocks(conversation_id="conv-256k", block_ids=[af1["block_id"], af2["block_id"]])
        self.assertTrue(ad["zero_llm"])
        self.assertEqual(ad["tier"], "T2")

        # 4) Per-model adaptive KV-Cache TTL (Neon 60m vs 3.8-Flash 8m + cross-session empirical learning/tightening)
        now_t = time.time()
        neon_steps = [
            {"step_index": 0, "type": "PLANNER_RESPONSE", "model": "gemini-4-neon-high", "input_tokens": 1000, "cache_read_tokens": 40000, "output_tokens": 200, "created_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now_t - 3500))},
            {"step_index": 1, "type": "PLANNER_RESPONSE", "model": "gemini-4-neon-high", "input_tokens": 800, "cache_read_tokens": 41000, "output_tokens": 200, "created_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now_t - 100))},
        ]
        kv_neon = guard.analyze_session_kv_cache(neon_steps, "gemini-4-neon-high", now_ts=now_t)
        self.assertEqual(kv_neon["effective_ttl_sec"], 3600)
        self.assertEqual(kv_neon["effective_ttl_label"], "60 分钟")
        self.assertGreater(kv_neon["ttl_remaining_sec"], 3400)

        flash_steps = [
            {"step_index": 0, "type": "PLANNER_RESPONSE", "model": "gemini-3.8-flash", "input_tokens": 1000, "cache_read_tokens": 30000, "output_tokens": 150, "created_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now_t - 440))},
        ]
        kv_flash = guard.analyze_session_kv_cache(flash_steps, "gemini-3.8-flash", now_ts=now_t)
        self.assertEqual(kv_flash["effective_ttl_sec"], 480)
        self.assertEqual(kv_flash["effective_ttl_label"], "8 分钟")
        self.assertEqual(kv_flash["warmth"], "COOLING")

        # Cross-session empirical upward promotion: a 5m-default model proving 22m warm hit learns 30m (1800s) and persists!
        carb_steps = [
            {"step_index": 0, "type": "PLANNER_RESPONSE", "model": "gemini-4-carbon-high", "input_tokens": 1000, "cache_read_tokens": 35000, "output_tokens": 100, "created_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now_t - 1500))},
            {"step_index": 1, "type": "PLANNER_RESPONSE", "model": "gemini-4-carbon-high", "input_tokens": 500, "cache_read_tokens": 36000, "output_tokens": 100, "created_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now_t - 180))},
        ]
        kv_carb = guard.analyze_session_kv_cache(carb_steps, "gemini-4-carbon-high", now_ts=now_t)
        self.assertEqual(kv_carb["effective_ttl_sec"], 1800)
        self.assertEqual(kv_carb["ttl_source"], "empirical_learned")
        # Next brand-new session on gemini-4-carbon-medium inherits the learned 30m TTL!
        kv_carb_next = guard.analyze_session_kv_cache(
            [{"step_index": 0, "type": "PLANNER_RESPONSE", "model": "gemini-4-carbon-medium", "input_tokens": 500, "cache_read_tokens": 20000, "output_tokens": 100, "created_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now_t - 100))}],
            "gemini-4-carbon-medium",
            now_ts=now_t,
        )
        self.assertEqual(kv_carb_next["effective_ttl_sec"], 1800)

        # Two-sided empirical tightening: if a 60m-default model cold-busts after 12m idle, tighten TTL downward!
        neon_tight_steps = [
            {"step_index": 0, "type": "PLANNER_RESPONSE", "model": "gemini-4-neon-custom", "input_tokens": 1000, "cache_read_tokens": 40000, "output_tokens": 100, "created_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now_t - 900))},
            {"step_index": 1, "type": "PLANNER_RESPONSE", "model": "gemini-4-neon-custom", "input_tokens": 41000, "cache_read_tokens": 0, "output_tokens": 100, "created_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now_t - 180))},
        ]
        kv_tight = guard.analyze_session_kv_cache(neon_tight_steps, "gemini-4-neon-custom", now_ts=now_t)
        self.assertEqual(kv_tight["ttl_source"], "empirical_tightened")
        self.assertLessEqual(kv_tight["effective_ttl_sec"], 660)

        # 5) Regression checks from v3.2.2 self-audit:
        # Blank new-chat search works across workspace pins/blocks without crashing
        empty_search = studio_bridge_action(store, "app_search_context", {"conversation_id": "", "query": "Zero-dep"})
        self.assertGreaterEqual(empty_search["total_hits"], 1)
        # Session purge clears cli_dedup_cache so post-/compact runs never emit stale §ref pointers
        guard.ctx_purge(scope="session", conversation_id="conv-v3-diff")
        self.assertIsNone(guard.check_and_record_cli_dedup("conv-v3-diff", "pytest", rep_out, 0))

    def test_chatbar_widget_low_cpu_optimizations(self) -> None:
        from unittest.mock import patch
        from scripts import chatbar_widget as cw

        # 1) Host exe matching supports both Antigravity.exe and Antigravity IDE.exe
        self.assertTrue(cw._is_antigravity_exe_name("Antigravity.exe"))
        self.assertTrue(cw._is_antigravity_exe_name("Antigravity IDE.exe"))
        self.assertFalse(cw._is_antigravity_exe_name("chrome.exe"))
        self.assertFalse(cw._is_antigravity_exe_name(""))

        # 2) LRU cache prevents recomputing identical SDF button / progress bar PPM buffers
        cw.render_aa_button_ppm.cache_clear()
        ppm1 = cw.render_aa_button_ppm(30, 50.0, True, (16, 185, 129), (56, 189, 248), False, False)
        ppm2 = cw.render_aa_button_ppm(30, 50.0, True, (16, 185, 129), (56, 189, 248), False, False)
        self.assertIs(ppm1, ppm2)
        self.assertGreaterEqual(cw.render_aa_button_ppm.cache_info().hits, 1)

        cw.render_aa_progress_bar_ppm.cache_clear()
        bar1 = cw.render_aa_progress_bar_ppm(316, 6, 50.0, (16, 185, 129))
        bar2 = cw.render_aa_progress_bar_ppm(316, 6, 50.0, (16, 185, 129))
        self.assertIs(bar1, bar2)
        self.assertGreaterEqual(cw.render_aa_progress_bar_ppm.cache_info().hits, 1)

        # 3) Dirty check skips redundant PhotoImage rebuilds, hidden state skips polling, and absent host auto-exits
        store = ACPStore(data_dir=self.data_dir)
        store.register_session(
            conversation_id="conv-opt-1",
            transcript_path=str(self.tx_path),
            artifact_dir=str(self.tmp_path / "conv_opt"),
            workspace_paths=[str(self.tmp_path)],
            model_name="gemini-4-carbon-high",
        )
        app = cw.ContextEstimatorApp(data_dir=self.data_dir, poll_ms=60000, auto_dock=False)
        try:
            first_photo = app._btn_photo
            app._render_orb()
            self.assertIs(app._btn_photo, first_photo)

            # Hidden state skips polling completely
            app._hidden_by_focus = True
            self.assertFalse(app._poll_once(force=False))

            # Visible + unchanged signature skips redundant full poll
            app._hidden_by_focus = False
            app._last_snapshot_sig = app._compute_live_data_sig()
            self.assertFalse(app._poll_once(force=False))
            self.assertTrue(app._poll_once(force=True))

            # Absent host auto-exits after HOST_ABSENT_EXIT_SEC
            app._hidden_by_focus = True
            with patch.object(cw, "is_antigravity_process_running", return_value=False):
                self.assertTrue(app._check_host_alive_once())
                app._host_absent_since = (app._host_absent_since or 0.0) - (app.HOST_ABSENT_EXIT_SEC + 1.0)
                self.assertFalse(app._check_host_alive_once())
                self.assertTrue(app._quitting)
        finally:
            if not app._quitting:
                app.quit()

    def test_v34_fast_tools_apply_edits_quick_outline_search_checks_and_snapshot(self) -> None:
        import os
        from core.fast_tools import (
            batch_search_fast,
            build_workspace_snapshot,
            unwrap_windows_powershell,
            validate_readonly_git_args,
        )

        store = ACPStore(data_dir=self.data_dir)
        ws = self.tmp_path / "ws_v34"
        ws.mkdir(parents=True, exist_ok=True)
        cid = "conv-v34-fast"
        store.register_session(
            conversation_id=cid,
            transcript_path=str(self.tx_path),
            artifact_dir=str(self.tmp_path / "conv_h"),
            workspace_paths=[str(ws)],
            cwd=str(ws),
            model_name="gemini-4-neon-high",
        )
        guard = store.get_guard()

        # 1) Multi-language quick_outline (TS, Vue, CSS, Rust, Markdown, JSON) + lineRanges shorthand
        (ws / "src").mkdir()
        ts_file = ws / "src" / "server.ts"
        ts_file.write_text(
            "export class ApiServer {\n  start() {}\n}\n"
            "app.get('/health', () => 'ok');\n"
            "export const compute = (x: number) => {\n  return x * 2;\n};\n",
            encoding="utf-8",
        )
        vue_file = ws / "src" / "Card.vue"
        vue_file.write_text(
            "<template>\n  <div id=\"card-root\">Hi</div>\n</template>\n<script setup>\nconst a = 1;\n</script>\n<style>\n.card { color: red; }\n</style>\n",
            encoding="utf-8",
        )
        rs_file = ws / "src" / "lib.rs"
        rs_file.write_text("pub struct Engine {}\npub async fn run_job() -> usize {\n    1\n}\n", encoding="utf-8")
        md_file = ws / "README_DEMO.md"
        md_file.write_text("# Intro\nHello\n## Architecture\nDetails\n", encoding="utf-8")
        (ws / "package.json").write_text('{\n  "name": "demo",\n  "scripts": {"build": "tsc", "test": "vitest"}\n}\n', encoding="utf-8")

        qo = guard.quick_outline(
            ["src/server.ts", "src/Card.vue", "src/lib.rs", "README_DEMO.md", "package.json"],
            cwd=str(ws),
            conversation_id=cid,
        )
        self.assertIn("export class ApiServer", qo)
        self.assertIn("app.get('/health'", qo)
        self.assertIn("<template>", qo)
        self.assertIn("pub async fn run_job", qo)
        self.assertIn("## Architecture", qo)
        self.assertLessEqual(len(qo.encode("utf-8")), MAX_INLINE_UTF8_BYTES)

        # read_slices compact lineRanges (including Windows absolute path with drive colon)
        rs_txt = guard.read_slices(
            line_ranges=["src/server.ts:1-3", f"{rs_file}:2-4"],
            cwd=str(ws),
            conversation_id=cid,
        )
        self.assertIn("export class ApiServer", rs_txt)
        self.assertIn("pub async fn run_job", rs_txt)

        # 2) apply_edits: atomic rollback, CRLF + BOM preservation, <=50-line drift recovery,
        #    boundary & secret blocking, inline verify, and ACP read-dedup + rescue ledger sync!
        bom_crlf_file = ws / "src" / "config.py"
        bom_crlf_body = ("# header\r\n" * 12) + "TIMEOUT = 10\r\n" + ("# pad line for dedup size check\r\n" * 240)
        bom_crlf_file.write_bytes(b"\xef\xbb\xbf" + bom_crlf_body.encode("utf-8"))

        # Read once -> triggers duplicate-read guard on 2nd read
        self.assertEqual(guard.evaluate_pre_read(cid, {"Path": str(bom_crlf_file)})["decision"], "allow")
        self.assertEqual(guard.evaluate_pre_read(cid, {"Path": str(bom_crlf_file)})["decision"], "deny")

        # Atomic failure: second edit invalid -> first edit MUST NOT touch disk
        aborted = guard.apply_edits(
            edits=[
                {"path": "src/config.py", "hunks": [{"target": "TIMEOUT = 10", "replacement": "TIMEOUT = 99"}]},
                {"path": "src/server.ts", "hunks": [{"target": "NON_EXISTENT_ANCHOR", "replacement": "x"}]},
            ],
            cwd=str(ws),
            conversation_id=cid,
        )
        self.assertFalse(aborted["ok"])
        self.assertIn("TIMEOUT = 10", bom_crlf_file.read_text(encoding="utf-8-sig"))

        # Path escape, .git internals, and .env secret edits are blocked
        for bad_path in ("../outside_escape.txt", ".git/config", ".env"):
            bad = guard.apply_edits(
                edits=[{"path": bad_path, "create": "blocked"}],
                cwd=str(ws),
                conversation_id=cid,
            )
            self.assertFalse(bad["ok"])

        # Valid multi-file edit with drifted startLine (auto-recovered), new file creation, diff, and inline verify
        applied = guard.apply_edits(
            edits=[
                {
                    "path": "src/config.py",
                    "hunks": [{"target": "TIMEOUT = 10", "replacement": "TIMEOUT = 30", "startLine": 1, "endLine": 4}],
                },
                {"path": "src/helper.py", "create": "def add(a, b):\n    return a + b\n"},
            ],
            cwd=str(ws),
            conversation_id=cid,
            diff=True,
            verify=f'"{sys.executable}" -c "import sys; sys.path.insert(0, \'src\'); import helper; assert helper.add(2,3)==5; print(\'VERIFY_OK\')"',
        )
        self.assertTrue(applied["ok"])
        self.assertIn("auto-shifted", applied["formatted"])
        self.assertIn("[VERIFY PASS]", applied["formatted"])
        self.assertIn("VERIFY_OK", applied["formatted"])
        # CRLF and UTF-8 BOM preserved on config.py
        raw_after = bom_crlf_file.read_bytes()
        self.assertTrue(raw_after.startswith(b"\xef\xbb\xbf"))
        self.assertIn(b"TIMEOUT = 30\r\n", raw_after)

        # ACP read-dedup cache was invalidated automatically by apply_edits -> immediate allow!
        self.assertEqual(guard.evaluate_pre_read(cid, {"Path": str(bom_crlf_file)})["decision"], "allow")
        # Rescue brief automatically lists modified files and verify status!
        rescue = guard.build_rescue_brief(cid)
        self.assertTrue(any("config.py" in f for f in rescue["modified_files"]))
        self.assertEqual(rescue["last_test_status"], "PASS")

        # bestEffort commits valid file while reporting diagnostic for failed file
        be = guard.apply_edits(
            edits=[
                {"path": "src/helper.py", "hunks": [{"target": "return a + b", "replacement": "return a + b + 0"}]},
                {"path": "src/server.ts", "hunks": [{"target": "    return x * 2;", "replacement": "x"}]},
            ],
            cwd=str(ws),
            conversation_id=cid,
            best_effort=True,
        )
        self.assertFalse(be["ok"])
        self.assertIn("modified=1", be["formatted"])
        self.assertIn("Hint:", be["formatted"])

        # 3) Upgraded batch_search: text, regex, glob with `|` recovery + mtime sort, fuzzy, read-only git
        os.utime(rs_file, (time.time() + 10, time.time() + 10))
        bs_all = guard.batch_search(
            queries=[
                {"type": "text", "pattern": "ApiServer", "fileType": "typescript"},
                {"type": "regex", "pattern": r"fn\s+run_job", "outputMode": "files_with_matches"},
                {"type": "glob", "pattern": "*.ts|*.rs", "sortBy": "mtime"},
                {"type": "fuzzy", "pattern": "card vue"},
                {"type": "git", "pattern": "branch -D main"},  # must be blocked!
            ],
            cwd=str(ws),
            conversation_id=cid,
        )
        self.assertIn("server.ts", bs_all["formatted"])
        self.assertIn("lib.rs", bs_all["formatted"])
        self.assertIn("Card.vue", bs_all["formatted"])
        self.assertIn("ERROR:", bs_all["formatted"])
        # Python fallback engine also works identically
        bs_py = batch_search_fast(
            queries=[{"type": "text", "pattern": "ApiServer", "fileType": "ts", "outputMode": "count"}],
            cwd=str(ws),
            force_python=True,
        )
        self.assertIn("src/server.ts:1", bs_py["formatted"])
        # Read-only git validator allows safe queries & blocks mutating/config flags
        self.assertEqual(validate_readonly_git_args("status --short"), ["status", "--short"])
        with self.assertRaises(ValueError):
            validate_readonly_git_args("-c core.pager=calc status")
        with self.assertRaises(ValueError):
            validate_readonly_git_args("push origin main")

        # 4) Upgraded run_checks: compact PASS + Head-Tail FAIL + full mode + Windows PS unwrap
        if sys.platform == "win32":
            self.assertEqual(unwrap_windows_powershell('powershell -NoProfile -Command "git status"'), "git status")
            self.assertIn("Get-ChildItem", unwrap_windows_powershell('powershell -Command "Get-ChildItem"'))

        rc_compact = guard.run_checks(
            commands=[
                {"name": "ok-cmd", "command": f'"{sys.executable}" -c "print(\'line1\\nALL_GREEN\')"'},
                {
                    "name": "fail-cmd",
                    "command": f'"{sys.executable}" -c "import sys; print(\'ROOT_CAUSE_ERR\'); print(\'noise\\n\'*400); print(\'TAIL_SUMMARY_FAIL\'); sys.exit(2)"',
                },
            ],
            cwd=str(ws),
            conversation_id=cid,
            concurrency=2,
            output_mode="compact",
        )
        self.assertIn("[PASS] ok-cmd", rc_compact)
        self.assertIn("ALL_GREEN", rc_compact)
        self.assertIn("[FAIL (exit 2)] fail-cmd", rc_compact)
        self.assertIn("ROOT_CAUSE_ERR", rc_compact)
        self.assertLessEqual(len(rc_compact.encode("utf-8")), MAX_INLINE_UTF8_BYTES)

        # 5) SessionStart 250ms snapshot with 2-level tree, npm_scripts, and >24KB oversized rule warning
        (ws / "AGENTS.md").write_text("# Huge Rule\n" + ("rule line padding\n" * 1600), encoding="utf-8")
        snap = build_workspace_snapshot(ws)
        self.assertIn("src/", snap["layout_str"])
        self.assertIn("npm_scripts=build,test", snap["layout_str"])
        self.assertIn("Rule-Limit Warning", snap["rule_warning"])
        self.assertIn("AGENTS.md", snap["rule_warning"])

        # 6) bili multi-file outline & doctor ripgrep check
        buf_out = io.StringIO()
        with redirect_stdout(buf_out):
            rc_out = bili.main(["outline", str(ts_file), str(rs_file)])
        self.assertEqual(rc_out, 0)
        self.assertIn("ApiServer", buf_out.getvalue())
        self.assertIn("run_job", buf_out.getvalue())

        # 7) Live Windows PowerShell execution check for PreToolUse cli_filter rewrite (--cmd-b64 + `&` call op)
        if sys.platform == "win32":
            ptu_win = process_hook(
                {
                    "hookEventName": "PreToolUse",
                    "conversationId": cid,
                    "workspacePaths": [str(ws)],
                    "cwd": str(ws),
                    "toolCall": {"id": "t_ps1", "name": "run_command", "args": {"CommandLine": "git status"}},
                },
                data_dir=self.data_dir,
            )
            rewritten = ptu_win["overwrite"]["CommandLine"]
            self.assertTrue(rewritten.startswith("& '"))
            self.assertIn("--cmd-b64", rewritten)
            ps_bin = "pwsh" if shutil.which("pwsh") else "powershell"
            ps_res = subprocess.run(
                [ps_bin, "-NoProfile", "-Command", rewritten],
                cwd=str(ROOT_DIR),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=15,
                check=False,
            )
            self.assertEqual(ps_res.returncode, 0, msg=f"PowerShell cli_filter failed: {ps_res.stderr}")
            self.assertNotIn("ParserError", ps_res.stderr)


if __name__ == "__main__":
    unittest.main()

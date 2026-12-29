"""Comprehensive unit & end-to-end integration tests for Billion-Context Studio v3.0."""

from __future__ import annotations

import hashlib
import io
import json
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
        guard.update_settings({"read_preset": "host-45k", "extreme_auto_compress": False})

        # 1. Sensitive .env file is blocked; .env.example is allowed
        self.assertTrue(is_sensitive_file("d:/repo/.env"))
        self.assertFalse(is_sensitive_file("d:/repo/.env.example"))
        env_file = self.tmp_path / ".env"
        env_file.write_text("API_KEY=" + "sk-" + "1234567890abcdefghijklmnop\n", encoding="utf-8")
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
        noisy_log = "\n".join(
            [f"Downloading pkg_{i}... 50% █████" for i in range(100)]
            + [" token=" + "sk-" + "abcdefghijklmnopqrstuvwxyz123456 "]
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
        cur_ver = json.loads((PLUGIN_DIR / "plugin.json").read_text(encoding="utf-8"))["version"]
        self.assertIn(f"V{cur_ver.split('.')[0]} active", res_start["injectSteps"][0]["systemMessage"]["systemMessage"])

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
        demo_sk = self.tmp_path / ".agents" / "skills" / "demo-skill" / "SKILL.md"
        demo_sk.parent.mkdir(parents=True, exist_ok=True)
        demo_sk.write_text("---\nname: demo-skill\ndescription: isolated test skill\n---\n# Demo\n", encoding="utf-8")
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
            for expected in ("batch_search", "read_slices", "run_checks", "ctx_index", "ctx_execute", "ctx_rescue"):
                self.assertIn(expected, tool_names)

            res_read = send(
                {"jsonrpc": "2.0", "id": 4, "method": "resources/read", "params": {"uri": "ui://billion-context/dashboard.html"}}
            )
            self.assertIn("Billion Context Studio", res_read["result"]["contents"][0]["text"])

            ui_call = send(
                {"jsonrpc": "2.0", "id": 5, "method": "tools/call", "params": {"name": "context_estimator_ui", "arguments": {"conversation_id": "conv-mcp-v3"}}}
            )
            self.assertEqual(ui_call["result"]["structuredContent"]["estimator"]["sample_model_display"], "Gemini 4 Carbon 高")

            audit_call = send(
                {"jsonrpc": "2.0", "id": 6, "method": "tools/call", "params": {"name": "app_audit_prefix", "arguments": {"conversation_id": "conv-mcp-v3"}}}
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

    def test_cli_mode_and_prefix_audit(self) -> None:
        store = ACPStore(data_dir=self.data_dir)
        store.register_session(
            conversation_id="conv-cli-1",
            transcript_path=str(self.tx_path),
            artifact_dir=str(self.tmp_path / "conv_h"),
            workspace_paths=[str(self.tmp_path)],
            model_name="gemini-4-carbon-high",
        )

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

        # Turn-0 audit & agentapi probe (isolated workspace skill, no dependency on host-installed skills)
        audit_ws = self.tmp_path / "audit_ws"
        audit_sk = audit_ws / ".agents" / "skills" / "isolated-skill" / "SKILL.md"
        audit_sk.parent.mkdir(parents=True, exist_ok=True)
        audit_sk.write_text("---\nname: isolated-skill\ndescription: isolated test skill\n---\n# Test\n", encoding="utf-8")
        audit = guard.audit_prefix_and_skills(str(audit_ws))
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

        # Per-conversation isolation & recent sessions list check
        self.assertGreaterEqual(len(snap_256.get("recent_sessions", [])), 1)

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

    def test_v34_agy_fast_fusion(self) -> None:
        """Verify v3.4.0 agy-fast fusion: atomic apply_edits, fuzzy/git batch_search, multi-lang outlines,
        enhanced SessionStart 2-level snapshot, and offline bili.py benchmark."""
        from scripts.hook_runner import _scan_workspace_layout

        store = ACPStore(data_dir=self.data_dir)
        guard = store.get_guard()
        ws = Path(self.tmp.name) / "ws_v34"
        (ws / "src" / "core").mkdir(parents=True)
        (ws / "tests").mkdir(parents=True)

        # Create CRLF+BOM file, LF file, Dart file, package.json, and secret .env
        f_crlf = ws / "src" / "core" / "alpha_engine.py"
        f_crlf.write_bytes(b"\xef\xbb\xbfdef greet():\r\n    return 'old_v1'\r\n\r\ndef helper():\r\n    return 1\r\n")
        f_lf = ws / "src" / "core" / "beta_worker.py"
        f_lf.write_text("VALUE = 'old_v1'\nSECOND = 'keep'\n", encoding="utf-8")
        f_dart = ws / "src" / "core" / "widget.dart"
        f_dart.write_text("class HeroCard {\n  Widget buildCard(String id) {\n    return id;\n  }\n}\n", encoding="utf-8")
        (ws / "package.json").write_text(json.dumps({"name": "demo", "scripts": {"dev": "vite", "test": "vitest"}}), encoding="utf-8")
        f_env = ws / ".env"
        f_env.write_text("SECRET=123\n", encoding="utf-8")

        cid = "conv-v34-test"
        store.register_session(cid, cwd=str(ws), workspace_paths=[str(ws)])

        # 1) apply_edits: atomic rollback when 2nd file fails -> 0 files touched!
        bad_res = guard.apply_edits(
            edits=[
                {"path": "src/core/alpha_engine.py", "hunks": [{"target": "old_v1", "replacement": "new_v2"}]},
                {"path": "src/core/beta_worker.py", "hunks": [{"target": "\tVALUE = 'old_v1'", "replacement": "VALUE = 'new_v2'"}]},
            ],
            cwd=str(ws),
            conversation_id=cid,
        )
        self.assertFalse(bad_res["ok"])
        self.assertTrue(bad_res["atomic_rollback"])
        self.assertEqual(bad_res["files_modified"], 0)
        # Indentation mismatch diagnostic present
        self.assertIn("mismatch", bad_res["errors"][0]["error"])
        # File 1 was NOT modified on disk!
        self.assertIn(b"old_v1", f_crlf.read_bytes())

        # 2) apply_edits: blocks secret files and path traversal
        sec_res = guard.apply_edits(
            edits=[{"path": ".env", "hunks": [{"target": "123", "replacement": "456"}]}],
            cwd=str(ws),
        )
        self.assertFalse(sec_res["ok"])
        self.assertIn("Secret Guard", sec_res["errors"][0]["error"])
        esc_res = guard.apply_edits(
            edits=[{"path": "../escape.txt", "hunks": [{"target": "a", "replacement": "b"}]}],
            cwd=str(ws),
        )
        self.assertFalse(esc_res["ok"])
        self.assertIn("escapes workspace", esc_res["errors"][0]["error"])

        # 3) apply_edits: dry_run validates without modifying disk
        dry = guard.apply_edits(
            edits=[
                {"path": "src/core/alpha_engine.py", "hunks": [{"target": "old_v1", "replacement": "new_v2"}]},
                {"path": "src/core/beta_worker.py", "hunks": [{"target": "old_v1", "replacement": "new_v2"}]},
            ],
            cwd=str(ws),
            dry_run=True,
            conversation_id=cid,
        )
        self.assertTrue(dry["ok"])
        self.assertEqual(dry["files_modified"], 0)
        self.assertEqual(dry["files_validated"], 2)
        self.assertIn(b"old_v1", f_crlf.read_bytes())

        # 4) apply_edits: atomic multi-file write preserves CRLF + BOM + runs inline verify + updates Watchdog!
        ok_res = guard.apply_edits(
            edits=[
                {
                    "path": "src/core/alpha_engine.py",
                    "hunks": [
                        {"target": "old_v1", "replacement": "new_v2"},
                        {"target": "return 1", "replacement": "return 42"},
                    ],
                },
                {"path": "src/core/beta_worker.py", "hunks": [{"target": "old_v1", "replacement": "new_v2"}]},
            ],
            cwd=str(ws),
            verify=f'"{sys.executable}" -c "print(\'verify_ok\')"',
            conversation_id=cid,
        )
        self.assertTrue(ok_res["ok"])
        self.assertEqual(ok_res["files_modified"], 2)
        self.assertEqual(ok_res["total_hunks"], 3)
        self.assertTrue(ok_res["verify"]["passed"])
        raw_after = f_crlf.read_bytes()
        self.assertTrue(raw_after.startswith(b"\xef\xbb\xbf"))
        self.assertIn(b"\r\n", raw_after)
        self.assertIn(b"new_v2", raw_after)
        self.assertIn(b"return 42", raw_after)
        # Watchdog lease recorded modified files & PASS test status
        leases = guard.list_watchdog_sessions()
        cur_lease = next((x for x in leases if x["conversation_id"] == cid), None)
        self.assertIsNotNone(cur_lease)
        self.assertEqual(cur_lease["last_test_status"], "PASS")
        self.assertGreaterEqual(len(cur_lease["modified_files"]), 2)

        # 5) batch_search: fuzzy path ranking + unsafe git subcommand blocking
        bs = guard.batch_search(
            queries=[
                {"type": "fuzzy", "pattern": "alpha eng"},
                {"type": "fuzzy", "pattern": "bwrk"},
                {"type": "text", "pattern": "new_v2"},
                {"type": "git", "pattern": "push --force"},
            ],
            cwd=str(ws),
            conversation_id=cid,
        )
        parsed_bs = json.loads(bs["formatted"])
        self.assertEqual(parsed_bs["results"][0]["matches"][0], "src/core/alpha_engine.py")
        self.assertEqual(parsed_bs["results"][1]["matches"][0], "src/core/beta_worker.py")
        self.assertGreaterEqual(parsed_bs["results"][2]["hit_count"], 2)
        self.assertIn("Blocked non-read-only git subcommand", parsed_bs["results"][3]["error"])

        # 6) read_slices multi-language outline (Dart class + Widget method)
        rs = guard.read_slices(outlines=["src/core/widget.dart"], cwd=str(ws), conversation_id=cid)
        self.assertIn("HeroCard", rs)
        self.assertIn("buildCard", rs)

        # 7) Enhanced SessionStart 2-level tree + scripts detection (<=1.5KB)
        snap_str = _scan_workspace_layout([str(ws)], str(ws))
        self.assertIn("src/(core)", snap_str)
        self.assertIn("npm:dev,test", snap_str)
        self.assertLessEqual(len(snap_str.encode("utf-8")), 1500)

        # 8) MCP server exposes apply_edits in canonical sorted order
        from server.mcp_server import TOOLS_SPEC, dispatch_request

        tool_names = [t["name"] for t in TOOLS_SPEC]
        self.assertIn("apply_edits", tool_names)
        self.assertEqual(tool_names, sorted(tool_names))
        mcp_call = dispatch_request(
            store,
            {
                "jsonrpc": "2.0",
                "id": 99,
                "method": "tools/call",
                "params": {
                    "name": "apply_edits",
                    "arguments": {
                        "cwd": str(ws),
                        "dry_run": True,
                        "edits": [{"path": "src/core/beta_worker.py", "target": "keep", "replacement": "kept"}],
                    },
                },
            },
        )
        self.assertFalse(mcp_call["result"]["isError"])
        self.assertTrue(json.loads(mcp_call["result"]["content"][0]["text"])["ok"])

        # 9) Offline bili.py benchmark CLI works cleanly and emits valid JSON
        bm_proc = subprocess.run(
            [sys.executable, str(Path(__file__).resolve().parent.parent / "bili.py"), "--data-dir", str(self.data_dir), "benchmark", "--limit", "5", "--json"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=False,
        )
        self.assertEqual(bm_proc.returncode, 0, bm_proc.stderr)
        bm_data = json.loads(bm_proc.stdout)
        self.assertIn("sessions_analyzed", bm_data)
        self.assertIn("accelerated_group", bm_data)
        self.assertIn("baseline_group", bm_data)

    def test_v35_self_audit_and_github_fusions(self) -> None:
        """Verify v3.5.0 bug fixes & GitHub fusions:
        1) PowerShell-safe `& '...'` cli_filter rewrite + prose `/compact` non-false-positive
        2) PageRank Repo Map (core hub ranked above leaf) via read_slices(repo_map=True) & bili.py map
        3) Atomic WAL Undo (`rollback_id`) preserving exact CRLF+BOM bytes & rejecting double rollback
        4) Compact MCP JSON payload cleaning (strips None & indent bloat) + auto-vault overflow archiving
        """
        from core.smart_compressor import build_pagerank_repo_map
        from scripts.hook_runner import handle_pre_invocation, handle_pre_tool_use
        from server.mcp_server import _compact_json

        store = ACPStore(data_dir=self.data_dir)
        guard = store.get_guard()
        ws = Path(self.tmp.name) / "ws_v35"
        (ws / "pkg").mkdir(parents=True)

        # Build a small import graph where `hub.py` is imported by 3 modules -> must outrank `leaf.py`
        (ws / "pkg" / "hub.py").write_text("class CoreKernel:\n    def run(self) -> int:\n        return 1\n", encoding="utf-8")
        (ws / "pkg" / "svc_a.py").write_text("from pkg.hub import CoreKernel\ndef a(): return CoreKernel().run()\n", encoding="utf-8")
        (ws / "pkg" / "svc_b.py").write_text("import pkg.hub\ndef b(): return 2\n", encoding="utf-8")
        (ws / "pkg" / "svc_c.py").write_text("from pkg.hub import CoreKernel\ndef c(): return 3\n", encoding="utf-8")
        (ws / "pkg" / "leaf.py").write_text("def unused(): return 0\n", encoding="utf-8")

        # 1) PageRank Repo Map ranks `pkg/hub.py` #1 with in_refs == 3
        rmap = build_pagerank_repo_map(ws, max_files=5)
        self.assertEqual(rmap["total_code_files"], 5)
        self.assertEqual(rmap["ranked_files"][0]["path"], "pkg/hub.py")
        self.assertEqual(rmap["ranked_files"][0]["in_refs"], 3)
        rs_map = guard.read_slices(repo_map=True, max_files=5, focus_query="hub", cwd=str(ws))
        self.assertIn("PageRank Repo Map", rs_map)
        self.assertIn("CoreKernel", rs_map)

        # 2) Atomic WAL Undo (`rollback_id`) restores exact CRLF+BOM bytes
        target_f = ws / "pkg" / "crlf_wal.py"
        orig_bytes = b"\xef\xbb\xbfMODE = 'original'\r\nCOUNT = 1\r\n"
        target_f.write_bytes(orig_bytes)
        cid = "conv-v35-wal"
        store.register_session(cid, cwd=str(ws), workspace_paths=[str(ws)])
        edit_res = guard.apply_edits(
            edits=[{"path": "pkg/crlf_wal.py", "target": "original", "replacement": "mutated"}],
            cwd=str(ws),
            conversation_id=cid,
        )
        self.assertTrue(edit_res["ok"])
        wal_id = edit_res.get("rollback_id")
        self.assertTrue(wal_id and wal_id.startswith("wal_"))
        self.assertIn(b"mutated", target_f.read_bytes())

        undo_res = guard.apply_edits(rollback_id=wal_id, conversation_id=cid)
        self.assertTrue(undo_res["ok"])
        self.assertEqual(undo_res["files_restored"], 1)
        self.assertEqual(target_f.read_bytes(), orig_bytes)
        # Second rollback of same WAL must fail cleanly
        undo_again = guard.apply_edits(rollback_id=wal_id, conversation_id=cid)
        self.assertFalse(undo_again["ok"])

        # 3) PreToolUse cli_filter rewrite uses PowerShell `& '...'` on Windows & executes cleanly
        pre_cmd = handle_pre_tool_use(
            store,
            {
                "conversationId": cid,
                "cwd": str(ws),
                "toolCall": {"name": "run_command", "args": {"CommandLine": "pytest -q"}},
            },
        )
        rewritten = (pre_cmd.get("overwrite") or {}).get("CommandLine", "")
        self.assertTrue(rewritten)
        if sys.platform == "win32":
            self.assertTrue(rewritten.startswith("& '"), f"Expected PowerShell call operator: {rewritten}")

        # 4) Prose mentioning `/compact` must NOT purge session dedup cache!
        rep_out = "passed 10 tests with detailed verification output line\n" * 60
        guard.check_and_record_cli_dedup(cid, "pytest", rep_out, 0)
        handle_pre_invocation(
            store,
            {
                "conversationId": cid,
                "cwd": str(ws),
                "lastUserInput": "Please explain how /compact works in this plugin",
                "invocationNum": 1,
            },
        )
        # Dedup entry must STILL exist because user merely mentioned `/compact` in prose!
        self.assertIsNotNone(guard.check_and_record_cli_dedup(cid, "pytest", rep_out, 0))

        # 5) Compact JSON payload cleaner strips None and whitespace bloat
        cleaned = _compact_json({"a": 1, "b": None, "nested": {"ok": True, "empty": None}})
        self.assertEqual(cleaned, '{"a":1,"nested":{"ok":true}}')

        # 6) Overflow auto-vault archiving on huge read_slices output
        big_f = ws / "pkg" / "huge.py"
        big_f.write_text("\n".join(f"VAR_{i} = 'payload_line_{i}_' + 'x'*80" for i in range(250)), encoding="utf-8")
        ov = guard.read_slices(slices=[{"path": "pkg/huge.py", "ranges": [[1, 250]]}], cwd=str(ws), conversation_id=cid)
        self.assertIn("archived in FTS5 vault", ov)
        self.assertLessEqual(len(ov.encode("utf-8")), 8800)

    def test_v36_auto_and_manual_billion_context_compression(self) -> None:
        """Verify v3.6.0 automatic + manual context compression (ranxianglei/billion-context parity):
        1) Zero-LLM 3-stage `auto_compress_sweep` (T1 -> T2 -> T3 + checkpoint)
        2) Automatic `Stop` & `PreInvocation` background folding when `auto_compress=True` (and skip when OFF!)
        3) `100K` small-window budget mode (`target_context_budget=100000`)
        4) Idle threshold `tick_auto_compact()` sealing LSM + checkpoint + dispatching `/compact` + 10m anti-loop cooldown
        5) Manual dashboard `app_manual_compress` & CLI `bili.py compress` / `autocompress`
        """
        from scripts.hook_runner import handle_stop
        from sidecars.watchdog.bridge import handle_action as studio_bridge_action

        store = ACPStore(data_dir=self.data_dir)
        guard = store.get_guard()

        # Build a rich 24-turn transcript (~92K tokens) so 100K small-window mode hits >82% threshold
        art_big = self.tmp_path / "conv_v36"
        tx_big, _ = _write_sample_transcript(art_big, num_turns=24, input_tokens=88000)
        cid = "conv-v36-auto"
        store.register_session(
            conversation_id=cid,
            transcript_path=str(tx_big),
            artifact_dir=str(art_big),
            workspace_paths=[str(self.tmp_path)],
            model_name="gemini-4-neon-high",
        )

        # 1) 100K small-window budget scales logical soft_budget cleanly while preserving 512K physical window
        guard.update_settings({"target_context_budget": 100000, "auto_compress": False, "auto_compact": True, "auto_compact_threshold_pct": 82})
        st_100k = store.get_status(cid, detail="compact")
        self.assertEqual(st_100k["telemetry"]["effective_budget_tokens"], 100000)
        self.assertEqual(st_100k["telemetry"]["window_label"], "100K")
        self.assertEqual(st_100k["telemetry"]["physical_window_tokens"], 512000)

        # When auto_compress is OFF, handle_stop must NOT auto-fold any blocks (manual-only mode respected!)
        handle_stop(store, {"conversationId": cid, "transcriptPath": str(tx_big), "artifactDirectoryPath": str(art_big), "terminationReason": "NO_TOOL_CALL"})
        self.assertEqual(len(store.get_active_blocks(cid, include_workspace_milestones=False)), 0)

        # 2) Turn auto_compress ON -> handle_stop automatically folds older episodes in <20ms with 0 LLM tokens!
        guard.update_settings({"auto_compress": True})
        handle_stop(store, {"conversationId": cid, "transcriptPath": str(tx_big), "artifactDirectoryPath": str(art_big), "terminationReason": "NO_TOOL_CALL"})
        blocks_after_auto = store.get_active_blocks(cid, include_workspace_milestones=False)
        self.assertGreaterEqual(len(blocks_after_auto), 1)

        # 3) tick_auto_compact() seals LSM + checkpoint + dispatches `/compact` on idle session exceeding 82% of 100K budget!
        guard.update_lease(cid, phase="IDLE", detail="idle_ready")
        t_idle = time.time() + 30.0
        dispatched: list[tuple[str, str]] = []
        ac1 = guard.tick_auto_compact(now_ts=t_idle, send_fn=lambda c, msg: (dispatched.append((c, msg)) or True))
        self.assertIn(cid, ac1["compacted"])
        self.assertEqual(dispatched, [(cid, "sealed")])
        self.assertTrue((art_big / "acp_handoff.md").exists())

        # Anti-loop 10-minute cooldown prevents a second /compact immediately firing
        dispatched.clear()
        ac2 = guard.tick_auto_compact(now_ts=t_idle + 60.0, send_fn=lambda c, msg: (dispatched.append((c, msg)) or True))
        self.assertEqual(ac2["compacted"], [])
        self.assertEqual(dispatched, [])

        # 4) Manual 1-click compression via Sidecar bridge (`app_manual_compress`) works alongside auto mode
        man_snap = studio_bridge_action(store, "app_manual_compress", {"conversation_id": cid, "trigger_compact": False})
        self.assertIn("action_result", man_snap)
        self.assertIsNotNone(man_snap["action_result"].get("checkpoint_id"))

        # 5) CLI `bili.py autocompress` & `bili.py compress` work cleanly
        buf_ac = io.StringIO()
        with redirect_stdout(buf_ac):
            rc1 = bili.main(["--data-dir", str(self.data_dir), "autocompress", "on", "--threshold", "75", "--budget", "100k"])
        self.assertEqual(rc1, 0)
        self.assertIn("threshold=75%", buf_ac.getvalue())
        self.assertIn("budget=100K", buf_ac.getvalue())

        buf_cm = io.StringIO()
        with redirect_stdout(buf_cm):
            rc2 = bili.main(["--data-dir", str(self.data_dir), "compress", "--cid", cid])
        self.assertEqual(rc2, 0)
        self.assertIn("Manual Compress", buf_cm.getvalue())

    def test_v37_realtime_auto_compress_and_orchestrator_keepalive(self) -> None:
        """Verify all v3.7.0 real-world user bug fixes:
        1) `auto_compress_sweep()` reports accurate `total_raw_tokens_folded` + rich extractive conclusions/decisions
        2) Universal Base64 CLI filter wraps PowerShell pipelines (`|`, `;`, `python -c`) & compresses noisy output live
        3) Ranged `read_file` duplicate-read dedup & 100K pressure-adaptive read tightening
        4) Bulletproof post-`/compact` lossless rehydration (survives <60K compactions AND API EOF retries!)
        5) Orchestrator mode (`4n` review/planner 60m + `4h` executor 5m) keeps alive by `4n` (60m), NOT `4h` (5m)
        6) Subagent transcripts skipped by keepalive/compact + poisoned `model_cache_ttl` rows auto-healed
        """
        from core.guard_engine import GuardEngine, is_safe_filterable_command, is_subagent_transcript, normalize_model_ttl_key
        from scripts.hook_runner import handle_pre_invocation, handle_pre_tool_use

        store = ACPStore(data_dir=self.data_dir)
        guard = store.get_guard()

        # 1) Model TTL normalization handles `-xhigh` and `-tiered` suffixes cleanly
        self.assertEqual(normalize_model_ttl_key("gemini-4-neon-xhigh"), "gemini-4-neon")
        self.assertEqual(normalize_model_ttl_key("gemini-4-hydrogen-tiered-high"), "gemini-4-hydrogen")
        self.assertEqual(normalize_model_ttl_key("claude-opus-5-5-medium"), "claude-opus-5-5")

        # 2) Poisoned `model_cache_ttl` rows (split `-xhigh` + impossible 198s cold gap) auto-heal cleanly on startup
        with store._connect() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO model_cache_ttl VALUES ('gemini-4-neon', 742, 681.0, 198.0, 217, 3, '2026-11-30T00:00:00Z')"
            )
            conn.execute(
                "INSERT OR REPLACE INTO model_cache_ttl VALUES ('gemini-4-neon-xhigh', 3600, 3440.0, 0.0, 43, 0, '2026-12-08T00:00:00Z')"
            )
            conn.execute(
                "INSERT OR REPLACE INTO model_cache_ttl VALUES ('gemini-4-hydrogen-tiered', 300, 136.0, 0.0, 4, 0, '2026-12-08T00:00:00Z')"
            )
        GuardEngine(store)
        healed = guard.get_all_learned_model_ttls()
        self.assertIn("gemini-4-neon", healed)
        self.assertNotIn("gemini-4-neon-xhigh", healed)
        self.assertNotIn("gemini-4-hydrogen-tiered", healed)
        self.assertEqual(healed["gemini-4-neon"]["learned_ttl_sec"], 3600)
        self.assertEqual(healed["gemini-4-neon"]["min_cold_gap_sec"], 0.0)
        self.assertGreaterEqual(healed["gemini-4-neon"]["max_warm_gap_sec"], 3440.0)

        # 3) Universal Base64 CLI filter accepts pipelines/compound commands & rejects interactive/daemon commands
        self.assertTrue(is_safe_filterable_command('python -c "print(123)" | Select-Object -First 5'))
        self.assertTrue(is_safe_filterable_command("git diff HEAD~1; git status"))
        self.assertFalse(is_safe_filterable_command("vim foo.py"))
        self.assertFalse(is_safe_filterable_command("npm run dev"))
        self.assertFalse(is_safe_filterable_command("python"))
        self.assertFalse(is_safe_filterable_command("python bili.py status"))

        # End-to-end execution of cli_filter.py --cmd-b64 compressing >10KB noisy stdout and archiving to FTS5 vault
        import base64

        py_prefix = f"& '{sys.executable}'" if sys.platform == "win32" else f'"{sys.executable}"'
        noisy_py = f'{py_prefix} -c "for i in range(400): print(f\'INFO step {{i}} processing item payload_abc_1234567890\')"'
        b64_cmd = base64.b64encode(noisy_py.encode("utf-8")).decode("ascii")
        cli_proc = subprocess.run(
            [
                sys.executable,
                str(PLUGIN_DIR / "scripts" / "cli_filter.py"),
                "--cid",
                "conv-v37-cli",
                "--data-dir",
                str(self.data_dir),
                "--max-bytes",
                "4096",
                "--cmd-b64",
                b64_cmd,
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=False,
        )
        self.assertEqual(cli_proc.returncode, 0, cli_proc.stdout + "\n" + cli_proc.stderr)
        self.assertIn("archived full", cli_proc.stdout)
        self.assertLessEqual(len(cli_proc.stdout.encode("utf-8")), 4600)
        sav = guard.get_savings_summary("conv-v37-cli")
        self.assertGreater(sav["session_guard_saved_tokens"], 2000)

        # 4) Ranged `read_file` duplicate-read dedup & 100K pressure-adaptive skeleton guard
        big_src = self.tmp_path / "big_module.py"
        big_src.write_text(
            "\n".join(f"def fn_{i}(x: int) -> int:\n    return x + {i}  # padding_line_content_1234567890" for i in range(320)) + "\n",
            encoding="utf-8",
        )
        guard.update_settings({"read_preset": "host-45k", "extreme_auto_compress": False, "dedup_reads": True, "auto_compress": True, "target_context_budget": 0})
        r_first = guard.evaluate_pre_read("conv-v37-cli", {"Path": str(big_src), "StartLine": 1, "EndLine": 180})
        self.assertEqual(r_first["decision"], "allow")
        r_dup = guard.evaluate_pre_read("conv-v37-cli", {"Path": str(big_src), "StartLine": 1, "EndLine": 180})
        self.assertEqual(r_dup["decision"], "deny")
        self.assertIn("Duplicate-Read Guard", r_dup["reason"])
        r_force = guard.evaluate_pre_read("conv-v37-cli", {"Path": str(big_src), "StartLine": 1, "EndLine": 180})
        self.assertEqual(r_force["decision"], "allow")

        # 100K small-window mode intercepts huge >350-line blind slice on 1st strike with AST skeleton
        guard.update_settings({"target_context_budget": 100000})
        r_100k = guard.evaluate_pre_read("conv-v37-cli", {"Path": str(big_src), "StartLine": 1, "EndLine": 500})
        self.assertEqual(r_100k["decision"], "deny")
        self.assertIn("Adaptive Auto-Compress Guard", r_100k["reason"])
        self.assertIn("def fn_0", r_100k["reason"])
        guard.update_settings({"target_context_budget": 0})

        # 5) Bulletproof Post-/compact Lossless Rehydration (at <60K tokens AND surviving API EOF retry!)
        art_cmp = self.tmp_path / "conv_v37_rehyd"
        tx_rehyd = art_cmp / ".system_generated" / "logs" / "transcript.jsonl"
        tx_rehyd.parent.mkdir(parents=True, exist_ok=True)
        rehyd_steps = [
            {"step_index": 0, "type": "USER_INPUT", "content": "<USER_REQUEST>\n实现支付幂等锁并修复并发bug\n</USER_REQUEST>", "created_at": "2026-12-09T08:00:00Z"},
            {
                "step_index": 1,
                "type": "PLANNER_RESPONSE",
                "model": "gemini-4-neon-high",
                "input_tokens": 18000,
                "cache_read_tokens": 24000,
                "output_tokens": 600,
                "content": "已修复 payment_lock.py 并发竞态根因，改为 Redis SETNX 幂等锁，12/12 测试全部通过。",
                "tool_calls": [{"name": "edit_file", "args": {"Path": "src/payment_lock.py"}}],
                "created_at": "2026-12-09T08:01:00Z",
            },
            {"step_index": 2, "type": "GENERIC", "content": "Ran 12 tests in 0.8s\nOK\n" + ("log " * 800), "created_at": "2026-12-09T08:01:05Z"},
            {"step_index": 3, "type": "CHECKPOINT", "input_tokens": 2000, "cache_read_tokens": 40000, "output_tokens": 1200, "content": "# Summary", "created_at": "2026-12-09T08:02:00Z"},
            {"step_index": 4, "type": "USER_INPUT", "content": "<USER_REQUEST>\n继续完善退款接口\n</USER_REQUEST>", "created_at": "2026-12-09T08:03:00Z"},
            {"step_index": 5, "type": "ERROR_MESSAGE", "error": "EOF", "content": "", "created_at": "2026-12-09T08:03:05Z"},
        ]
        tx_rehyd.write_text("\n".join(json.dumps(x, ensure_ascii=False) for x in rehyd_steps) + "\n", encoding="utf-8")
        cid_rh = "conv-v37-rehyd"
        store.register_session(cid_rh, transcript_path=str(tx_rehyd), artifact_dir=str(art_cmp), workspace_paths=[str(self.tmp_path)], model_name="gemini-4-neon-high")
        store.pin(title="Payment Idempotency", content="All payment writes must hold Redis SETNX lock.", conversation_id=cid_rh, scope="workspace")

        # Attempt 1 fires (suppose API fails with EOF so host drops injected step)
        pre1 = handle_pre_invocation(
            store,
            {
                "conversationId": cid_rh,
                "transcriptPath": str(tx_rehyd),
                "artifactDirectoryPath": str(art_cmp),
                "workspacePaths": [str(self.tmp_path)],
                "modelName": "gemini-4-neon-high",
                "lastUserInput": "继续完善退款接口",
                "invocationNum": 0,
            },
        )
        sys_texts_1 = [s["systemMessage"]["systemMessage"] for s in pre1.get("injectSteps", []) if s.get("systemMessage", {}).get("systemMessage")]
        ui_texts_1 = [s["systemMessage"].get("metadata", {}).get("user_markdown", "") for s in pre1.get("injectSteps", [])]
        self.assertTrue(any("<acp-memory-rehydration" in t and "Payment Idempotency" in t for t in sys_texts_1))
        self.assertTrue(any("无损记忆已自动回注" in u for u in ui_texts_1))

        # Attempt 2 retries after EOF (transcript STILL has no committed rehydration after CHECKPOINT step 3) -> MUST RE-INJECT!
        pre2 = handle_pre_invocation(
            store,
            {
                "conversationId": cid_rh,
                "transcriptPath": str(tx_rehyd),
                "artifactDirectoryPath": str(art_cmp),
                "workspacePaths": [str(self.tmp_path)],
                "modelName": "gemini-4-neon-high",
                "lastUserInput": "继续完善退款接口",
                "invocationNum": 0,
            },
        )
        sys_texts_2 = [s["systemMessage"]["systemMessage"] for s in pre2.get("injectSteps", []) if s.get("systemMessage", {}).get("systemMessage")]
        self.assertTrue(any("<acp-memory-rehydration" in t for t in sys_texts_2))

        # Once committed into transcript after CHECKPOINT -> stops re-injecting!
        rehyd_steps.append({"step_index": 6, "type": "SYSTEM_MESSAGE", "content": sys_texts_2[0], "created_at": "2026-12-09T08:03:10Z"})
        tx_rehyd.write_text("\n".join(json.dumps(x, ensure_ascii=False) for x in rehyd_steps) + "\n", encoding="utf-8")
        pre3 = handle_pre_invocation(
            store,
            {
                "conversationId": cid_rh,
                "transcriptPath": str(tx_rehyd),
                "artifactDirectoryPath": str(art_cmp),
                "workspacePaths": [str(self.tmp_path)],
                "modelName": "gemini-4-neon-high",
                "lastUserInput": "继续完善退款接口",
                "invocationNum": 0,
            },
        )
        sys_texts_3 = [s["systemMessage"]["systemMessage"] for s in pre3.get("injectSteps", []) if s.get("systemMessage", {}).get("systemMessage")]
        self.assertFalse(any("<acp-memory-rehydration" in t for t in sys_texts_3))

        # Also verify `auto_compress_sweep` reports REAL non-zero `total_raw_tokens_folded` + rich decisions
        art_sw = self.tmp_path / "conv_v37_sw"
        tx_sw, _ = _write_sample_transcript(art_sw, num_turns=12, input_tokens=90000)
        store.register_session("conv-v37-sw", transcript_path=str(tx_sw), artifact_dir=str(art_sw), model_name="gemini-4-neon-high")
        sw_res = store.auto_compress_sweep("conv-v37-sw", max_folds=4, create_checkpoint=False)
        self.assertEqual(sw_res["status"], "COMPRESSED")
        self.assertGreater(sw_res["total_raw_tokens_folded"], 1000)

        # 6) Orchestrator Mode (`4n` Planner/Reviewer 60m + `4h` Executor 5m) Keepalive Fix!
        base_t = time.time()
        art_orch = self.tmp_path / "conv_v37_orch"
        tx_orch = art_orch / ".system_generated" / "logs" / "transcript.jsonl"
        tx_orch.parent.mkdir(parents=True, exist_ok=True)
        orch_steps = [
            {"step_index": 0, "type": "USER_INPUT", "content": "<USER_REQUEST>\n重构权限模块\n</USER_REQUEST>", "created_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(base_t - 600))},
            {"step_index": 1, "type": "PLANNER_RESPONSE", "model": "gemini-4-neon-xhigh", "input_tokens": 5000, "cache_read_tokens": 80000, "output_tokens": 400, "content": "规划方案", "created_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(base_t - 320))},
            {"step_index": 2, "type": "PLANNER_RESPONSE", "model": "gemini-4-hydrogen-tiered-high", "input_tokens": 2000, "cache_read_tokens": 84000, "output_tokens": 300, "content": "执行编辑 1", "created_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(base_t - 290))},
            {"step_index": 3, "type": "PLANNER_RESPONSE", "model": "gemini-4-neon-xhigh", "input_tokens": 1500, "cache_read_tokens": 86000, "output_tokens": 250, "content": "审查通过", "created_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(base_t - 270))},
            {"step_index": 4, "type": "PLANNER_RESPONSE", "model": "gemini-4-hydrogen-tiered-high", "input_tokens": 1200, "cache_read_tokens": 87000, "output_tokens": 200, "content": "执行收尾", "created_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(base_t - 260))},
        ]
        tx_orch.write_text("\n".join(json.dumps(x, ensure_ascii=False) for x in orch_steps) + "\n", encoding="utf-8")
        cid_orch = "conv-v37-orch"
        store.register_session(cid_orch, transcript_path=str(tx_orch), artifact_dir=str(art_orch))
        guard.update_lease(cid_orch, phase="IDLE", detail="stopped:NO_TOOL_CALL")
        guard.set_session_keepalive_mode(cid_orch, "auto")
        guard.update_settings({"keepalive_orchestrator_target": "planner"})

        snap_orch = store.get_estimator_snapshot(cid_orch)
        self.assertIn("Orchestrator", snap_orch["estimator"]["sample_model_display"])
        self.assertTrue(snap_orch["kv_cache"]["orchestrator"]["is_orchestrator"])
        self.assertEqual(snap_orch["kv_cache"]["model_ttl_key"], "gemini-4-neon")
        self.assertEqual(snap_orch["kv_cache"]["effective_ttl_sec"], 3600)

        # At `base_t` (~4m20s idle: 4h only has 40s left, but 4n has ~55m30s left!) -> MUST NOT fire ping!
        pings_orch: list[str] = []
        r_early = guard.tick_auto_keepalive(cid_orch, send_fn=lambda c, _m: (pings_orch.append(c) or True), now_ts=base_t)
        self.assertEqual(r_early["pinged"], [])

        # At `base_t + 3200` (~57m50s after 4n's last call: 4n has ~130s left, inside lead window!) -> MUST fire ping!
        r_due = guard.tick_auto_keepalive(cid_orch, send_fn=lambda c, _m: (pings_orch.append(c) or True), now_ts=base_t + 3200)
        self.assertEqual(r_due["pinged"], [cid_orch])

        # 7) Subagent session (no USER_INPUT, starts with SYSTEM_MESSAGE sender=...) MUST be skipped by keepalive!
        art_sub = self.tmp_path / "conv_v37_sub"
        tx_sub = art_sub / ".system_generated" / "logs" / "transcript.jsonl"
        tx_sub.parent.mkdir(parents=True, exist_ok=True)
        sub_steps = [
            {"step_index": 0, "type": "SYSTEM_MESSAGE", "content": "<SYSTEM_MESSAGE>\n[Message] timestamp=2026-12-09T08:00:00Z sender=parent-cid\n</SYSTEM_MESSAGE>"},
            {"step_index": 1, "type": "PLANNER_RESPONSE", "model": "gemini-4-hydrogen-tiered-high", "input_tokens": 5500, "cache_read_tokens": 0, "output_tokens": 120, "content": "Done", "created_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(base_t - 255))},
        ]
        tx_sub.write_text("\n".join(json.dumps(x) for x in sub_steps) + "\n", encoding="utf-8")
        self.assertTrue(is_subagent_transcript(sub_steps))
        store.register_session("conv-v37-sub", transcript_path=str(tx_sub), artifact_dir=str(art_sub))
        guard.update_lease("conv-v37-sub", phase="IDLE", detail="stopped:NO_TOOL_CALL")
        guard.set_session_keepalive_mode("conv-v37-sub", "auto")
        r_sub = guard.tick_auto_keepalive("conv-v37-sub", send_fn=lambda c, _m: True, now_ts=base_t)
        self.assertEqual(r_sub["pinged"], [])

    def test_v38_manual_compress_checkpoint_and_auto_slash_compact(self) -> None:
        """Verify v3.8.1 one-click manual compress workflow:
        1) `app_manual_compress` (Sidecar bridge & MCP server) ALWAYS guarantees a fresh continuation
           checkpoint (`checkpoint_id`, `acp_handoff.md`, `checkpoint_created=True`, `compact_command='/compact'`),
           even on back-to-back NOOP sweeps, and invokes composer `/compact ` dispatcher when `dispatch_compact=True`.
        2) `core/composer_dispatch.py` passes Win32 64-bit `INPUT` struct alignment (40 bytes), strict
           `is_antigravity_window` safety checks, and `BILLION_CONTEXT_NO_GUI_SEND=1` test/headless guard.
        3) `dashboard.html` passes `dispatch_compact: true` to backend and does NOT call broken
           `window.sidecar.agent.sendMessage("/compact")` (which wakes the model as `<SYSTEM_MESSAGE>`).
        4) `sidecar.json` omits restrictive `allows_user_interactions: false` and `cli_filter.py` strips CLIXML.
        """
        import ctypes
        import os
        from core import composer_dispatch as cd
        from server.mcp_server import dispatch_request
        from sidecars.watchdog.bridge import handle_action as studio_bridge_action

        store = ACPStore(data_dir=self.data_dir)
        art_dir = self.tmp_path / "conv_v38"
        tx, _ = _write_sample_transcript(art_dir, num_turns=10, input_tokens=45000)
        cid = "conv-v38-manual"
        store.register_session(
            conversation_id=cid,
            transcript_path=str(tx),
            artifact_dir=str(art_dir),
            workspace_paths=[str(self.tmp_path)],
            model_name="gemini-4-neon-xhigh",
        )

        # 1) First call via Sidecar bridge with mocked dispatch_fn folds + creates checkpoint + dispatches `/compact `
        sent_cmds: list[str] = []

        def _fake_dispatch(cmd: str) -> dict:
            sent_cmds.append(cmd)
            return {"dispatched": True, "method": "mock_composer", "command": cmd.strip()}

        snap1 = studio_bridge_action(
            store,
            "app_manual_compress",
            {"conversation_id": cid, "dispatch_compact": True},
            dispatch_fn=_fake_dispatch,
        )
        ar1 = snap1["action_result"]
        self.assertTrue(ar1.get("checkpoint_created"))
        self.assertTrue(str(ar1.get("checkpoint_id") or "").startswith("cp"))
        self.assertEqual(ar1.get("compact_command"), "/compact")
        self.assertTrue(ar1.get("rehydration_ready"))
        self.assertTrue((art_dir / "acp_handoff.md").exists())
        self.assertEqual(sent_cmds, ["/compact"])
        self.assertTrue(ar1["compact_dispatch"]["dispatched"])

        # 2) Back-to-back second call (even if NOOP on folds) via MCP server MUST STILL create a fresh checkpoint!
        mcp_resp = dispatch_request(
            store,
            {
                "jsonrpc": "2.0",
                "id": 99,
                "method": "tools/call",
                "params": {"name": "app_manual_compress", "arguments": {"conversation_id": cid, "dispatch_compact": False}},
            },
        )
        self.assertIsNotNone(mcp_resp)
        ar2 = mcp_resp["result"]["structuredContent"]["action_result"]
        self.assertTrue(ar2.get("checkpoint_created"))
        self.assertTrue(str(ar2.get("checkpoint_id") or "").startswith("cp"))
        self.assertNotEqual(ar2["checkpoint_id"], ar1["checkpoint_id"])
        self.assertEqual(ar2.get("compact_command"), "/compact")
        self.assertFalse(ar2["compact_dispatch"]["dispatched"])

        # 3) composer_dispatch safety checks & Win32 INPUT struct alignment
        self.assertTrue(cd.is_antigravity_window(r"C:\Users\Admin\AppData\Local\Programs\antigravity\Antigravity.exe", "d:\\antigra"))
        self.assertTrue(cd.is_antigravity_window("", "Antigravity - Workspace"))
        self.assertFalse(cd.is_antigravity_window(r"C:\Windows\notepad.exe", "Untitled - Notepad"))
        self.assertFalse(cd.is_antigravity_window("", ""))
        if sys.platform == "win32":
            expected_sz = 40 if ctypes.sizeof(ctypes.c_void_p) == 8 else 28
            self.assertEqual(ctypes.sizeof(cd._INPUT), expected_sz)
        prev_env = os.environ.get("BILLION_CONTEXT_NO_GUI_SEND")
        try:
            os.environ["BILLION_CONTEXT_NO_GUI_SEND"] = "1"
            res_dis = cd.dispatch_composer_compact("/compact")
            self.assertFalse(res_dis["dispatched"])
            self.assertEqual(res_dis["method"], "disabled_env")
        finally:
            if prev_env is None:
                os.environ.pop("BILLION_CONTEXT_NO_GUI_SEND", None)
            else:
                os.environ["BILLION_CONTEXT_NO_GUI_SEND"] = prev_env

        # 4) Dashboard UI contract: uses backend `dispatch_compact: true`, never broken `sendMessage("/compact")`
        html_ui = (PLUGIN_DIR / "ui" / "dashboard.html").read_text(encoding="utf-8")
        cur_ver = json.loads((PLUGIN_DIR / "plugin.json").read_text(encoding="utf-8"))["version"]
        self.assertIn(f"V{cur_ver.split('.')[0]}", html_ui)
        self.assertIn("dispatch_compact: true", html_ui)
        self.assertNotIn("window.sidecar.agent.sendMessage", html_ui)
        self.assertIn("manualCompressInFlight", html_ui)
        self.assertIn('id="lblManualCompress"', html_ui)

        # 5) sidecar.json is valid JSON without `allows_user_interactions: false`
        sc_cfg = json.loads((PLUGIN_DIR / "sidecars" / "watchdog" / "sidecar.json").read_text(encoding="utf-8"))
        self.assertTrue(sc_cfg.get("has_web_ui"))
        self.assertNotIn("agent_permissions", sc_cfg)

        # 6) cli_filter.py suppresses PowerShell CLIXML progress noise cleanly
        import base64

        py_prefix = f"& '{sys.executable}'" if sys.platform == "win32" else f'"{sys.executable}"'
        echo_cmd = f'{py_prefix} -c "print(\'clean_v38_ok\')"'
        proc = subprocess.run(
            [
                sys.executable,
                str(PLUGIN_DIR / "scripts" / "cli_filter.py"),
                "--cid",
                cid,
                "--data-dir",
                str(self.data_dir),
                "--cmd-b64",
                base64.b64encode(echo_cmd.encode("utf-8")).decode("ascii"),
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + "\n" + proc.stderr)
        self.assertIn("clean_v38_ok", proc.stdout)
        self.assertNotIn("#< CLIXML", proc.stdout)

    def test_v39_full_agy_fast_port(self) -> None:
        """Exhaustive end-to-end verification of 100% ported INK-Q/agy-fast v0.3.5 features in Billion-Context v3.9.0."""
        import base64
        import os
        from core.agy_benchmark import evaluate_actionable_diagnostics, stream_analyze_transcript
        from core.agy_cli import run_agy_fast_cli
        from core.agy_compat import (
            infer_cwd_from_all_absolute_tool_args,
            resolve_host_compat,
            sanitize_schema_to_minimal_subset,
        )
        from core.agy_fast import run_apply_edits, run_batch_search, run_checks_fast, run_quick_outline, run_read_slices
        from core.agy_snapshot import build_workspace_snapshot, detect_oversized_workspace_rule_files
        from core.agy_utils import describe_fatal_exit_code, hydrate_error_context, write_spill_file

        store = ACPStore(data_dir=self.data_dir)
        guard = store.get_guard()
        ws = Path(self.tmp.name) / "ws_v39"
        (ws / "src").mkdir(parents=True)
        (ws / "tests").mkdir(parents=True)

        # Multi-language corpus
        py_src = ws / "src" / "service.py"
        py_src.write_text(
            "from dataclasses import dataclass\n"
            "from .helper import calc_total\n\n"
            "@dataclass\n"
            "class OrderItem:\n"
            "    sku: str\n\n"
            "class OrderService:\n"
            "    def process(self, x: int) -> int:\n"
            "        return calc_total(x)\n\n"
            "@app.get('/orders')\n"
            "def list_orders():\n"
            "    return []\n",
            encoding="utf-8",
        )
        py_helper = ws / "src" / "helper.py"
        py_helper.write_text("def calc_total(n: int) -> int:\n    return n * 2\n", encoding="utf-8")
        py_test = ws / "tests" / "test_service.py"
        py_test.write_text("from src.service import OrderService\ndef test_ok():\n    assert OrderService().process(2) == 4\n", encoding="utf-8")

        ts_src = ws / "src" / "routes.ts"
        ts_src.write_text(
            "export interface User { id: string }\n"
            "export function greetUser(u: User) {\n  return u.id;\n}\n"
            "app.post('/users', (req, res) => {\n  return res.send('ok');\n});\n"
            "describe('users', () => {\n  it('works', () => {});\n});\n",
            encoding="utf-8",
        )
        vue_src = ws / "src" / "Card.vue"
        vue_src.write_text(
            "<template><div>Hi</div></template>\n"
            "<script setup lang='ts'>\nfunction onClick() {\n  return 1;\n}\n</script>\n"
            "<style scoped>\n.card { color: red; }\n</style>\n",
            encoding="utf-8",
        )
        gd_src = ws / "src" / "player.gd"
        gd_src.write_text("class_name Player\nsignal died\nfunc move_step(dt):\n\tpass\n", encoding="utf-8")
        rs_src = ws / "src" / "lib.rs"
        rs_src.write_text("pub struct Engine {}\nimpl Engine {\n    pub fn boot(&self) -> bool {\n        true\n    }\n}\n", encoding="utf-8")
        go_src = ws / "src" / "main.go"
        go_src.write_text("package main\ntype Server struct{}\nfunc (s *Server) Start() {}\n", encoding="utf-8")
        sql_src = ws / "src" / "schema.sql"
        sql_src.write_text("CREATE TABLE users (id INT PRIMARY KEY);\n", encoding="utf-8")
        df_src = ws / "Dockerfile"
        df_src.write_text("FROM python:3.12-slim AS builder\nEXPOSE 8080\n", encoding="utf-8")
        tf_src = ws / "src" / "infra.tf"
        tf_src.write_text('resource "aws_s3_bucket" "logs" {\n  bucket = "demo"\n}\n', encoding="utf-8")
        # Default noise files + UTF-16 LE + GB18030
        (ws / "package-lock.json").write_text('{"calc_total": "lock_noise"}\n', encoding="utf-8")
        (ws / "bundle.min.js").write_text("function calc_total(){return 1}\n", encoding="utf-8")
        utf16_f = ws / "src" / "utf16_mod.py"
        utf16_f.write_bytes(b"\xff\xfe" + "def utf16_fn():\n    return 7\n".encode("utf-16-le"))
        gbk_f = ws / "src" / "gbk_mod.py"
        gbk_f.write_bytes("# 中文注释\ndef gbk_fn():\n    return 9\n".encode("gb18030"))

        # 1) quick_outline (18+ languages, skeleton mode, UTF-16 & GB18030 read-only)
        qo = run_quick_outline(
            paths=["src/service.py", "src/routes.ts", "src/Card.vue", "src/player.gd", "src/lib.rs", "src/main.go", "src/schema.sql", "Dockerfile", "src/infra.tf", "src/utf16_mod.py", "src/gbk_mod.py"],
            cwd=str(ws),
        )
        self.assertFalse(qo["is_error"], qo["text"])
        for expected_tok in ("@dataclass", "[GET /orders]", "POST /users", "onClick", "Player", "Engine", "Server.Start", "users", "builder", "aws_s3_bucket.logs", "utf16_fn", "gbk_fn", "gb18030"):
            self.assertIn(expected_tok, qo["text"])

        sk = run_quick_outline(paths="src/service.py", mode="skeleton", cwd=str(ws))
        self.assertFalse(sk["is_error"])
        self.assertIn("## Skeleton: src/service.py", sk["text"])
        self.assertIn("def process", sk["text"])

        # 2) read_slices: direct symbol bodies (`path::Cls.method`, `path#sym`) + `lineRanges`
        rs = run_read_slices(
            symbols=["src/service.py::OrderService.process", "src/lib.rs#Engine.boot"],
            line_ranges="src/helper.py:1-2",
            cwd=str(ws),
        )
        self.assertFalse(rs["is_error"], rs["text"])
        self.assertIn("return calc_total(x)", rs["text"])
        self.assertIn("pub fn boot", rs["text"])
        self.assertIn("return n * 2", rs["text"])

        # 3) batch_search: symbol (def-first), related (imports/imported_by/tests), enclosing, multiline, noise skip, 16 git allowlist
        bs = run_batch_search(
            queries=[
                {"type": "symbol", "pattern": "calc_total"},
                {"type": "related", "pattern": "src/service.py"},
                {"type": "text", "pattern": "calc_total", "enclosing": True},
                {"type": "glob", "pattern": "*.py|*.rs", "sortBy": "mtime"},
                {"type": "text", "pattern": "calc_total", "outputMode": "files_with_matches"},
                {"type": "text", "pattern": "calc_total", "glob": "*.min.js"},
                {"type": "git", "pattern": "tag v9.9.9"},
            ],
            cwd=str(ws),
            env={**os.environ, "AGY_FAST_SEARCH_ENGINE": "python"},
        )
        self.assertFalse(bs["is_error"])
        res_list = bs["results"]
        # Symbol: definition comes first and skips package-lock.json / bundle.min.js by default
        self.assertTrue(res_list[0]["matches"][0].startswith("[definitions]"))
        self.assertNotIn("package-lock.json", "\n".join(res_list[0]["matches"]))
        # Related: finds src/helper.py import and tests/test_service.py test
        self.assertIn("src/helper.py", res_list[1]["imports"])
        self.assertIn("tests/test_service.py", res_list[1]["tests"])
        # Enclosing: expands enclosing function/method block
        self.assertIn("[method process", "\n".join(res_list[2]["matches"]))
        # Forgiving glob `|`
        self.assertTrue(any(p.endswith(".rs") for p in res_list[3]["matches"]))
        # Default noise excluded unless targeted via explicit glob
        self.assertNotIn("bundle.min.js", res_list[4]["matches"])
        self.assertTrue(any("bundle.min.js" in m for m in res_list[5]["matches"]))
        # Mutating git tag blocked
        self.assertIn("Blocked", res_list[6]["error"])

        # 4) apply_edits: JSON string compat, create+WAL undo, drift <=50 auto-recovery, bestEffort + diff + tab diag, non-UTF-8 reject, verify hydration
        drift_f = ws / "src" / "drift.py"
        drift_f.write_text("\n".join([f"# pad {i}" for i in range(1, 25)] + ["TARGET_VAL = 1", "OTHER = 2"]) + "\n", encoding="utf-8")
        ae_create = guard.apply_edits(
            edits=json.dumps([
                {"path": "src/new_created.py", "create": "CREATED = True\n"},
                {"path": "src/drift.py", "hunks": [{"oldText": "TARGET_VAL = 1", "newText": "TARGET_VAL = 99", "startLine": 1, "endLine": 5}]},
            ]),
            cwd=str(ws),
            diff=True,
            conversation_id="conv-v39",
        )
        self.assertTrue(ae_create["ok"], ae_create)
        self.assertTrue((ws / "src" / "new_created.py").exists())
        self.assertIn("auto-shifted", str(ae_create["files"]))
        self.assertIn("-TARGET_VAL = 1", ae_create.get("diff", ""))
        self.assertIn("rollback_id", ae_create)
        # WAL rollback deletes newly created file and restores drift.py!
        rb = guard.rollback_apply_edits(wal_id=ae_create["rollback_id"], conversation_id="conv-v39")
        self.assertTrue(rb["ok"])
        self.assertFalse((ws / "src" / "new_created.py").exists())
        self.assertIn("TARGET_VAL = 1", drift_f.read_text(encoding="utf-8"))

        # bestEffort partial commit + non-UTF-8 reject + .git reject
        ae_be = run_apply_edits(
            edits=[
                {"path": "src/helper.py", "hunks": [{"target": "return n * 2", "replacement": "return n * 3"}]},
                {"path": "src/gbk_mod.py", "hunks": [{"target": "return 9", "replacement": "return 10"}]},
                {"path": ".git/config", "create": "bad"},
            ],
            cwd=str(ws),
            best_effort=True,
        )
        self.assertTrue(ae_be["partial"])
        self.assertEqual(ae_be["files_modified"], 1)
        self.assertIn("return n * 3", py_helper.read_text(encoding="utf-8"))
        self.assertTrue(any("not valid UTF-8" in e["error"] for e in ae_be["errors"]))
        self.assertTrue(any(".git" in e["error"] for e in ae_be["errors"]))

        # 5) run_checks: failFast, compact pass + exit-0 signal, error hydration, fatal exit codes, spill-on-overflow
        bad_py = ws / "src" / "broken.py"
        bad_py.write_text("x = 1\ny = 2\nraise RuntimeError('boom_v39')\n", encoding="utf-8")
        rc_ff = run_checks_fast(
            commands=[
                json.dumps({"name": "fail-first", "command": f'"{sys.executable}" "{bad_py}"'}),
                {"name": "should-skip", "command": f'"{sys.executable}" -c "print(999)"'},
            ],
            cwd=str(ws),
            concurrency=1,
            fail_fast=True,
        )
        self.assertFalse(rc_ff["all_passed"])
        self.assertIn("skipped by failFast", rc_ff["text"])
        self.assertIn("Source context:", rc_ff["text"])
        self.assertIn("boom_v39", rc_ff["text"])

        rc_ci = run_checks_fast(
            commands=[{"name": "ci-check", "command": f'"{sys.executable}" -c "import os; print(\'CI=\'+os.environ.get(\'CI\',\'\')); print(\'1 warning emitted\')"'}],
            cwd=str(ws),
        )
        self.assertTrue(rc_ci["all_passed"])
        self.assertIn("[PASS] ci-check", rc_ci["text"])
        self.assertIn("warning", rc_ci["text"].lower())
        self.assertIn("SIGKILL", describe_fatal_exit_code(137) or "")
        self.assertIn("STATUS_ACCESS_VIOLATION", describe_fatal_exit_code(0xC0000005) or "")

        spill_env = {**os.environ, "AGY_FAST_CACHE_DIR": str(self.tmp_path / "spill_cache")}
        sp = write_spill_file("run_checks", "line\n" * 500, env=spill_env)
        self.assertIsNotNone(sp)
        self.assertTrue(Path(sp["file_path"]).is_file())
        self.assertIn("Full output saved:", sp["footer"])

        # 6) Snapshot: TOML table anchoring (`uvicorn` != `uv`) + 24KB oversized rule detection
        (ws / "pyproject.toml").write_text("[tool.uvicorn]\nport = 8000\n[tool.ruff]\nline-length = 100\n", encoding="utf-8")
        snap_s = build_workspace_snapshot(ws)
        self.assertIn("ruff", snap_s)
        self.assertNotIn("uv,", snap_s)
        big_rule = ws / "AGENTS.md"
        big_rule.write_text("x" * 25_000, encoding="utf-8")
        oversized = detect_oversized_workspace_rule_files(ws)
        self.assertEqual(len(oversized), 1)
        self.assertEqual(oversized[0]["path"], "AGENTS.md")

        # 7) Host compat, schema minimal, all-absolute cwd inference, MCP --tools + roots/list
        hc_old = resolve_host_compat(client_info={"name": "antigravity-cli", "version": "1.5.5"})
        hc_new = resolve_host_compat(client_info={"name": "antigravity-cli", "version": "1.5.14"})
        self.assertEqual(hc_old["edits_format"], "string")
        self.assertEqual(hc_new["edits_format"], "array")
        min_schema = sanitize_schema_to_minimal_subset({"type": "object", "minItems": 1, "properties": {"pattern": {"type": "string", "minLength": 1}}})
        self.assertNotIn("minItems", min_schema)
        self.assertIn("pattern", min_schema["properties"])
        self.assertNotIn("minLength", min_schema["properties"]["pattern"])
        inferred = infer_cwd_from_all_absolute_tool_args("quick_outline", {"paths": [str(py_src)]})
        self.assertIsNotNone(inferred)

        # Live MCP subprocess with --tools + --schema-compat=minimal + roots/list
        server_script = str(PLUGIN_DIR / "server" / "mcp_server.py")
        proc = subprocess.Popen(
            [sys.executable, server_script, "--data-dir", str(self.data_dir), "--tools", "quick_outline,batch_search", "--schema-compat", "minimal"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        try:
            assert proc.stdin and proc.stdout and proc.stderr
            proc.stdin.write((json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18", "capabilities": {"roots": {}}}}) + "\n").encode())
            proc.stdin.flush()
            init_r = json.loads(proc.stdout.readline().decode())
            self.assertIn("serverInfo", init_r["result"])

            proc.stdin.write((json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}}) + "\n").encode())
            proc.stdin.flush()
            tl_r = json.loads(proc.stdout.readline().decode())
            names = [t["name"] for t in tl_r["result"]["tools"]]
            self.assertEqual(names, ["batch_search", "quick_outline"])
            self.assertNotIn("minItems", tl_r["result"]["tools"][1]["inputSchema"]["properties"]["paths"])

            # Call quick_outline without cwd -> server requests roots/list!
            proc.stdin.write((json.dumps({"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "quick_outline", "arguments": {"paths": ["src/helper.py"]}}}) + "\n").encode())
            proc.stdin.flush()
            roots_req = json.loads(proc.stdout.readline().decode())
            self.assertEqual(roots_req["method"], "roots/list")
            proc.stdin.write((json.dumps({"jsonrpc": "2.0", "id": roots_req["id"], "result": {"roots": [{"uri": ws.as_uri()}]}}) + "\n").encode())
            proc.stdin.flush()
            qo_resp = json.loads(proc.stdout.readline().decode())
            self.assertIn("calc_total", qo_resp["result"]["content"][0]["text"])
        finally:
            if proc.stdin:
                proc.stdin.close()
            proc.wait(timeout=5)
            err_b = proc.stderr.read() if proc.stderr else b""
            if proc.stdout:
                proc.stdout.close()
            if proc.stderr:
                proc.stderr.close()
            self.assertEqual(err_b, b"")

        # 8) CLI runner (--cli outline/slice/search/edit --json-b64/check) + bili swarm-brief / mcp-config / doctor / benchmark
        buf_cli = io.StringIO()
        b64_payload = base64.b64encode(json.dumps({"paths": ["src/helper.py"], "mode": "skeleton"}).encode("utf-8")).decode("ascii")
        rc_cli = run_agy_fast_cli(["outline", "--cwd", str(ws), "--json-b64", b64_payload], stdout_stream=buf_cli)
        self.assertEqual(rc_cli, 0)
        self.assertIn("def calc_total", buf_cli.getvalue())

        buf_sw = io.StringIO()
        with redirect_stdout(buf_sw):
            self.assertEqual(bili.main(["swarm-brief", "--profile", "readonly"]), 0)
        self.assertIn("Fast Batch CLI Brief", buf_sw.getvalue())
        self.assertLess(len(buf_sw.getvalue().encode("utf-8")), 1024)

        buf_mc = io.StringIO()
        with redirect_stdout(buf_mc):
            self.assertEqual(bili.main(["mcp-config", "--host", "json", "--schema-compat", "minimal", "--rules"]), 0)
        self.assertIn("--schema-compat", buf_mc.getvalue())

        buf_doc = io.StringIO()
        with redirect_stdout(buf_doc):
            self.assertEqual(bili.main(["--data-dir", str(self.data_dir), "doctor", "--json", "--workspace", str(ws)]), 0)
        doc_json = json.loads(buf_doc.getvalue())
        self.assertIn("spill_cache", doc_json)
        self.assertIn("local_storage_health", doc_json)
        self.assertEqual(len(doc_json["oversized_workspace_rules"]), 1)

        # Streaming benchmark + actionable diagnostics
        bm_row = stream_analyze_transcript(self.tx_path)
        self.assertFalse(bm_row["skipped"])
        self.assertGreater(bm_row["turns"], 0)
        diags = evaluate_actionable_diagnostics({
            "turns": 20, "high_300k_turns": 6, "high_150k_turns": 8,
            "rc_total": 5, "rc_full": 3, "rc_single": 4, "solo_ui_turns": 4, "mm_tool_turns": 4,
        })
        self.assertGreaterEqual(len(diags), 4)

    def test_v40_extreme_auto_compress_closed_loop(self) -> None:
        """Verify v4.0.0 Extreme Auto-Compression Closed Loop:
        1. 18-language agy_outliners Skeleton Read Guard (extreme-12k + oversized ranged slice + 2nd-strike pass-through)
        2. Sliding-window burst read guard (>=3 medium files in 120s -> skeleton + research/quick_outline steer)
        3. Adaptive 2.4KB CLI output cap + SessionStart extreme banner
        4. Idle over-threshold auto real `/compact` dispatch with all safety gates (LLM_INFLIGHT block,
           subagent skip, non-Antigravity foreground skip without burning cooldown, active-tab-only targeting,
           10-min anti-loop cooldown)
        5. Watchdog Sidecar heartbeat `dispatched_compact`, `bili.py autocompress extreme` & Dashboard v4.0.0 UI.
        """
        import importlib.util
        import os
        from scripts import hook_runner

        wd_spec = importlib.util.spec_from_file_location(
            "watchdog_sidecar_v40",
            str(PLUGIN_DIR / "sidecars" / "watchdog" / "watchdog_sidecar.py"),
        )
        assert wd_spec and wd_spec.loader
        watchdog_sidecar = importlib.util.module_from_spec(wd_spec)
        wd_spec.loader.exec_module(watchdog_sidecar)

        store = ACPStore(data_dir=self.data_dir)
        guard = store.get_guard()
        ws = Path(self.tmp.name) / "ws_v40"
        ws.mkdir(parents=True, exist_ok=True)

        # 1) CLI `bili.py autocompress extreme` enables safe closed-loop preset (with UIA zero-Ctrl+L auto-dispatch!)
        buf_ex = io.StringIO()
        with redirect_stdout(buf_ex):
            rc = bili.main(["--data-dir", str(self.data_dir), "autocompress", "extreme"])
        self.assertEqual(rc, 0)
        cfg = guard.get_settings()
        self.assertTrue(cfg["extreme_auto_compress"])
        self.assertTrue(cfg["auto_compress"])
        self.assertTrue(cfg["auto_compact"])
        self.assertTrue(cfg["auto_compact_dispatch"])
        self.assertEqual(cfg["target_context_budget"], 0)
        self.assertEqual(cfg["auto_compact_threshold_pct"], 80)
        self.assertEqual(cfg["read_preset"], "extreme-12k")

        # 2) 18-language Skeleton Read Guard on >12KB TypeScript & Rust files
        ts_big = ws / "api_router.ts"
        ts_body = "\n".join(
            [f"export function handleOrder{i}(id: string): number {{\n  const pad = '{'x' * 140}';\n  return pad.length + {i};\n}}" for i in range(65)]
        )
        ts_big.write_text(ts_body, encoding="utf-8")
        self.assertGreater(ts_big.stat().st_size, 12288)

        r_ts1 = guard.evaluate_pre_read("conv-v40-read", {"Path": str(ts_big)})
        self.assertEqual(r_ts1["decision"], "deny")
        self.assertIn("extreme-12k", r_ts1["reason"])
        self.assertIn("## Skeleton: api_router.ts", r_ts1["reason"])
        self.assertIn("handleOrder0", r_ts1["reason"])
        self.assertLess(len(r_ts1["reason"].encode("utf-8")), ts_big.stat().st_size // 3)
        # 2nd strike passes through cleanly
        r_ts2 = guard.evaluate_pre_read("conv-v40-read", {"Path": str(ts_big)})
        self.assertEqual(r_ts2["decision"], "allow")

        # Rust oversized ranged slice (>240 lines on >12KB file under extreme mode)
        rs_big = ws / "engine_core.rs"
        rs_body = "pub struct EngineCore {}\nimpl EngineCore {\n" + "\n".join(
            [f"    pub fn dispatch_batch_{i}(&self) -> usize {{\n        let s = \"{'r' * 120}\";\n        s.len() + {i}\n    }}" for i in range(95)]
        ) + "\n}\n"
        rs_big.write_text(rs_body, encoding="utf-8")
        r_rs1 = guard.evaluate_pre_read("conv-v40-read", {"Path": str(rs_big), "StartLine": 1, "EndLine": 310})
        self.assertEqual(r_rs1["decision"], "deny")
        self.assertIn("Extreme Skeleton Guard", r_rs1["reason"])
        self.assertIn("dispatch_batch_0", r_rs1["reason"])
        r_rs2 = guard.evaluate_pre_read("conv-v40-read", {"Path": str(rs_big), "StartLine": 1, "EndLine": 310})
        self.assertEqual(r_rs2["decision"], "allow")

        # 3) Sliding-window burst read guard (>=3 medium 8KB files in 120s -> 4th intercepted with skeleton!)
        for idx in range(4):
            mf = ws / f"burst_mod_{idx}.py"
            mf.write_text(
                f"def burst_fn_{idx}(x: int) -> int:\n" + ("    y = '" + "a" * 100 + "'\n") * 72 + "    return x\n",
                encoding="utf-8",
            )
            self.assertGreater(mf.stat().st_size, 6144)
            self.assertLess(mf.stat().st_size, 12288)
            res_m = guard.evaluate_pre_read("conv-v40-burst", {"Path": str(mf)})
            if idx < 3:
                self.assertEqual(res_m["decision"], "allow")
            else:
                self.assertEqual(res_m["decision"], "deny")
                self.assertIn("Burst Read Guard", res_m["reason"])
                self.assertIn(f"burst_fn_{idx}", res_m["reason"])
                self.assertIn("research", res_m["reason"])
                # 2nd strike passes through
                self.assertEqual(guard.evaluate_pre_read("conv-v40-burst", {"Path": str(mf)})["decision"], "allow")

        # 4) Adaptive CLI cap tightens to 2400B + SessionStart announces v4.0.0 Extreme mode
        pre_cli = hook_runner.handle_pre_tool_use(
            store,
            {
                "conversationId": "conv-v40-read",
                "cwd": str(ws),
                "toolCall": {"name": "run_command", "args": {"CommandLine": "git status"}},
            },
        )
        self.assertEqual(pre_cli["decision"], "allow")
        self.assertIn("--max-bytes 2400", pre_cli["overwrite"]["CommandLine"])

        start_v40 = hook_runner.handle_session_start(
            store,
            {
                "conversationId": "conv-v40-start",
                "workspacePaths": [str(ws)],
                "cwd": str(ws),
                "modelName": "gemini-4-neon-high",
            },
        )
        start_msg = start_v40["injectSteps"][0]["systemMessage"]["systemMessage"]
        cur_ver = json.loads((PLUGIN_DIR / "plugin.json").read_text(encoding="utf-8"))["version"]
        self.assertIn(f"V{cur_ver.split('.')[0]} active", start_msg)
        self.assertIn("Extreme Auto-Compress Active", start_msg)

        # 5) Idle Over-Threshold Auto Real `/compact` Closed Loop + Safety Gates
        art_dir = Path(self.tmp.name) / "art_v40"
        art_dir.mkdir(exist_ok=True)
        tx_main = Path(self.tmp.name) / "tx_v40_main.jsonl"
        tx_main.write_text(
            "\n".join(
                json.dumps(s)
                for s in [
                    {"step_index": 0, "type": "USER_INPUT", "text": "Build v4.0.0 extreme closed loop"},
                    {"step_index": 1, "type": "PLANNER_RESPONSE", "model": "gemini-4-neon-high", "input_tokens": 130000, "cache_read_tokens": 300000, "output_tokens": 500, "text": "Working on module " + ("detail " * 80)},
                    {"step_index": 2, "type": "TOOL_CALL", "tool": "read_file", "text": "Read output " + ("payload " * 200)},
                    {"step_index": 3, "type": "PLANNER_RESPONSE", "model": "gemini-4-neon-high", "input_tokens": 130000, "cache_read_tokens": 300000, "output_tokens": 400, "text": "Done implementing step."},
                ]
            ) + "\n",
            encoding="utf-8",
        )
        tx_sub = Path(self.tmp.name) / "tx_v40_sub.jsonl"
        tx_sub.write_text(
            "\n".join(
                json.dumps(s)
                for s in [
                    {"step_index": 0, "type": "SYSTEM_MESSAGE", "content": "[Message] timestamp=2026-12-09 sender=conv-v40-main"},
                    {"step_index": 1, "type": "PLANNER_RESPONSE", "model": "gemini-4-flash", "input_tokens": 90000, "cache_read_tokens": 0, "output_tokens": 100},
                ]
            ) + "\n",
            encoding="utf-8",
        )

        store.register_session(
            conversation_id="conv-v40-main",
            transcript_path=str(tx_main),
            artifact_dir=str(art_dir),
            workspace_paths=[str(ws)],
            cwd=str(ws),
            model_name="gemini-4-neon-high",
        )
        store.register_session(
            conversation_id="conv-v40-sub",
            transcript_path=str(tx_sub),
            artifact_dir=str(art_dir),
            workspace_paths=[str(ws)],
            cwd=str(ws),
            model_name="gemini-4-flash",
        )
        now_t = time.time()
        guard.update_lease("conv-v40-main", phase="LLM_INFLIGHT", workspace_key=str(ws))
        guard.update_lease("conv-v40-sub", phase="IDLE", workspace_key=str(ws))
        with store._connect() as conn:
            conn.execute("UPDATE watchdog_leases SET updated_wall_ts = ? WHERE conversation_id = 'conv-v40-start'", (now_t - 300,))
            conn.execute("UPDATE watchdog_leases SET updated_wall_ts = ? WHERE conversation_id = 'conv-v40-main'", (now_t - 5,))
            conn.execute("UPDATE watchdog_leases SET updated_wall_ts = ? WHERE conversation_id = 'conv-v40-sub'", (now_t - 40,))

        # Gate A & B: Enable opt-in auto_compact_dispatch, verify busy session blocks & subagent is skipped
        guard.update_settings({"auto_compact_dispatch": True})
        dispatched_cmds: list[str] = []
        r_busy = guard.tick_auto_compact(
            now_ts=now_t,
            dispatch_fn=lambda cmd: (dispatched_cmds.append(cmd) or {"dispatched": True, "command": cmd}),
        )
        self.assertEqual(r_busy["dispatched_compact"], [])
        self.assertEqual(dispatched_cmds, [])

        # Gate C: Idle >= 20s, but foreground window is NOT Antigravity -> seals checkpoint, does NOT dispatch or burn dispatch cooldown
        guard.update_lease("conv-v40-main", phase="IDLE", workspace_key=str(ws))
        with store._connect() as conn:
            conn.execute("UPDATE watchdog_leases SET updated_wall_ts = ? WHERE conversation_id = 'conv-v40-main'", (now_t - 35,))
        r_bg = guard.tick_auto_compact(
            now_ts=now_t,
            dispatch_fn=lambda cmd: {"dispatched": False, "method": "win32_composer", "reason": "前台窗口不是 Antigravity"},
        )
        self.assertIn("conv-v40-main", r_bg["compacted"])
        self.assertEqual(r_bg["dispatched_compact"], [])
        self.assertTrue((art_dir / "acp_handoff.md").is_file())

        # Gate D: User returns to Antigravity 40s later -> dispatches `/compact` ONCE cleanly!
        r_fg = guard.tick_auto_compact(
            now_ts=now_t + 40,
            dispatch_fn=lambda cmd: (dispatched_cmds.append(cmd) or {"dispatched": True, "method": "win32_composer_slash", "command": cmd}),
        )
        self.assertEqual(r_fg["dispatched_compact"], ["conv-v40-main"])
        self.assertEqual(dispatched_cmds, ["/compact"])

        # Gate E: 10-min anti-loop cooldown blocks repeat dispatch 60s later
        r_cool = guard.tick_auto_compact(
            now_ts=now_t + 100,
            dispatch_fn=lambda cmd: (dispatched_cmds.append(cmd) or {"dispatched": True, "command": cmd}),
        )
        self.assertEqual(r_cool["dispatched_compact"], [])
        self.assertEqual(len(dispatched_cmds), 1)

        # Gate F: Active-tab safety — older over-threshold tab MUST NOT dispatch into a newer low-usage tab!
        tx_new = Path(self.tmp.name) / "tx_v40_newest.jsonl"
        tx_new.write_text(
            "\n".join(
                json.dumps(s)
                for s in [
                    {"step_index": 0, "type": "USER_INPUT", "text": "Fresh lightweight tab"},
                    {"step_index": 1, "type": "PLANNER_RESPONSE", "model": "gemini-4-neon-high", "input_tokens": 5000, "cache_read_tokens": 10000, "output_tokens": 200},
                ]
            ) + "\n",
            encoding="utf-8",
        )
        store.register_session(
            conversation_id="conv-v40-newest",
            transcript_path=str(tx_new),
            artifact_dir=str(art_dir),
            workspace_paths=[str(ws)],
            cwd=str(ws),
            model_name="gemini-4-neon-high",
        )
        guard.update_lease("conv-v40-newest", phase="IDLE", workspace_key=str(ws))
        with store._connect() as conn:
            conn.execute("UPDATE watchdog_leases SET updated_wall_ts = ? WHERE conversation_id = 'conv-v40-newest'", (now_t + 980,))
            conn.execute("UPDATE watchdog_leases SET updated_wall_ts = ? WHERE conversation_id = 'conv-v40-main'", (now_t + 800,))
        r_tab = guard.tick_auto_compact(
            now_ts=now_t + 1010,
            dispatch_fn=lambda cmd: (dispatched_cmds.append(cmd) or {"dispatched": True, "command": cmd}),
        )
        self.assertEqual(r_tab["dispatched_compact"], [])
        self.assertEqual(len(dispatched_cmds), 1)

        # 6) Watchdog sidecar `run_once` + `bili.py mode extreme-12k` / `autocompress status` + Dashboard UI
        os.environ["BILLION_CONTEXT_NO_GUI_SEND"] = "1"
        try:
            wd = watchdog_sidecar.run_once(store)
        finally:
            os.environ.pop("BILLION_CONTEXT_NO_GUI_SEND", None)
        self.assertIn("dispatched_compact", wd)
        hb = guard.get_watchdog_health()
        self.assertIn("dispatched_compact=", hb["detail"])

        buf_st = io.StringIO()
        with redirect_stdout(buf_st):
            self.assertEqual(bili.main(["--data-dir", str(self.data_dir), "mode", "extreme-12k"]), 0)
            self.assertEqual(bili.main(["--data-dir", str(self.data_dir), "autocompress", "extreme"]), 0)
            self.assertEqual(bili.main(["--data-dir", str(self.data_dir), "autocompress", "status"]), 0)
        self.assertIn("extreme=True", buf_st.getvalue())
        self.assertIn("dispatch_compact=True", buf_st.getvalue())

        ui_html = (PLUGIN_DIR / "ui" / "dashboard.html").read_text(encoding="utf-8")
        cur_ver = json.loads((PLUGIN_DIR / "plugin.json").read_text(encoding="utf-8"))["version"]
        for token in (f"V{cur_ver.split('.')[0]}", "swExtremeAuto", "swAutoCompactDispatch", "extreme-12k", 'data-thresh="80"', "极致闭环"):
            self.assertIn(token, ui_html)
        self.assertNotIn("上下文水位", ui_html)
        self.assertNotIn("物理:", ui_html)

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

            app._hidden_by_focus = True
            self.assertFalse(app._poll_once(force=False))

            app._hidden_by_focus = False
            app._last_snapshot_sig = app._compute_live_data_sig()
            self.assertFalse(app._poll_once(force=False))
            self.assertTrue(app._poll_once(force=True))

            app._hidden_by_focus = True
            with patch.object(cw, "is_antigravity_process_running", return_value=False):
                self.assertTrue(app._check_host_alive_once())
                app._host_absent_since = (app._host_absent_since or 0.0) - (app.HOST_ABSENT_EXIT_SEC + 1.0)
                self.assertFalse(app._check_host_alive_once())
                self.assertTrue(app._quitting)
        finally:
            if not app._quitting:
                app.quit()

    def test_v40_windows_ps_security_and_cache_hardening(self) -> None:
        import os
        from core.agy_utils import build_safe_child_env, decode_process_output, run_shell_command

        # 1) Child env sanitization strips host CSRF & cloud/API secrets unless AGY_FAST_PRESERVE_ENV=1
        sample_env = {
            "PATH": os.environ.get("PATH", ""),
            "ANTIGRAVITY_CSRF_TOKEN": "csrf-secret-xyz",
            "OPENAI_API_KEY": "sk-test-1234",
            "CUSTOM_ACCESS_TOKEN": "tok-abc",
            "SAFE_BUILD_FLAG": "1",
        }
        safe = build_safe_child_env(sample_env)
        self.assertNotIn("ANTIGRAVITY_CSRF_TOKEN", safe)
        self.assertNotIn("OPENAI_API_KEY", safe)
        self.assertNotIn("CUSTOM_ACCESS_TOKEN", safe)
        self.assertEqual(safe["SAFE_BUILD_FLAG"], "1")

        preserved = build_safe_child_env({**sample_env, "AGY_FAST_PRESERVE_ENV": "1"})
        self.assertEqual(preserved["OPENAI_API_KEY"], "sk-test-1234")

        # 2) Mixed UTF-8 / GB18030 subprocess output decoding
        self.assertEqual(decode_process_output("中文UTF8".encode("utf-8")), "中文UTF8")
        if sys.platform == "win32":
            self.assertEqual(decode_process_output("中文GBK测试".encode("gb18030")), "中文GBK测试")

            # 3) Windows PowerShell 5.1 exit code propagation (`$LASTEXITCODE` / `$?`)
            ps_fail = run_shell_command(
                f'$env:BILI_TEST="1"; & "{sys.executable}" -c "import sys; sys.exit(3)"',
                cwd=self.tmp_path,
                timeout_sec=15,
            )
            self.assertEqual(ps_fail["exit_code"], 3)

            ps_cmdlet_fail = run_shell_command(
                '$env:BILI_TEST="1"; Get-Item "Z:\\nonexistent_bili_path_99999" -ErrorAction Stop',
                cwd=self.tmp_path,
                timeout_sec=15,
            )
            self.assertNotEqual(ps_cmdlet_fail["exit_code"], 0)

        # 4) batch_search filters sensitive files across glob, fuzzy, and text queries
        sec_ws = self.tmp_path / "sec_ws"
        sec_ws.mkdir(parents=True, exist_ok=True)
        (sec_ws / ".env").write_text("SECRET_TOKEN=supersecretvalue123456\n", encoding="utf-8")
        (sec_ws / "id_rsa").write_text("-----" + "BEGIN OPENSSH PRIVATE KEY-----\n", encoding="utf-8")
        (sec_ws / "app.py").write_text("def hello():\n    return 'supersecretvalue123456_public'\n", encoding="utf-8")

        store = ACPStore(data_dir=self.data_dir)
        guard = store.get_guard()
        # 0) Verify out-of-the-box defaults enable Extreme Closed Loop + Adaptive Keepalive
        defaults = guard.get_settings()
        self.assertTrue(defaults["extreme_auto_compress"])
        self.assertTrue(defaults["auto_compress"])
        self.assertTrue(defaults["auto_compact"])
        self.assertTrue(defaults["auto_compact_dispatch"])
        self.assertEqual(defaults["auto_compact_threshold_pct"], 80)
        self.assertEqual(defaults["read_preset"], "extreme-12k")
        self.assertEqual(defaults["keepalive_mode"], "auto")
        self.assertEqual(defaults["target_context_budget"], 0)
        self.assertTrue(defaults["diff_read"])

        sr = guard.batch_search(
            queries=[
                {"type": "glob", "pattern": "*"},
                {"type": "glob", "pattern": ".env*"},
                {"type": "fuzzy", "pattern": "id_rsa"},
                {"type": "text", "pattern": "SECRET_TOKEN"},
            ],
            cwd=str(sec_ws),
        )
        self.assertFalse(sr["is_error"])
        for res in sr["results"]:
            joined = "\n".join(str(m) for m in (res.get("matches") or []))
            self.assertNotIn(".env", joined)
            self.assertNotIn("id_rsa", joined)
        self.assertIn("app.py", sr["results"][0]["matches"])

        # 5) Same-length rewrite with restored mtime_ns invalidates read dedup via content_sha256
        cache_f = sec_ws / "cache_target.py"
        body_a = ("# header\n" + "x = 'AAAA'\n" * 650)
        body_b = ("# header\n" + "x = 'BBBB'\n" * 650)
        self.assertEqual(len(body_a), len(body_b))
        cache_f.write_text(body_a, encoding="utf-8")
        st_orig = cache_f.stat()

        guard.update_settings({"read_preset": "host-45k", "extreme_auto_compress": False, "dedup_reads": True})
        d1 = guard.evaluate_pre_read("conv-hash-1", {"Path": str(cache_f)})
        self.assertEqual(d1["decision"], "allow")

        # Unchanged file triggers duplicate-read dedup
        d2 = guard.evaluate_pre_read("conv-hash-1", {"Path": str(cache_f)})
        self.assertEqual(d2["decision"], "deny")
        self.assertIn("Duplicate-Read Guard", d2["reason"])

        # Same-length rewrite + restored old mtime_ns must bypass stale dedup!
        cache_f.write_text(body_b, encoding="utf-8")
        os.utime(cache_f, ns=(st_orig.st_atime_ns, st_orig.st_mtime_ns))
        d3 = guard.evaluate_pre_read("conv-hash-1", {"Path": str(cache_f)})
        self.assertEqual(d3["decision"], "allow")

    def test_v40_loop_watch_resets_and_no_stale_oscillation(self) -> None:
        from core.guard_engine import analyze_kv_cache_and_loops

        # 1) Active thrashing (4 edits to core.py + 3 consecutive failing commands) triggers oscillation_detected
        thrash_steps = [
            {"step_index": 0, "type": "USER_INPUT", "content": "fix core.py"},
            {
                "step_index": 1,
                "type": "PLANNER_RESPONSE",
                "tool_calls": [
                    {"name": "edit_file", "args": {"Path": '"f:\\proj\\core.py"'}},
                    {"name": "edit_file", "args": {"Path": "f:/proj/core.py"}},
                    {"name": "edit_file", "args": {"Path": "f:/proj/core.py"}},
                    {"name": "edit_file", "args": {"Path": "f:/proj/core.py"}},
                ],
            },
            {"step_index": 2, "type": "GENERIC", "content": "Created At: 2026-12-12\nCommand exited with code 1.\n\nCommand output:\nfail 1"},
            {"step_index": 3, "type": "GENERIC", "content": "Created At: 2026-12-12\nCommand exited with code 1.\n\nCommand output:\nfail 2"},
            {"step_index": 4, "type": "GENERIC", "content": "Created At: 2026-12-12\nCommand exited with code 2.\n\nCommand output:\nfail 3"},
        ]
        res_active = analyze_kv_cache_and_loops(thrash_steps, "gemini-4-neon-high")
        self.assertTrue(res_active["loop_watch"]["oscillation_detected"])
        self.assertEqual(res_active["loop_watch"]["recent_command_failures"], 3)

        # 2) A subsequent passing command (exit 0) clears the failure streak even if stdout prints "Command exited with code 1"
        resolved_steps = list(thrash_steps) + [
            {
                "step_index": 5,
                "type": "GENERIC",
                "content": "Created At: 2026-12-12\nCommand exited with code 0.\n\nCommand output:\nCommand exited with code 1 in old log",
            }
        ]
        res_fixed = analyze_kv_cache_and_loops(resolved_steps, "gemini-4-neon-high")
        self.assertFalse(res_fixed["loop_watch"]["oscillation_detected"])
        self.assertEqual(res_fixed["loop_watch"]["recent_command_failures"], 0)

        # 3) CHECKPOINT resets loop watch completely
        after_ckpt = list(thrash_steps) + [
            {"step_index": 5, "type": "CHECKPOINT", "content": "Compacted"},
            {"step_index": 6, "type": "USER_INPUT", "content": "Save VPN profile"},
        ]
        self.assertFalse(analyze_kv_cache_and_loops(after_ckpt, "gemini-4-neon-high")["loop_watch"]["oscillation_detected"])

        # 4) Moving on to unrelated later turns (2+ USER_INPUT turns later) clears stale oscillation
        later_turns = list(thrash_steps) + [
            {"step_index": 5, "type": "USER_INPUT", "content": "ok do another task"},
            {"step_index": 6, "type": "PLANNER_RESPONSE", "content": "done"},
            {"step_index": 7, "type": "USER_INPUT", "content": "Save DataImpulse-US-HTTP profile, start VPN"},
        ]
        self.assertFalse(analyze_kv_cache_and_loops(later_turns, "gemini-4-neon-high")["loop_watch"]["oscillation_detected"])

    def test_v40_auto_compact_suppresses_manual_nudge_and_mcp_watchdog_fallback(self) -> None:
        import os
        from core.guard_engine import acquire_nonblocking_file_lock, release_nonblocking_file_lock

        store = ACPStore(data_dir=self.data_dir)
        guard = store.get_guard()
        ws = self.tmp_path / "ws_auto_wd"
        art_dir = self.tmp_path / "art_auto_wd"
        ws.mkdir(parents=True, exist_ok=True)
        art_dir.mkdir(parents=True, exist_ok=True)
        tx = self.tmp_path / "tx_auto_wd.jsonl"

        def _write_tx(prompt_tokens: int) -> None:
            steps = [
                {"step_index": 0, "type": "USER_INPUT", "text": "Continue story reasoning"},
                {
                    "step_index": 1,
                    "type": "PLANNER_RESPONSE",
                    "model": "gemini-4-hydrogen-high",
                    "input_tokens": prompt_tokens,
                    "cache_read_tokens": 0,
                    "output_tokens": 400,
                },
            ]
            tx.write_text("\n".join(json.dumps(s) for s in steps) + "\n", encoding="utf-8")

        cid = "conv-v40-auto-nudge-test"
        _write_tx(410000)  # 80.1% of 512K window
        store.register_session(
            conversation_id=cid,
            transcript_path=str(tx),
            artifact_dir=str(art_dir),
            workspace_paths=[str(ws)],
            cwd=str(ws),
            model_name="gemini-4-hydrogen-high",
        )

        def _extract_msgs(hook_res: dict) -> tuple[list[str], list[str]]:
            sys_list: list[str] = []
            ui_list: list[str] = []
            for st in hook_res.get("injectSteps", []):
                sm = st.get("systemMessage")
                if isinstance(sm, dict):
                    if sm.get("systemMessage"):
                        sys_list.append(str(sm["systemMessage"]))
                    md = sm.get("metadata") or {}
                    if md.get("user_markdown"):
                        ui_list.append(str(md["user_markdown"]))
                elif isinstance(sm, str) and sm:
                    sys_list.append(sm)
            return sys_list, ui_list

        # 1) With extreme_auto_compress & auto_compact_dispatch ON at 80.1%, UI notifies idle auto-compact without polluting model prompt
        res_80 = process_hook(
            {"hookEventName": "PreInvocation", "conversationId": cid, "invocationNumber": 0, "transcriptPath": str(tx)},
            data_dir=self.data_dir,
        )
        sys_msgs_80, ui_msgs_80 = _extract_msgs(res_80)
        self.assertFalse(any("advise `/compact`" in m or "ACP Physical Window Notice" in m for m in sys_msgs_80))
        self.assertTrue(any("自动触发 `/compact`" in m for m in ui_msgs_80))

        # 2) Extreme emergency >= 92% still injects fallback manual advise if window kept growing without idle clear
        cid_94 = "conv-v40-auto-nudge-94"
        _write_tx(482000)  # 94.1% of 512K window
        store.register_session(
            conversation_id=cid_94,
            transcript_path=str(tx),
            artifact_dir=str(art_dir),
            workspace_paths=[str(ws)],
            cwd=str(ws),
            model_name="gemini-4-hydrogen-high",
        )
        res_94 = process_hook(
            {"hookEventName": "PreInvocation", "conversationId": cid_94, "invocationNumber": 0, "transcriptPath": str(tx)},
            data_dir=self.data_dir,
        )
        sys_msgs_94, _ = _extract_msgs(res_94)
        self.assertTrue(any("ACP Physical Window Notice" in m and "advise `/compact`" in m for m in sys_msgs_94))

        # 3) If user disables auto_compact_dispatch & extreme_auto_compress, 80.1% once again advises `/compact`
        cid_manual = "conv-v40-manual-nudge-80"
        _write_tx(410000)
        store.register_session(
            conversation_id=cid_manual,
            transcript_path=str(tx),
            artifact_dir=str(art_dir),
            workspace_paths=[str(ws)],
            cwd=str(ws),
            model_name="gemini-4-hydrogen-high",
        )
        guard.update_settings({"auto_compact_dispatch": False, "extreme_auto_compress": False})
        res_manual = process_hook(
            {"hookEventName": "PreInvocation", "conversationId": cid_manual, "invocationNumber": 0, "transcriptPath": str(tx)},
            data_dir=self.data_dir,
        )
        sys_msgs_manual, _ = _extract_msgs(res_manual)
        self.assertTrue(any("Physical trajectory window is at" in m and "advise `/compact`" in m for m in sys_msgs_manual))

        # 4) Fallback Watchdog yields when sidecar:watchdog heartbeat is fresh, and takes over when stale!
        now_t = time.time()
        guard.record_watchdog_heartbeat("sidecar:watchdog", stalled_count=0, detail="fresh")
        r_yield = guard.run_watchdog_fallback_tick(stale_sec=45.0, now_ts=now_t + 5.0)
        self.assertEqual(r_yield["status"], "yielded_to_primary")

        os.environ["BILLION_CONTEXT_NO_GUI_SEND"] = "1"
        try:
            r_takeover = guard.run_watchdog_fallback_tick(stale_sec=45.0, now_ts=now_t + 120.0)
        finally:
            os.environ.pop("BILLION_CONTEXT_NO_GUI_SEND", None)
        self.assertEqual(r_takeover["status"], "executed")
        hb = guard.get_watchdog_health()
        self.assertTrue(hb["watchdog_active"])
        self.assertEqual(hb["worker_id"], "mcp:watchdog")

        # 5) OS non-blocking lock allows only one leader handle at a time per data_dir
        lock_file = self.tmp_path / ".watchdog_test.lock"
        h1 = acquire_nonblocking_file_lock(lock_file)
        self.assertIsNotNone(h1)
        h2 = acquire_nonblocking_file_lock(lock_file)
        self.assertIsNone(h2)
        release_nonblocking_file_lock(h1)
        h3 = acquire_nonblocking_file_lock(lock_file)
        self.assertIsNotNone(h3)
        release_nonblocking_file_lock(h3)

    def test_v40_auto_pins_idle_accel_md_outlines_bounded_slices_cli_pipe_and_circuit(self) -> None:
        import os
        from core.agy_fast import run_quick_outline, run_read_slices
        from core.guard_engine import GuardEngine

        store = ACPStore(data_dir=self.data_dir)
        guard = store.get_guard()

        # 1) Markdown section outlines include line spans + token estimates + read_slices tip
        kb_dir = self.tmp_path / "knowledge_base_non_git"
        kb_dir.mkdir(parents=True, exist_ok=True)
        md_doc = kb_dir / "canon.md"
        md_lines = [
            "# 天圣总纲",
            "总述内容 " + ("A" * 40),
            "",
            "## 第一节 铁律与禁令",
            "第一条细则 " + ("B" * 80),
            "第二条细则 " + ("C" * 80),
            "## 第二节 物理边界",
            "边界条件描述 " + ("D" * 80),
        ]
        md_doc.write_text("\n".join(md_lines) + "\n", encoding="utf-8")
        qo_md = run_quick_outline(paths=[str(md_doc)], cwd=str(kb_dir), mode="skeleton")
        self.assertFalse(qo_md["is_error"])
        self.assertIn("tok)", qo_md["text"])
        self.assertIn("read_slices", qo_md["text"])

        # 2) Bounded slice streaming on >260KB file (`agy-dart #35`) + single-line char capping
        big_file = kb_dir / "huge_log.md"
        line_0 = "# Header " + ("X" * 800)
        rest_lines = [f"line-{i}: sample record payload padding text" for i in range(2, 7000)]
        big_file.write_text("\n".join([line_0] + rest_lines) + "\n", encoding="utf-8")
        self.assertGreater(big_file.stat().st_size, 262_144)
        rs_big = run_read_slices(
            slices=[{"path": str(big_file), "ranges": [[1, 450]]}],
            cwd=str(kb_dir),
            max_chars=8500,
        )
        self.assertFalse(rs_big["is_error"])
        self.assertIn("chars truncated", rs_big["text"])
        self.assertIn("bounded slice guard", rs_big["text"])

        # 3) Zero-LLM auto rule Pin extraction + workspace fallback inference (`agy-dart #42`) + CLI warnings (`agy-dart #34`)
        tx_infer = self.tmp_path / "tx_infer.jsonl"
        art_infer = self.tmp_path / "art_infer"
        art_infer.mkdir(parents=True, exist_ok=True)
        tx_infer.write_text(
            "\n".join(
                json.dumps(s, ensure_ascii=False)
                for s in [
                    {
                        "step_index": 0,
                        "type": "USER_INPUT",
                        "content": (
                            f"Command Working Directory: {kb_dir}\n"
                            "<USER_REQUEST>\n严禁在天圣民间开放内燃机与飞机。\n必须保留双界铁律和皇室专营上限。\n请问今天天气如何？\n</USER_REQUEST>"
                        ),
                    },
                    {"step_index": 1, "type": "PLANNER_RESPONSE", "model": "gemini-4-hydrogen-high", "input_tokens": 455000, "output_tokens": 300},
                ]
            )
            + "\n",
            encoding="utf-8",
        )
        cid_inf = "conv-v40-infer-pins"
        # Deliberately pass empty workspace_paths and cwd -> inferred from transcript startup snapshot!
        store.register_session(
            conversation_id=cid_inf,
            transcript_path=str(tx_infer),
            artifact_dir=str(art_infer),
            workspace_paths=[],
            cwd=None,
            model_name="gemini-4-hydrogen-high",
        )
        sess_inf = store.resolve_session(cid_inf)
        self.assertTrue(sess_inf["workspace_key"])
        pin_res = store.extract_auto_rule_pins(cid_inf)
        self.assertGreaterEqual(pin_res["added_count"], 2)
        # Re-running is idempotent (no duplicate pins)
        self.assertEqual(store.extract_auto_rule_pins(cid_inf)["added_count"], 0)

        # CLI diagnostic persistence + Non-Git Knowledge Base handoff rendering
        guard.record_cli_diagnostic(cid_inf, cmd_str="python long_job.py", exit_code=124, incomplete=True, truncated_bytes=4096, source_id="src_demo123")
        cp_inf = store.create_checkpoint(conversation_id=cid_inf, reason="test_infer", write_artifact=True)
        self.assertIn("Non-Git Knowledge Base", cp_inf["packet_markdown"])
        self.assertIn("CLI Output & Incomplete Stream Warnings", cp_inf["packet_markdown"])
        self.assertIn("INCOMPLETE/TIMEOUT", cp_inf["packet_markdown"])

        # 4) Default idle is 10s; high-watermark >=88% accelerates opt-in auto `/compact` to 8s + countdown telemetry
        self.assertEqual(guard.get_settings().get("auto_compact_idle_sec"), 10)
        guard.update_settings({"auto_compact_dispatch": True})
        now_t = time.time()
        guard.update_lease(cid_inf, phase="IDLE")
        with store._connect() as conn:
            # Idle for only 9 seconds (below default 10s, but >= accelerated 8s because 455k/512k = 88.9% >= 88%)
            conn.execute("UPDATE watchdog_leases SET updated_wall_ts = ? WHERE conversation_id = ?", (now_t - 9, cid_inf))
        cd = guard.get_auto_compact_countdown(cid_inf, now_ts=now_t)
        self.assertEqual(cd["idle_sec"], 8)
        self.assertEqual(cd["state"], "armed")

        dispatched_fast: list[str] = []
        os.environ["BILLION_CONTEXT_NO_GUI_SEND"] = "1"
        try:
            ac_fast = guard.tick_auto_compact(
                now_ts=now_t,
                dispatch_fn=lambda cmd: (dispatched_fast.append(cmd) or {"dispatched": True, "command": cmd}),
            )
        finally:
            os.environ.pop("BILLION_CONTEXT_NO_GUI_SEND", None)
        self.assertIn(cid_inf, ac_fast["dispatched_compact"])
        self.assertEqual(dispatched_fast, ["/compact"])

        # 5) Probe / OAuth circuit breaker (`agy-dart #43`) opens after 3 failures for 120s and resets cleanly
        GuardEngine.reset_probe_circuit()
        GuardEngine._record_probe_outcome(False, "auth failed 1", now_ts=now_t)
        GuardEngine._record_probe_outcome(False, "auth failed 2", now_ts=now_t + 1)
        self.assertFalse(GuardEngine.get_probe_circuit_state(now_ts=now_t + 2)["open"])
        GuardEngine._record_probe_outcome(False, "auth failed 3", now_ts=now_t + 3)
        st_open = GuardEngine.get_probe_circuit_state(now_ts=now_t + 10)
        self.assertTrue(st_open["open"])
        self.assertGreater(st_open["cooldown_remaining_sec"], 100)
        GuardEngine.reset_probe_circuit()

        # 6) CLI Filter subprocess stream isolation + timeout warning (`cli_filter.py --timeout`)
        cli_filter_script = PLUGIN_DIR / "scripts" / "cli_filter.py"
        cp_cf = subprocess.run(
            [
                sys.executable,
                str(cli_filter_script),
                "--cid",
                cid_inf,
                "--data-dir",
                str(self.data_dir),
                "--cmd",
                (
                    f"& '{sys.executable}' -c \"import time; print('partial_ok', flush=True); time.sleep(5)\""
                    if sys.platform == "win32"
                    else f"'{sys.executable}' -c \"import time; print('partial_ok', flush=True); time.sleep(5)\""
                ),
                "--timeout",
                "1.1",
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=15,
        )
        self.assertEqual(cp_cf.returncode, 124)
        self.assertIn("Billion-Context CLI WARNING: stream incomplete or command timed out", cp_cf.stdout)

    def test_kv_collapse_error_storm_and_turn0_audit(self) -> None:
        """Verify mid-turn same-model KV cache collapse detection, ERROR_MESSAGE retry storm tracking,
        mid-turn SYSTEM_MESSAGE suppression, Turn-0 bloat audit, and bili.py kv-audit."""
        from core.agy_benchmark import stream_analyze_transcript
        from core.guard_engine import analyze_kv_cache_and_loops, detect_host_daemon_versions
        from scripts.hook_runner import handle_pre_invocation, handle_stop

        ws = self.tmp_path / "ws_kv"
        (ws / ".agents" / "rules").mkdir(parents=True, exist_ok=True)
        (ws / ".agents" / "rules" / "custom.md").write_text("# Rule\nKeep prefix stable.\n", encoding="utf-8")

        tx_dir = self.tmp_path / "conv_kv" / ".system_generated" / "logs"
        tx_dir.mkdir(parents=True, exist_ok=True)
        tx_file = tx_dir / "transcript.jsonl"
        steps_data = [
            {"step_index": 0, "type": "USER_INPUT", "created_at": "2026-12-17T10:00:00Z", "content": "Start audit"},
            {"step_index": 1, "type": "PLANNER_RESPONSE", "created_at": "2026-12-17T10:00:04Z", "model": "gemini-4-neon-high", "input_tokens": 52000, "cache_read_tokens": 0, "output_tokens": 300, "content": "step1 " + ("x " * 1400)},
            {"step_index": 2, "type": "GENERIC", "created_at": "2026-12-17T10:00:10Z", "content": "tool output " + ("y " * 1400)},
            {"step_index": 3, "type": "PLANNER_RESPONSE", "created_at": "2026-12-17T10:00:14Z", "model": "gemini-4-neon-high", "input_tokens": 3500, "cache_read_tokens": 50000, "output_tokens": 280, "content": "step3 " + ("z " * 1400)},
            # Pure mid-turn collapse 18s later on exact same model, no SYSTEM_MESSAGE, no CHECKPOINT
            {"step_index": 4, "type": "PLANNER_RESPONSE", "created_at": "2026-12-17T10:00:32Z", "model": "gemini-4-neon-high", "input_tokens": 56000, "cache_read_tokens": 0, "output_tokens": 250, "content": "step4 collapsed " + ("w " * 1400)},
            # Error retry storm followed by another collapse
            {"step_index": 5, "type": "ERROR_MESSAGE", "created_at": "2026-12-17T10:00:40Z", "error": "stream EOF"},
            {"step_index": 6, "type": "ERROR_MESSAGE", "created_at": "2026-12-17T10:00:44Z", "error": "503 unavailable"},
            {"step_index": 7, "type": "ERROR_MESSAGE", "created_at": "2026-12-17T10:00:48Z", "error": "retry timeout"},
            {"step_index": 8, "type": "PLANNER_RESPONSE", "created_at": "2026-12-17T10:00:54Z", "model": "gemini-4-neon-high", "input_tokens": 59000, "cache_read_tokens": 0, "output_tokens": 210, "content": "step8 after storm " + ("k " * 1400)},
        ]
        tx_file.write_text("\n".join(json.dumps(s) for s in steps_data) + "\n", encoding="utf-8")

        kv = analyze_kv_cache_and_loops(steps_data, "gemini-4-neon-high", now_ts=1797501660.0)
        causes = [b["cause"] for b in kv["bust_events"]]
        self.assertEqual(causes, ["mid_turn_cache_collapse", "mid_turn_cache_collapse"])
        cw = kv["collapse_watch"]
        self.assertEqual(cw["mid_turn_collapse_count"], 2)
        self.assertEqual(cw["pure_collapse_count"], 1)
        self.assertEqual(cw["error_events_total"], 3)
        self.assertEqual(cw["max_error_streak"], 3)
        self.assertTrue(cw["error_retry_storm"])
        self.assertTrue(cw["collapse_detected"])
        self.assertTrue(cw["severe_collapse_mode"])
        self.assertEqual(cw["wasted_uncached_tokens"], 53500 + 56000)
        # Sub-300s mid-turn collapses must NOT poison adaptive TTL calibration
        self.assertEqual(kv["observed_cold_count"], 0)
        self.assertEqual(kv["effective_ttl_sec"], 3600)

        # Benchmark parser tracks collapses, total errors, rebill tokens & Turn-0 overhead
        bm = stream_analyze_transcript(tx_file)
        self.assertEqual(bm["mid_turn_collapses"], 2)
        self.assertEqual(bm["pure_mid_turn_collapses"], 1)
        self.assertEqual(bm["total_errors"], 3)
        self.assertEqual(bm["turn0_overhead_tokens"], 52000)
        self.assertEqual(bm["uncached_rebill_tokens"], 53500 + 56000)

        # Hook PreInvocation: inv_num=0 emits UI-only alert; inv_num=1 suppresses SYSTEM_MESSAGE nudges
        cid_kv = "conv-kv-collapse-001"
        store = ACPStore(data_dir=self.data_dir)
        store.register_session(
            conversation_id=cid_kv,
            transcript_path=str(tx_file),
            artifact_dir=str(self.tmp_path / "conv_kv"),
            workspace_paths=[str(ws)],
            cwd=str(ws),
            model_name="gemini-4-neon-high",
        )
        pre0 = handle_pre_invocation(
            store,
            {
                "conversationId": cid_kv,
                "transcriptPath": str(tx_file),
                "workspacePaths": [str(ws)],
                "cwd": str(ws),
                "modelName": "gemini-4-neon-high",
                "invocationNum": 0,
            },
        )
        ui_texts = [
            (s.get("systemMessage") or {}).get("metadata", {}).get("user_markdown", "")
            for s in pre0.get("injectSteps", [])
            if isinstance(s.get("systemMessage"), dict)
            and (s.get("systemMessage") or {}).get("systemMessage") == ""
        ]
        self.assertTrue(any("异常额度消耗告警" in t and "ERROR_MESSAGE" in t for t in ui_texts), ui_texts)

        # Under URGENT pressure, inv_num=1 must NOT inject SYSTEM_MESSAGE nudges when zero_prefix_alerts=True
        pre1 = handle_pre_invocation(
            store,
            {
                "conversationId": cid_kv,
                "transcriptPath": str(tx_file),
                "workspacePaths": [str(ws)],
                "cwd": str(ws),
                "modelName": "gemini-4-neon-high",
                "invocationNum": 1,
            },
        )
        sys_steps = [
            s for s in pre1.get("injectSteps", [])
            if isinstance(s.get("systemMessage"), dict)
            and bool((s.get("systemMessage") or {}).get("systemMessage"))
        ]
        self.assertEqual(sys_steps, [])

        # Post-CHECKPOINT / post-`/compact` epoch resets collapse alerts while preserving lifetime diagnostics
        compacted_steps = steps_data + [
            {"step_index": 99, "type": "USER_INPUT", "content": "<USER_REQUEST>\n/compact\n</USER_REQUEST>"},
            {"step_index": 100, "type": "CHECKPOINT", "content": "# Resuming from a compaction"},
        ]
        kv_after_cp = analyze_kv_cache_and_loops(compacted_steps, "gemini-4-neon-high", now_ts=1797501700.0)
        cw_cp = kv_after_cp["collapse_watch"]
        self.assertEqual(cw_cp["mid_turn_collapse_count"], 2)  # lifetime preserved for kv-audit
        self.assertEqual(cw_cp["epoch_collapse_count"], 0)
        self.assertEqual(cw_cp["epoch_wasted_uncached_tokens"], 0)
        self.assertFalse(cw_cp["collapse_detected"])
        self.assertFalse(cw_cp["severe_collapse_mode"])
        tx_cp = self.tmp_path / "tx_kv_after_cp.jsonl"
        tx_cp.write_text("\n".join(json.dumps(s) for s in compacted_steps) + "\n", encoding="utf-8")
        pre_after_cp = handle_pre_invocation(
            store,
            {
                "conversationId": cid_kv,
                "transcriptPath": str(tx_cp),
                "workspacePaths": [str(ws)],
                "cwd": str(ws),
                "modelName": "gemini-4-neon-high",
                "invocationNum": 0,
                "lastUserInput": "Continue after compact",
            },
        )
        ui_cp_texts = [
            (s.get("systemMessage") or {}).get("metadata", {}).get("user_markdown", "")
            for s in pre_after_cp.get("injectSteps", [])
            if isinstance(s.get("systemMessage"), dict)
            and (s.get("systemMessage") or {}).get("systemMessage") == ""
        ]
        self.assertFalse(any("异常额度消耗告警" in t or "建议执行 `/compact`" in t for t in ui_cp_texts), ui_cp_texts)

        # Single recovered KV drop at low occupancy (~46%) emits calm one-time notice WITHOUT `/compact` advice,
        # and NEVER repeats on subsequent turns even after >10 minutes!
        cid_single = "conv-kv-single-recovered"
        single_dir = self.tmp_path / "conv_single" / ".system_generated" / "logs"
        single_dir.mkdir(parents=True, exist_ok=True)
        tx_single = single_dir / "transcript.jsonl"
        single_steps = [
            {"step_index": 0, "type": "USER_INPUT", "content": "<USER_REQUEST>\nStart\n</USER_REQUEST>"},
            {"step_index": 1, "type": "PLANNER_RESPONSE", "model": "gemini-helium-high", "input_tokens": 2500, "cache_read_tokens": 270000, "created_at": "2026-12-22T05:37:41Z"},
            {"step_index": 2, "type": "USER_INPUT", "content": "<USER_REQUEST>\nNext\n</USER_REQUEST>"},
            {"step_index": 3, "type": "PLANNER_RESPONSE", "model": "gemini-helium-high", "input_tokens": 230480, "cache_read_tokens": 0, "created_at": "2026-12-22T05:39:17Z"},
            {"step_index": 4, "type": "PLANNER_RESPONSE", "model": "gemini-helium-high", "input_tokens": 3000, "cache_read_tokens": 234000, "created_at": "2026-12-22T05:39:36Z"},
        ]
        tx_single.write_text("\n".join(json.dumps(s) for s in single_steps) + "\n", encoding="utf-8")
        store.register_session(cid_single, transcript_path=str(tx_single), artifact_dir=str(self.tmp_path / "conv_single"), workspace_paths=[str(ws)], cwd=str(ws), model_name="gemini-helium-high")
        pre_s1 = handle_pre_invocation(store, {"conversationId": cid_single, "transcriptPath": str(tx_single), "workspacePaths": [str(ws)], "cwd": str(ws), "modelName": "gemini-helium-high", "invocationNum": 0})
        ui_s1 = [(s.get("systemMessage") or {}).get("metadata", {}).get("user_markdown", "") for s in pre_s1.get("injectSteps", [])]
        self.assertTrue(any("缓存波动提示" in t and "无需 `/compact`" in t for t in ui_s1), ui_s1)
        self.assertFalse(any("建议执行 `/compact`" in t or "异常额度消耗告警" in t for t in ui_s1), ui_s1)
        # Age alert timestamp by 1 hour — exact same signature must NOT repeat!
        with store._connect() as conn:
            row_a = conn.execute("SELECT value_json FROM plugin_settings WHERE key = ?", (f"last_collapse_alert:{cid_single}",)).fetchone()
            obj_a = json.loads(row_a["value_json"])
            obj_a["ts"] = time.time() - 3600.0
            conn.execute("UPDATE plugin_settings SET value_json = ? WHERE key = ?", (json.dumps(obj_a), f"last_collapse_alert:{cid_single}"))
        pre_s2 = handle_pre_invocation(store, {"conversationId": cid_single, "transcriptPath": str(tx_single), "workspacePaths": [str(ws)], "cwd": str(ws), "modelName": "gemini-helium-high", "invocationNum": 0})
        ui_s2 = [(s.get("systemMessage") or {}).get("metadata", {}).get("user_markdown", "") for s in pre_s2.get("injectSteps", [])]
        self.assertFalse(any("缓存波动提示" in t or "异常额度消耗告警" in t for t in ui_s2), ui_s2)

        # Turn-0 prefix audit measures actual Turn-0 baseline, minimal schema savings, rules & bloat warnings
        guard = store.get_guard()
        audit = guard.audit_prefix_and_skills(workspace_dir=str(ws), conversation_id=cid_kv)
        self.assertLess(audit["mcp_minimal_tokens"], audit["mcp_turn0_tokens"])
        self.assertEqual(audit["measured_turn0_tokens"], 52000)
        self.assertGreater(audit["estimated_host_builtin_tokens"], 30000)
        self.assertGreaterEqual(audit["rules_scanned"], 1)
        self.assertTrue(any("52,000" in w for w in audit["bloat_warnings"]))

        # Verify plugin/mcp_config.json uses --schema-compat minimal
        mcp_cfg = json.loads((PLUGIN_DIR / "mcp_config.json").read_text(encoding="utf-8"))
        self.assertIn("--schema-compat", mcp_cfg["mcpServers"]["acp"]["args"])
        self.assertIn("minimal", mcp_cfg["mcpServers"]["acp"]["args"])

        # Fake Antigravity daemon hub_*.json detection + kv-audit report + bili.py kv-audit CLI
        fake_ad = self.tmp_path / "fake_antigravity"
        (fake_ad / "daemon").mkdir(parents=True, exist_ok=True)
        (fake_ad / "daemon" / "hub_10198.json").write_text(
            json.dumps({"pid": 1234, "httpPort": 10198, "lsVersion": "2.41.1"}),
            encoding="utf-8",
        )
        d_info = detect_host_daemon_versions(fake_ad)
        self.assertEqual(d_info["primary_ls_version"], "2.41.1")
        self.assertEqual(d_info["hub_count"], 1)

        kv_rep = guard.build_kv_quota_audit(conversation_id=cid_kv, limit=5)
        self.assertGreaterEqual(kv_rep["total_mid_turn_collapses"], 2)
        self.assertGreaterEqual(kv_rep["total_error_events"], 3)

        buf_kva = io.StringIO()
        with redirect_stdout(buf_kva):
            rc_kva = bili.main(["--data-dir", str(self.data_dir), "kv-audit", "--cid", cid_kv, "--json"])
        self.assertEqual(rc_kva, 0)
        kva_json = json.loads(buf_kva.getvalue())
        self.assertIn("total_mid_turn_collapses", kva_json)
        self.assertIn("turn0_prefix_audit", kva_json)

        # Severe collapse mode lowers handle_stop fold threshold to 2000 tokens and seals checkpoint
        handle_stop(
            store,
            {
                "conversationId": cid_kv,
                "transcriptPath": str(tx_file),
                "workspacePaths": [str(ws)],
                "cwd": str(ws),
                "modelName": "gemini-4-neon-high",
                "continuationActive": False,
            },
        )
        self.assertIsNotNone(store.get_latest_checkpoint(conversation_id=cid_kv))

    def test_zero_ctrl_l_uia_composer_dispatch_safety(self) -> None:
        """Verify Windows composer dispatch NEVER sends Ctrl+L by default, preserves sidebar state,
        respects unsent drafts & active keyboard/mouse input, and works cleanly via UIA direct focus."""
        from unittest import mock
        from core import composer_dispatch as cd

        if sys.platform != "win32":
            res_nonwin = cd.dispatch_composer_compact("/compact")
            self.assertFalse(res_nonwin["dispatched"])
            return

        # 1) When UIA reports sidebar collapsed / hidden, NEVER fall back to Ctrl+L
        with (
            mock.patch.object(cd, "_win32_foreground_hwnd_info", return_value=(12345, r"C:\Apps\Antigravity IDE.exe", "Antigravity")),
            mock.patch.object(cd, "_win32_last_input_idle_sec", return_value=10.0),
            mock.patch.object(cd, "_win32_wait_keys_released", return_value=None),
            mock.patch.object(cd, "_win32_uia_focus_composer", return_value={"ok": False, "reason": "对话栏未展开或未找到输入框，保持对话栏原状（未使用 Ctrl+L）"}),
            mock.patch.object(cd, "_win32_send_combo") as m_combo,
            mock.patch.object(cd, "_win32_send_unicode_text") as m_type,
        ):
            r_hidden = cd.dispatch_composer_compact("/compact", allow_hotkey_fallback=False, require_idle_input_sec=3.0)
            self.assertFalse(r_hidden["dispatched"])
            self.assertIn("未展开", r_hidden["reason"])
            m_combo.assert_not_called()
            m_type.assert_not_called()

        # 2) When user is actively typing/moving mouse (<3s idle), abort safely
        with (
            mock.patch.object(cd, "_win32_foreground_hwnd_info", return_value=(12345, r"C:\Apps\Antigravity IDE.exe", "Antigravity")),
            mock.patch.object(cd, "_win32_last_input_idle_sec", return_value=0.8),
            mock.patch.object(cd, "_win32_uia_focus_composer") as m_uia,
        ):
            r_busy = cd.dispatch_composer_compact("/compact", allow_hotkey_fallback=False, require_idle_input_sec=3.0)
            self.assertFalse(r_busy["dispatched"])
            self.assertIn("键鼠操作", r_busy["reason"])
            m_uia.assert_not_called()

        # 3) When UIA directly focuses Message input (or it is already focused), types /compact + Enter + Enter with ZERO Ctrl+L
        with (
            mock.patch.object(cd, "_win32_foreground_hwnd_info", return_value=(12345, r"C:\Apps\Antigravity IDE.exe", "Antigravity")),
            mock.patch.object(cd, "_win32_last_input_idle_sec", return_value=12.0),
            mock.patch.object(cd, "_win32_wait_keys_released", return_value=None),
            mock.patch.object(cd, "_win32_uia_focus_composer", return_value={"ok": True, "focus_method": "uia_set_focus"}),
            mock.patch.object(cd, "_win32_send_combo") as m_combo,
            mock.patch.object(cd, "_win32_send_unicode_text", return_value=True) as m_type,
            mock.patch.object(cd, "_win32_send_key", return_value=True) as m_key,
        ):
            r_ok = cd.dispatch_composer_compact("/compact", allow_hotkey_fallback=False, require_idle_input_sec=3.0)
            self.assertTrue(r_ok["dispatched"])
            self.assertEqual(r_ok["method"], "uia_set_focus")
            m_combo.assert_not_called()
            m_type.assert_called_once_with("/compact")
            self.assertEqual(m_key.call_count, 2)

    def test_multi_surface_app_data_and_chatbar_brain_dirs(self) -> None:
        import os
        import time
        from unittest import mock
        from core.acp_store import candidate_app_data_dirs, default_app_data_dir, default_data_dir
        from scripts import chatbar_widget as cw

        fake_home = self.tmp_path / "home"
        gem = fake_home / ".gemini"
        app_dir = gem / "antigravity"
        ide_dir = gem / "antigravity-ide"
        (app_dir / "brain" / "app-conv" / ".system_generated" / "logs").mkdir(parents=True)
        (ide_dir / "brain" / "ide-conv" / ".system_generated" / "logs").mkdir(parents=True)
        (ide_dir / "plugin_data" / "billion-context").mkdir(parents=True)

        app_tx = app_dir / "brain" / "app-conv" / ".system_generated" / "logs" / "transcript.jsonl"
        ide_tx = ide_dir / "brain" / "ide-conv" / ".system_generated" / "logs" / "transcript.jsonl"
        app_tx.write_text('{"type":"USER_INPUT","content":"app"}\n', encoding="utf-8")
        ide_tx.write_text('{"type":"USER_INPUT","content":"ide"}\n', encoding="utf-8")
        now = time.time()
        os.utime(app_tx, (now - 60, now - 60))
        os.utime(ide_tx, (now, now))

        env_clean = {k: v for k, v in os.environ.items() if k not in ("ANTIGRAVITY_APP_DATA_DIR", "PLUGIN_DATA", "BILLION_CONTEXT_DATA")}
        with (
            mock.patch.dict(os.environ, env_clean, clear=True),
            mock.patch("pathlib.Path.home", return_value=fake_home),
            mock.patch.object(cw, "get_foreground_surface_app_data_dir", return_value=None),
        ):
            # 1) default_app_data_dir prefers the surface that actually has plugin_data/billion-context
            self.assertEqual(default_app_data_dir(), ide_dir)
            self.assertEqual(default_data_dir(), ide_dir / "plugin_data" / "billion-context")
            self.assertEqual(candidate_app_data_dirs(), [app_dir, ide_dir])

            # 2) chatbar_widget scans both antigravity and antigravity-ide brains and picks the newest session
            cw._BRAIN_SCAN_STATE.update(
                {"last_scan_mono": 0.0, "brain_sig": (), "newest_cid": None, "newest_tpath": None, "newest_brain_dir": None}
            )
            store = ACPStore(data_dir=default_data_dir())
            snap = cw.fetch_snapshot(store, force_scan=True)
            self.assertEqual(snap["conversation_id"], "ide-conv")
            sess = store.resolve_session("ide-conv")
            self.assertIsNotNone(sess)
            self.assertEqual(Path(sess["artifact_dir"]), ide_dir / "brain" / "ide-conv")

            # 3) Explicit ANTIGRAVITY_APP_DATA_DIR isolates candidate scanning strictly to that directory
            with mock.patch.dict(os.environ, {"ANTIGRAVITY_APP_DATA_DIR": str(app_dir)}, clear=False):
                self.assertEqual(candidate_app_data_dirs(), [app_dir])
                self.assertEqual(default_app_data_dir(), app_dir)
                self.assertEqual(cw._resolve_brain_dirs(), [app_dir / "brain"])
                cw._BRAIN_SCAN_STATE.update(
                    {"last_scan_mono": 0.0, "brain_sig": (), "newest_cid": None, "newest_tpath": None, "newest_brain_dir": None}
                )
                iso_store = ACPStore(data_dir=self.tmp_path / "iso_data")
                iso_snap = cw.fetch_snapshot(iso_store, force_scan=True)
                self.assertEqual(iso_snap["conversation_id"], "app-conv")
                self.assertEqual(Path(iso_store.resolve_session("app-conv")["artifact_dir"]), app_dir / "brain" / "app-conv")

            # 4) Verify no import-time env pollution remains when ANTIGRAVITY_APP_DATA_DIR is unset
            self.assertNotIn("ANTIGRAVITY_APP_DATA_DIR", os.environ)

    def test_v401_worker_bloat_wal_lessons_image_warn_and_doctor(self) -> None:
        import json
        import os
        import subprocess
        import sys
        import time
        from unittest import mock
        from core import composer_dispatch as cd
        from scripts import chatbar_widget as cw
        from scripts import hook_runner as hr

        store = ACPStore(data_dir=self.data_dir)
        guard = store.get_guard()
        cid = "conv-v401"
        ws_dir = self.tmp_path / "ws401"
        ws_dir.mkdir(parents=True, exist_ok=True)
        store.register_session(
            conversation_id=cid,
            transcript_path=str(self.tx_path),
            artifact_dir=str(self.tmp_path / "art401"),
            workspace_paths=[str(ws_dir)],
            cwd=str(ws_dir),
            model_name="gemini-4-neon-high",
        )
        ws_key = store.resolve_session(cid)["workspace_key"]

        # 1) bridge.py --serve persistent JSON-Lines worker handles multiple requests and errors cleanly
        bridge_py = Path(__file__).resolve().parent.parent / "plugin" / "sidecars" / "watchdog" / "bridge.py"
        req_lines = "\n".join([
            json.dumps({"id": 1, "action": "snapshot", "args": {"conversation_id": cid}, "data_dir": str(self.data_dir)}),
            json.dumps({"id": 2, "action": "unknown_action_xyz", "args": {}, "data_dir": str(self.data_dir)}),
            json.dumps({"id": 3, "action": "app_refresh_estimator", "args": {"conversation_id": cid}, "data_dir": str(self.data_dir)}),
        ]) + "\n"
        proc = subprocess.run(
            [sys.executable, str(bridge_py), "--serve"],
            input=req_lines,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=15,
            check=True,
        )
        replies = [json.loads(ln) for ln in proc.stdout.splitlines() if ln.strip()]
        self.assertEqual([r["id"] for r in replies], [1, 2, 3])
        self.assertTrue(replies[0]["ok"])
        self.assertFalse(replies[1]["ok"])
        self.assertTrue(replies[2]["ok"])

        # 2) CHECKPOINT post-dispatch verification
        cp_tx = self.tmp_path / "cp_verify.jsonl"
        cp_tx.write_text('{"type":"USER_INPUT","content":"hello"}\n', encoding="utf-8")
        before_n = cd.count_transcript_checkpoints(cp_tx)
        self.assertEqual(before_n, 0)
        res_fail = cd.verify_compact_checkpoint(cp_tx, before_n, wait_sec=0.15, poll_sec=0.05)
        self.assertFalse(res_fail["verified"])
        with cp_tx.open("a", encoding="utf-8") as f:
            f.write('{"type":"CHECKPOINT","content":"compacted"}\n')
        res_ok = cd.verify_compact_checkpoint(cp_tx, before_n, wait_sec=0.5, poll_sec=0.05)
        self.assertTrue(res_ok["verified"])
        self.assertEqual(res_ok["after"], 1)

        # 3) Bloat Top 5 + force_skeleton_paths pinned rule (strike 1 skeleton, strike 2 allow)
        big_py = ws_dir / "sample_mod.py"
        big_py.write_text("def alpha(x: int) -> int:\n    return x + 1\n" * 40, encoding="utf-8")
        store.record_tool_telemetry(
            conversation_id=cid,
            step_index=1,
            tool_name="read_file",
            approx_tokens=3200,
            summary=json.dumps({"Path": str(big_py)}),
        )
        top5 = guard.get_bloat_top5(cid)
        self.assertGreaterEqual(len(top5), 1)
        self.assertEqual(top5[0]["label"], "sample_mod.py")
        guard.add_force_skeleton_path(str(big_py))
        r1 = guard.evaluate_pre_read(cid, {"Path": str(big_py)})
        self.assertEqual(r1["decision"], "deny")
        self.assertIn("Pinned Skeleton Rule", r1["reason"])
        r2 = guard.evaluate_pre_read(cid, {"Path": str(big_py)})
        self.assertEqual(r2["decision"], "allow")
        guard.remove_force_skeleton_path(str(big_py))

        # 4) WAL history listing + rollback via bridge action
        edit_file_p = ws_dir / "wal_demo.py"
        edit_file_p.write_text("VALUE = 1\n", encoding="utf-8")
        ap_res = guard.apply_edits(
            edits=[{"path": str(edit_file_p), "hunks": [{"target": "VALUE = 1", "replacement": "VALUE = 99"}]}],
            cwd=str(ws_dir),
            conversation_id=cid,
        )
        self.assertTrue(ap_res["ok"])
        self.assertEqual(edit_file_p.read_text(encoding="utf-8"), "VALUE = 99\n")
        wal_list = guard.list_edit_wal(conversation_id=cid, limit=5)
        self.assertGreaterEqual(len(wal_list), 1)
        wid = wal_list[0]["wal_id"]
        rb = guard.rollback_apply_edits(wal_id=wid, conversation_id=cid)
        self.assertTrue(rb["ok"])
        self.assertEqual(edit_file_p.read_text(encoding="utf-8"), "VALUE = 1\n")

        # 5) Auto-Lessons capture on fail -> edit -> exit 0 loop
        hr.handle_post_tool_use(store, {
            "conversationId": cid,
            "workspacePaths": [str(ws_dir)],
            "cwd": str(ws_dir),
            "toolCall": {"name": "run_command", "args": {"CommandLine": "python -m unittest"}},
            "error": "AssertionError: boom",
        })
        hr.handle_post_tool_use(store, {
            "conversationId": cid,
            "workspacePaths": [str(ws_dir)],
            "cwd": str(ws_dir),
            "toolCall": {"name": "edit_file", "args": {"Path": str(edit_file_p)}},
        })
        hr.handle_post_tool_use(store, {
            "conversationId": cid,
            "workspacePaths": [str(ws_dir)],
            "cwd": str(ws_dir),
            "toolCall": {"name": "run_command", "args": {"CommandLine": "python -m unittest"}},
        })
        lessons = guard.list_auto_lessons(workspace_key=ws_key, limit=5)
        self.assertGreaterEqual(len(lessons), 1)
        self.assertIn("AssertionError", lessons[0]["symptom"])

        # 6) High-water (>150k) image read soft warning (allow + UI-only PreInvocation alert)
        img_p = ws_dir / "shot.png"
        img_p.write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00" * 32)
        with store._connect() as conn:
            conn.execute(
                "UPDATE sessions SET last_input_tokens = 160000, last_cache_read_tokens = 10000 WHERE conversation_id = ?",
                (cid,),
            )
        img_pre = hr.handle_pre_tool_use(store, {
            "conversationId": cid,
            "toolCall": {"name": "read_file", "args": {"Path": str(img_p)}},
        })
        self.assertEqual(img_pre.get("decision"), "allow")
        pre_inv = hr.handle_pre_invocation(store, {
            "conversationId": cid,
            "transcriptPath": str(self.tx_path),
            "workspacePaths": [str(ws_dir)],
            "cwd": str(ws_dir),
            "invocationNumber": 0,
        })
        ui_texts = json.dumps(pre_inv, ensure_ascii=False)
        self.assertIn("高水位读图提醒", ui_texts)

        # 7) Foreground exe -> surface app_data_dir mapping
        fake_home = self.tmp_path / "fg_home"
        (fake_home / ".gemini" / "antigravity-ide" / "brain").mkdir(parents=True)
        with mock.patch("pathlib.Path.home", return_value=fake_home):
            self.assertEqual(cw.resolve_app_data_dir_for_exe("Antigravity IDE.exe"), fake_home / ".gemini" / "antigravity-ide")
            self.assertIsNone(cw.resolve_app_data_dir_for_exe("chrome.exe"))

        # 8) Dashboard UI contains new panel IDs and switches
        ui_html = (Path(__file__).resolve().parent.parent / "plugin" / "ui" / "dashboard.html").read_text(encoding="utf-8")
        for elem_id in ("bloatTop5List", "walHistoryList", "lessonsList", "swAutoLessons", "swImageHighwaterWarn"):
            self.assertIn(elem_id, ui_html)

    def test_compact_dispatch_anti_loop_and_bg_task_guards(self) -> None:
        """Prevent infinite 10-min `/compact` re-dispatch & false-IDLE queueing during background tasks."""
        import os
        import scripts.hook_runner as hr

        store = ACPStore(data_dir=self.data_dir)
        guard = store.get_guard()
        guard.update_settings({
            "auto_compact": True,
            "auto_compact_dispatch": True,
            "auto_compact_threshold_pct": 80,
            "auto_compact_idle_sec": 10,
            "target_context_budget": 100000,
        })
        ws_dir = self.tmp_path / "ws_loop"
        ws_dir.mkdir(exist_ok=True)
        art_dir = self.tmp_path / "art_loop"
        art_dir.mkdir(exist_ok=True)
        tx = self.tmp_path / "tx_loop.jsonl"
        cid = "conv-anti-loop"

        def write_steps(steps: list[dict], age_sec: float = 30.0) -> None:
            tx.write_text("\n".join(json.dumps(s, ensure_ascii=False) for s in steps) + "\n", encoding="utf-8")
            old_t = time.time() - age_sec
            os.utime(tx, (old_t, old_t))

        base_steps = [
            {"step_index": 0, "type": "USER_INPUT", "content": "<USER_REQUEST>\nDo heavy task\n</USER_REQUEST>"},
            {"step_index": 1, "type": "PLANNER_RESPONSE", "model": "gemini-4-neon-high", "input_tokens": 5000, "cache_read_tokens": 90000, "output_tokens": 400, "content": "Done."},
        ]
        write_steps(base_steps)
        store.register_session(cid, transcript_path=str(tx), artifact_dir=str(art_dir), workspace_paths=[str(ws_dir)], cwd=str(ws_dir), model_name="gemini-4-neon-high")
        guard.update_lease(cid, phase="IDLE", workspace_key=str(ws_dir))
        now_t = time.time() + 100.0
        with store._connect() as conn:
            conn.execute("UPDATE watchdog_leases SET updated_wall_ts = ? WHERE conversation_id = ?", (now_t - 30.0, cid))

        # 1) Active background task blocks dispatch even if lease says IDLE
        bg_steps = base_steps + [
            {"step_index": 2, "type": "GENERIC", "content": "Created At: 2026-12-22T12:00:00+08:00\nTool is running as a background task with task id: conv-anti-loop/task-99\n"},
            {"step_index": 3, "type": "PLANNER_RESPONSE", "content": "Waiting for background task..."},
        ]
        write_steps(bg_steps)
        sent: list[str] = []
        r_bg = guard.tick_auto_compact(now_ts=now_t, dispatch_fn=lambda cmd: (sent.append(cmd) or {"dispatched": True}))
        self.assertEqual(r_bg["dispatched_compact"], [])
        self.assertEqual(guard.get_auto_compact_countdown(cid, now_ts=now_t)["state"], "background_task_running")

        # 2) Background task completes via SYSTEM_MESSAGE -> allowed again
        done_steps = bg_steps + [
            {"step_index": 4, "type": "SYSTEM_MESSAGE", "content": "[Message] sender=conv-anti-loop/task-99 content=Task id \"conv-anti-loop/task-99\" completed"},
            {"step_index": 5, "type": "PLANNER_RESPONSE", "content": "All done!"},
        ]
        write_steps(done_steps)

        # 3) Already-queued /compact USER_INPUT blocks re-dispatch
        write_steps(done_steps + [{"step_index": 6, "type": "USER_INPUT", "content": "<USER_REQUEST>\n/compact \n</USER_REQUEST>"}])
        r_q = guard.tick_auto_compact(now_ts=now_t, dispatch_fn=lambda cmd: (sent.append(cmd) or {"dispatched": True}))
        self.assertEqual(r_q["dispatched_compact"], [])
        self.assertEqual(guard.get_auto_compact_countdown(cid, now_ts=now_t)["state"], "compact_already_queued")

        # 4) Already-compacted CHECKPOINT at tail blocks re-dispatch even on stale pre-compact tokens
        cp_steps = done_steps + [{"step_index": 6, "type": "CHECKPOINT", "content": "# Resuming from a compaction"}]
        write_steps(cp_steps)
        r_cp = guard.tick_auto_compact(now_ts=now_t, dispatch_fn=lambda cmd: (sent.append(cmd) or {"dispatched": True}))
        self.assertEqual(r_cp["dispatched_compact"], [])
        self.assertIn(guard.get_auto_compact_countdown(cid, now_ts=now_t)["state"], ("below_threshold", "already_compacted"))
        self.assertEqual(guard.inspect_compact_dispatch_safety(cp_steps, tx, now_ts=now_t, eff_idle_sec=10)["reason"], "already_compacted")

        # 5) First real dispatch with unverified checkpoint trips circuit breaker; even +700s later does NOT loop!
        write_steps(done_steps)
        r_1 = guard.tick_auto_compact(
            now_ts=now_t,
            dispatch_fn=lambda cmd: (sent.append(cmd) or {"dispatched": True, "checkpoint_verify": {"verified": False}}),
        )
        self.assertEqual(r_1["dispatched_compact"], [cid])
        self.assertEqual(len(sent), 1)
        with store._connect() as conn:
            conn.execute("UPDATE watchdog_leases SET updated_wall_ts = ? WHERE conversation_id = ?", (now_t + 700.0 - 30.0, cid))
        r_2 = guard.tick_auto_compact(
            now_ts=now_t + 700.0,
            dispatch_fn=lambda cmd: (sent.append(cmd) or {"dispatched": True}),
        )
        self.assertEqual(r_2["dispatched_compact"], [])
        self.assertEqual(len(sent), 1)
        self.assertEqual(guard.get_auto_compact_countdown(cid, now_ts=now_t + 700.0)["state"], "circuit_broken")

        # 6) New real user turn + planner response unlocks dispatch cleanly
        next_steps = done_steps + [
            {"step_index": 6, "type": "USER_INPUT", "content": "<USER_REQUEST>\nContinue next feature\n</USER_REQUEST>"},
            {"step_index": 7, "type": "PLANNER_RESPONSE", "content": "Finished next feature."},
        ]
        write_steps(next_steps)
        r_3 = guard.tick_auto_compact(
            now_ts=now_t + 700.0,
            dispatch_fn=lambda cmd: (sent.append(cmd) or {"dispatched": True, "checkpoint_verify": {"verified": True}}),
        )
        self.assertEqual(r_3["dispatched_compact"], [cid])
        self.assertEqual(len(sent), 2)

        # 7) Fresh transcript mtime blocks dispatch when mtime check is enabled
        fresh_steps = next_steps + [
            {"step_index": 8, "type": "USER_INPUT", "content": "<USER_REQUEST>\nMore work\n</USER_REQUEST>"},
            {"step_index": 9, "type": "PLANNER_RESPONSE", "content": "Updated."},
        ]
        write_steps(fresh_steps, age_sec=1.0)
        os.environ["BILLION_CONTEXT_CHECK_MTIME"] = "1"
        try:
            r_fresh = guard.tick_auto_compact(
                now_ts=time.time(),
                dispatch_fn=lambda cmd: (sent.append(cmd) or {"dispatched": True}),
            )
        finally:
            os.environ.pop("BILLION_CONTEXT_CHECK_MTIME", None)
        self.assertEqual(r_fresh["dispatched_compact"], [])

        # 8) Stop hook with continuationActive=True keeps phase TOOL_RUNNING (never drops to false IDLE)
        hr.handle_stop(store, {
            "conversationId": cid,
            "transcriptPath": str(tx),
            "workspacePaths": [str(ws_dir)],
            "cwd": str(ws_dir),
            "continuationActive": True,
        })
        ws_after = next(s for s in guard.list_watchdog_sessions() if s["conversation_id"] == cid)
        self.assertEqual(ws_after["raw_phase"], "TOOL_RUNNING")
        self.assertIn("continuation_active", ws_after["detail"])

    def test_keepalive_stale_last_user_input_no_loop_no_rehydrate(self) -> None:
        """Stale `lastUserInput='/compact'` on keepalive/system wakeups must NEVER reset keepalive_count or re-inject rehydration."""
        import scripts.hook_runner as hr

        store = ACPStore(data_dir=self.data_dir)
        guard = store.get_guard()
        cid = "conv-ka-stale-user"
        ws_dir = self.tmp_path / "ws_ka_stale"
        ws_dir.mkdir(exist_ok=True)
        art_dir = self.tmp_path / "art_ka_stale"
        art_dir.mkdir(exist_ok=True)
        tx = self.tmp_path / "tx_ka_stale.jsonl"
        steps = [
            {"step_index": 0, "type": "USER_INPUT", "content": "<USER_REQUEST>\nDo task\n</USER_REQUEST>"},
            {"step_index": 1, "type": "PLANNER_RESPONSE", "model": "gemini-helium-high", "input_tokens": 5000, "cache_read_tokens": 120000},
            {"step_index": 2, "type": "USER_INPUT", "content": "<USER_REQUEST>\n/compact\n</USER_REQUEST>"},
            {"step_index": 3, "type": "CHECKPOINT", "content": "# Resuming from a compaction"},
        ]
        tx.write_text("\n".join(json.dumps(s) for s in steps) + "\n", encoding="utf-8")
        store.register_session(cid, transcript_path=str(tx), artifact_dir=str(art_dir), workspace_paths=[str(ws_dir)], cwd=str(ws_dir), model_name="gemini-helium-high")
        store.pin(
            title="Rule invariant",
            content="Important invariant",
            conversation_id=cid,
            scope="workspace",
            category="rule",
        )

        # 1) Real manual /compact turn records user step 2 and rehydrates ONCE
        r1 = hr.handle_pre_invocation(store, {
            "conversationId": cid,
            "transcriptPath": str(tx),
            "artifactDirectoryPath": str(art_dir),
            "workspacePaths": [str(ws_dir)],
            "cwd": str(ws_dir),
            "modelName": "gemini-helium-high",
            "invocationNum": 0,
            "lastUserInput": "/compact",
        })
        self.assertTrue(any("<acp-memory-rehydration" in json.dumps(s) for s in r1.get("injectSteps", [])))

        # Commit rehydration step 4 (matching Antigravity transcript behavior)
        steps.append({"step_index": 4, "type": "SYSTEM_MESSAGE", "content": "<acp-memory-rehydration conversation_id=\"conv-ka-stale-user\">ok</acp-memory-rehydration>"})
        tx.write_text("\n".join(json.dumps(s) for s in steps) + "\n", encoding="utf-8")

        # 2) Simulate Watchdog keepalive ping setting keepalive_count=1, last_keepalive_ts=now
        now_t = time.time()
        with store._connect() as conn:
            conn.execute(
                "UPDATE watchdog_leases SET phase='IDLE', keepalive_count=1, last_keepalive_ts=? WHERE conversation_id=?",
                (now_t, cid),
            )

        # 3) Antigravity triggers PreInvocation for the keepalive ping WITH STALE lastUserInput='/compact'!
        r_ka = hr.handle_pre_invocation(store, {
            "conversationId": cid,
            "transcriptPath": str(tx),
            "artifactDirectoryPath": str(art_dir),
            "workspacePaths": [str(ws_dir)],
            "cwd": str(ws_dir),
            "modelName": "gemini-helium-high",
            "invocationNum": 0,
            "lastUserInput": "/compact",
        })
        self.assertEqual(r_ka, {})
        ws_ka = next(s for s in guard.list_watchdog_sessions() if s["conversation_id"] == cid)
        self.assertEqual(ws_ka["keepalive_count"], 1)

        # 4) Even 2 hours later (outside 90s window), stale lastUserInput='/compact' on same step 2 must NOT reset or rehydrate!
        with store._connect() as conn:
            conn.execute("UPDATE watchdog_leases SET last_keepalive_ts=? WHERE conversation_id=?", (now_t - 7200.0, cid))
        r_stale = hr.handle_pre_invocation(store, {
            "conversationId": cid,
            "transcriptPath": str(tx),
            "artifactDirectoryPath": str(art_dir),
            "workspacePaths": [str(ws_dir)],
            "cwd": str(ws_dir),
            "modelName": "gemini-helium-high",
            "invocationNum": 0,
            "lastUserInput": "/compact",
        })
        self.assertFalse(any("<acp-memory-rehydration" in json.dumps(s) for s in r_stale.get("injectSteps", [])))
        ws_stale = next(s for s in guard.list_watchdog_sessions() if s["conversation_id"] == cid)
        self.assertEqual(ws_stale["keepalive_count"], 1)

        # 5) Genuine NEW user input step 5 resets keepalive_count cleanly to 0
        steps.append({"step_index": 5, "type": "USER_INPUT", "content": "<USER_REQUEST>\nContinue next feature\n</USER_REQUEST>"})
        tx.write_text("\n".join(json.dumps(s) for s in steps) + "\n", encoding="utf-8")
        hr.handle_pre_invocation(store, {
            "conversationId": cid,
            "transcriptPath": str(tx),
            "artifactDirectoryPath": str(art_dir),
            "workspacePaths": [str(ws_dir)],
            "cwd": str(ws_dir),
            "modelName": "gemini-helium-high",
            "invocationNum": 0,
            "lastUserInput": "Continue next feature",
        })
        ws_new = next(s for s in guard.list_watchdog_sessions() if s["conversation_id"] == cid)
        self.assertEqual(ws_new["keepalive_count"], 0)

    def test_v41_roadmap_01_to_09_comprehensive(self) -> None:
        import base64
        import gzip
        import io
        import os
        import re
        from contextlib import redirect_stdout
        from unittest import mock
        import bili
        from core.acp_store import pack_memory
        from core.handoff_export import export_handoff_bundle
        from server import mcp_server as ms
        from sidecars.watchdog import bridge as br

        ws = self.tmp_path / "roadmap_ws"
        ws.mkdir(parents=True, exist_ok=True)
        other_ws = self.tmp_path / "other_ws"
        other_ws.mkdir(parents=True, exist_ok=True)
        data_dir = self.tmp_path / "roadmap_data"
        store = ACPStore(data_dir=data_dir)
        guard = store.get_guard()

        # --- Task 01: Strict session isolation for WAL list & rollback ---
        f1 = ws / "alpha.txt"
        f2 = ws / "beta.txt"
        f1.write_text("line1\nline2\n", encoding="utf-8")
        f2.write_text("keep\n", encoding="utf-8")
        res_a = guard.apply_edits(
            edits=[
                {"path": "alpha.txt", "target": "line2", "replacement": "line2_ai"},
                {"path": "new_file.txt", "create": "created_by_ai\n"},
            ],
            cwd=str(ws),
            conversation_id="conv-A",
        )
        self.assertTrue(res_a["ok"], res_a)
        wid_a = res_a["rollback_id"]
        self.assertEqual(len(guard.list_edit_wal(conversation_id="conv-A", scope="session")), 1)
        self.assertEqual(guard.list_edit_wal(conversation_id="conv-B", scope="session"), [])
        self.assertEqual(guard.list_edit_wal(conversation_id="", scope="session"), [])
        self.assertEqual(guard.list_edit_wal(conversation_id="__empty__", scope="session"), [])
        self.assertEqual(len(guard.list_edit_wal(conversation_id=None, scope="global")), 1)
        self.assertEqual(store.get_estimator_snapshot(conversation_id="__empty__")["wal_history"], [])

        # Cross-session rollback & wrong workspace & unscoped CLI rejected with 0 writes
        rb_cross = guard.rollback_apply_edits(wal_id=wid_a, conversation_id="conv-B")
        self.assertFalse(rb_cross["ok"])
        self.assertEqual(rb_cross["error_code"], "scope_mismatch")
        rb_ws = guard.rollback_apply_edits(wal_id=wid_a, conversation_id="conv-A", workspace_root=str(other_ws))
        self.assertFalse(rb_ws["ok"])
        self.assertEqual(rb_ws["error_code"], "scope_mismatch")
        rb_cli = guard.rollback_apply_edits(wal_id=wid_a, conversation_id=None, workspace_root=None)
        self.assertFalse(rb_cli["ok"])
        self.assertEqual(rb_cli["error_code"], "scope_required")
        self.assertEqual(f1.read_text(encoding="utf-8"), "line1\nline2_ai\n")
        self.assertFalse(guard.list_edit_wal(conversation_id="conv-A")[0]["rolled_back"])

        # --- Task 02: Read-only preview, conflict detection, legacy copy-aside, mid-batch failure ---
        pv_ok = guard.preview_rollback_apply_edits(wal_id=wid_a, conversation_id="conv-A")
        self.assertTrue(pv_ok["ok"])
        self.assertTrue(pv_ok["can_rollback"])
        self.assertEqual(pv_ok["summary"]["restore_count"], 1)
        self.assertEqual(pv_ok["summary"]["delete_count"], 1)

        # Modify created file after preview -> whole batch must abort
        (ws / "new_file.txt").write_text("user_edited_new\n", encoding="utf-8")
        pv_conf = guard.preview_rollback_apply_edits(wal_id=wid_a, conversation_id="conv-A")
        self.assertFalse(pv_conf["can_rollback"])
        self.assertTrue(pv_conf["has_conflicts"])
        self.assertEqual(pv_conf["summary"]["changed_count"], 1)
        rb_conf = guard.rollback_apply_edits(wal_id=wid_a, conversation_id="conv-A")
        self.assertFalse(rb_conf["ok"])
        self.assertEqual(rb_conf["error_code"], "conflict_detected")
        self.assertEqual(f1.read_text(encoding="utf-8"), "line1\nline2_ai\n")
        self.assertEqual((ws / "new_file.txt").read_text(encoding="utf-8"), "user_edited_new\n")

        # Restore created content so conflict clears, then simulate mid-batch unlink failure
        (ws / "new_file.txt").write_bytes(b"created_by_ai\n")
        orig_unlink = Path.unlink
        def _fail_new_unlink(self_p: Path, *a: Any, **kw: Any) -> None:
            if self_p.name == "new_file.txt":
                raise PermissionError("locked for test")
            return orig_unlink(self_p, *a, **kw)
        with mock.patch.object(Path, "unlink", _fail_new_unlink):
            rb_fail = guard.rollback_apply_edits(wal_id=wid_a, conversation_id="conv-A")
        self.assertFalse(rb_fail["ok"])
        self.assertEqual(rb_fail["error_code"], "rollback_failed")
        self.assertEqual(f1.read_text(encoding="utf-8"), "line1\nline2_ai\n")  # compensated!
        self.assertFalse(guard.list_edit_wal(conversation_id="conv-A")[0]["rolled_back"])

        # Real clean rollback restores alpha.txt and deletes new_file.txt byte-for-byte
        rb_good = guard.rollback_apply_edits(wal_id=wid_a, conversation_id="conv-A")
        self.assertTrue(rb_good["ok"], rb_good)
        self.assertEqual(f1.read_text(encoding="utf-8"), "line1\nline2\n")
        self.assertFalse((ws / "new_file.txt").exists())
        self.assertFalse(guard.rollback_apply_edits(wal_id=wid_a, conversation_id="conv-A")["ok"])

        # Legacy snapshot without after_sha256 -> blocks overwrite, allows save_rollback_copy
        leg_entries = [{
            "path": str(f1).replace("\\", "/"),
            "rel": "alpha.txt",
            "existed": True,
            "orig_mode": 0o644,
            "orig_b64": base64.b64encode(b"legacy_orig").decode("ascii"),
        }]
        with store._connect() as conn:
            conn.execute(
                "INSERT INTO edit_wal (wal_id, conversation_id, workspace_root, files_json, payload_gzip, rolled_back, created_at, status, items_json) VALUES (?, ?, ?, ?, ?, 0, ?, 'legacy', '')",
                ("wal_legacy_1", "conv-A", str(ws), '["alpha.txt"]', gzip.compress(json.dumps(leg_entries).encode("utf-8")), "2026-01-01T00:00:00+00:00"),
            )
        pv_leg = guard.preview_rollback_apply_edits(wal_id="wal_legacy_1", conversation_id="conv-A")
        self.assertTrue(pv_leg["is_legacy"])
        self.assertFalse(pv_leg["can_rollback"])
        rb_leg = guard.rollback_apply_edits(wal_id="wal_legacy_1", conversation_id="conv-A")
        self.assertEqual(rb_leg["error_code"], "legacy_snapshot")
        cp_leg = guard.save_rollback_copy(wal_id="wal_legacy_1", conversation_id="conv-A")
        self.assertTrue(cp_leg["ok"])
        self.assertEqual((Path(cp_leg["backup_dir"]) / "alpha.txt").read_bytes(), b"legacy_orig")
        self.assertEqual(f1.read_text(encoding="utf-8"), "line1\nline2\n")  # untouched!

        # --- Task 03: WAL failure aborts before write, best_effort skips stale, write vs verify ---
        with mock.patch.object(guard, "_record_edit_wal", side_effect=RuntimeError("disk full")):
            res_wal_fail = guard.apply_edits(
                edits=[{"path": "alpha.txt", "target": "line2", "replacement": "NO_TOUCH"}],
                cwd=str(ws),
                conversation_id="conv-A",
            )
        self.assertFalse(res_wal_fail["ok"])
        self.assertEqual(res_wal_fail["error_code"], "wal_commit_failed")
        self.assertEqual(f1.read_text(encoding="utf-8"), "line1\nline2\n")

        # Mid-batch strict write failure on 2nd file compensates 1st and marks WAL aborted
        f3 = ws / "gamma.txt"
        f3.write_text("g1\n", encoding="utf-8")
        orig_replace = os.replace
        def _fail_gamma(src: str, dst: str) -> None:
            if Path(dst).name == "gamma.txt":
                raise PermissionError("busy gamma")
            return orig_replace(src, dst)
        with mock.patch("os.replace", side_effect=_fail_gamma):
            res_mid = guard.apply_edits(
                edits=[
                    {"path": "beta.txt", "target": "keep", "replacement": "changed"},
                    {"path": "gamma.txt", "target": "g1", "replacement": "g2"},
                ],
                cwd=str(ws),
                conversation_id="conv-A",
            )
        self.assertFalse(res_mid["ok"])
        self.assertEqual(res_mid["stage"], "write")
        self.assertEqual(res_mid["files_modified"], 0)
        self.assertEqual(f2.read_text(encoding="utf-8"), "keep\n")
        self.assertEqual(f3.read_text(encoding="utf-8"), "g1\n")

        # Verify failure distinguished from write failure
        res_vfail = guard.apply_edits(
            edits=[{"path": "beta.txt", "target": "keep", "replacement": "kept_v2"}],
            cwd=str(ws),
            conversation_id="conv-A",
            verify=f'"{sys.executable}" -c "import sys; sys.exit(2)"',
        )
        self.assertTrue(res_vfail.get("verify_failed"))
        self.assertEqual(res_vfail.get("stage"), "verify")
        self.assertEqual(res_vfail["files_modified"], 1)

        # --- Task 04: Dual-surface action parity contract ---
        ui_html = (PLUGIN_DIR / "ui" / "dashboard.html").read_text(encoding="utf-8")
        ui_actions = set(re.findall(r'callBackendAction\("(app_[a-z_]+)"', ui_html))
        mcp_tools = {t["name"] for t in ms.TOOLS_SPEC}
        self.assertTrue(ui_actions, "Expected callBackendAction app_* references")
        for act in sorted(ui_actions):
            self.assertIn(act, mcp_tools, f"Missing MCP tool for dashboard action: {act}")
        # Verify both bridge & MCP return matching preview action_result
        store.register_session("conv-A", transcript_path=None, cwd=str(ws))
        b_pv = br.handle_action(store, "app_preview_rollback", {"conversation_id": "conv-A", "wal_id": res_vfail["rollback_id"]})
        m_pv = ms._handle_tool_call(store, "app_preview_rollback", {"conversation_id": "conv-A", "wal_id": res_vfail["rollback_id"]})["structuredContent"]
        self.assertEqual(b_pv["action_result"]["summary"], m_pv["action_result"]["summary"])

        # --- Task 05: Pure `pack_memory` priority & boundary invariants ---
        sample_sec = {
            "conversation_id": "conv-pack",
            "goal": [{"id": "cp1", "text": "交付全部 9 项优化任务 🚀"}],
            "next_steps": [{"id": "ns1", "text": "运行完整测试并验证 ✅"}],
            "pins": [{"id": "p1", "text": "超长固定约束 " + ("不要破坏兼容性。" * 120)}],
            "blocks": [{"id": f"b{i}", "text": f"历史块 {i} " + ("细节摘要内容。" * 40)} for i in range(14)],
            "meta": {"blocks_total": 14, "pins_total": 1, "vault_sources": 3},
        }
        p0 = pack_memory(sample_sec, max_chars=0)
        self.assertTrue(p0["skipped"])
        self.assertEqual(p0["chars"], 0)
        for cap in (1000, 6000):
            pk = pack_memory(sample_sec, max_chars=cap)
            self.assertFalse(pk["skipped"])
            self.assertLessEqual(pk["chars"], cap)
            self.assertTrue(pk["text"].endswith("</acp-memory-rehydration>"))
            self.assertIn("Recovery Protocol:", pk["text"])
            self.assertIn("交付全部 9 项优化任务 🚀", pk["text"])
            self.assertEqual(pk["text"], pack_memory(sample_sec, max_chars=cap)["text"])

        # --- Task 06: Read-only compact preview & attempt receipts ---
        tx_c = ws / "tx_compact.jsonl"
        tx_c.write_text('{"step_index":0,"type":"USER_INPUT","content":"hi"}\n', encoding="utf-8")
        store.register_session("conv-C", transcript_path=str(tx_c), cwd=str(ws))
        pv_before_cps = len(store.list_checkpoints(limit=10))
        pv_cmp = store.preview_compact("conv-C", max_chars=1500)
        self.assertTrue(pv_cmp["ok"])
        self.assertTrue(pv_cmp["read_only"])
        self.assertEqual(len(store.list_checkpoints(limit=10)), pv_before_cps)

        att = guard.record_compact_attempt(
            conversation_id="conv-C", source="manual", pre_tokens=100000, checkpoint_id="cp1",
            transcript_path=str(tx_c), dispatched=True, dispatch_result={"method": "uia"}, now_ts=1000.0,
        )
        # Cross-session event does not affect conv-C
        guard.update_compact_attempt_events("conv-OTHER", transcript_path=str(tx_c), now_ts=1020.0)
        self.assertEqual(guard.list_compact_attempts("conv-C")[0]["stage"], "dispatched")
        # Timeout marks timeout without auto-resend
        guard.update_compact_attempt_events("conv-C", transcript_path=str(tx_c), now_ts=1200.0)
        self.assertEqual(guard.list_compact_attempts("conv-C")[0]["stage"], "timeout")
        # Delayed CHECKPOINT updates the original attempt!
        tx_c.write_text(
            '{"step_index":0,"type":"USER_INPUT","content":"hi"}\n'
            '{"step_index":1,"type":"CHECKPOINT","content":"compacted"}\n',
            encoding="utf-8",
        )
        guard.update_compact_attempt_events("conv-C", transcript_path=str(tx_c), post_tokens=22000, now_ts=1210.0)
        upd_att = guard.list_compact_attempts("conv-C")[0]
        self.assertEqual(upd_att["attempt_id"], att["attempt_id"])
        self.assertEqual(upd_att["stage"], "checkpoint_observed")
        self.assertEqual(upd_att["delta_tokens"], -78000)
        self.assertFalse(upd_att["model_read_confirmed"])

        # --- Task 07: Cross-AI handoff export ---
        no_cp = export_handoff_bundle(store, "conv-NO-CP", write=False)
        self.assertEqual(no_cp["error_code"], "no_checkpoint")
        store.create_checkpoint(
            conversation_id="conv-C",
            current_goal="完成交接包导出 sk-1234567890abcdef123456 位于 " + str(ws / "alpha.txt"),
            next_steps=["验证 context.json"],
            write_artifact=False,
        )
        out_cn = ws / "中文交接包"
        pv_he = export_handoff_bundle(store, "conv-C", out_dir=out_cn, write=False)
        self.assertTrue(pv_he["ok"])
        self.assertFalse(out_cn.exists())
        self.assertNotIn("sk-1234567890abcdef123456", pv_he["markdown_preview"])
        self.assertIn("alpha.txt", pv_he["markdown_preview"])
        wr_he = export_handoff_bundle(store, "conv-C", out_dir=out_cn, write=True)
        self.assertTrue(wr_he["ok"])
        self.assertTrue((out_cn / "HANDOFF.md").is_file())
        self.assertTrue((out_cn / "context.json").is_file())
        # Refuse overwrite
        wr_dup = export_handoff_bundle(store, "conv-C", out_dir=out_cn, write=True)
        self.assertEqual(wr_dup["error_code"], "output_exists")

        # --- Task 08: Dashboard anti-stale & adaptive polling markers ---
        for tok in ("sessionEpoch", "computeStabilitySig", "MAX_POLL_MS = 6000", "resetPollBackoff", "walPreviewBox", "compactReceiptStrip"):
            self.assertIn(tok, ui_html)

        # --- Task 09: Version single-source consistency & doctor JSON ---
        src_ver = json.loads((PLUGIN_DIR / "plugin.json").read_text(encoding="utf-8"))["version"]
        sc_ver = json.loads((PLUGIN_DIR / "sidecars" / "watchdog" / "package.json").read_text(encoding="utf-8"))["version"]
        self.assertEqual(src_ver, sc_ver)
        self.assertIn(f"V{src_ver.split('.')[0]}", ui_html)
        self.assertIn(f'version: "{src_ver}"', ui_html)
        self.assertIn(f"V{src_ver.split('.')[0]}", (PLUGIN_DIR / "rules" / "AGENTS.md").read_text(encoding="utf-8"))
        self.assertIn(f"V{src_ver.split('.')[0]}", (ROOT_DIR / "README.md").read_text(encoding="utf-8"))
        self.assertIn(f"V{src_ver.split('.')[0]}", (PLUGIN_DIR / "README.md").read_text(encoding="utf-8"))
        self.assertIn(f"## V{src_ver.split('.')[0]}", (ROOT_DIR / "CHANGELOG.md").read_text(encoding="utf-8"))

        fake_installed = self.tmp_path / "old_installed"
        fake_installed.mkdir()
        (fake_installed / "plugin.json").write_text('{"version":"4.0.0"}', encoding="utf-8")
        buf = io.StringIO()
        with mock.patch.object(bili.installer, "TARGET_DIR", fake_installed), redirect_stdout(buf):
            bili.cmd_doctor(store, as_json=True, workspace=str(ws))
        doc = json.loads(buf.getvalue())
        self.assertEqual(doc["source_version"], src_ver)
        self.assertEqual(doc["installed_version"], "4.0.0")
        self.assertTrue(doc["version_mismatch"])

    def test_v42_council_option_c_fixes(self) -> None:
        """Regression suite for AI Council Option C (v4.2.0) fixes & Codex counterexamples."""
        from core.acp_store import ACPStore
        from core.handoff_export import redact_sensitive_text
        from core.smart_compressor import build_extractive_episode_fold
        import sys as _sys

        data_dir = self.tmp_path / "v42_db"
        s1 = ACPStore(data_dir=data_dir)
        cid = "conv_v42_main"
        tx = self.tmp_path / "v42_tx.jsonl"
        steps = [
            {"step_index": 0, "type": "USER_INPUT", "content": "铁律：全程只读分析，禁止写盘"},
            {"step_index": 1, "type": "PLANNER_RESPONSE", "content": "收到，全程只读分析。"},
            {"step_index": 2, "type": "USER_INPUT", "content": "先修改模块 A 的配置 OLD_A"},
            {"step_index": 3, "type": "PLANNER_RESPONSE", "content": "正在准备修改模块 A。"},
            {"step_index": 4, "type": "USER_INPUT", "content": "铁律：必须先修改模块 A 的参数"},
            {"step_index": 5, "type": "PLANNER_RESPONSE", "content": "准备修改 A 参数。"},
            {"step_index": 6, "type": "USER_INPUT", "content": "改口：不要改 A 了，只排查模块 B 的报错 NEW_B"},
            {"step_index": 7, "type": "PLANNER_RESPONSE", "content": "收到，转向只排查模块 B。"},
        ]
        tx.write_text("\n".join(json.dumps(x, ensure_ascii=False) for x in steps), encoding="utf-8")
        with s1._connect() as c:
            c.execute(
                "INSERT INTO sessions (conversation_id, transcript_path, context_window, physical_window, last_nudge_tier, urgent_nudge_counter) "
                "VALUES (?, ?, 100000, 512000, 'SOFT', 2)",
                (cid, str(tx)),
            )
            c.execute(
                "INSERT INTO checkpoints (checkpoint_id, conversation_id, workspace_key, reason, current_goal, next_steps, packet_markdown, created_at) "
                "VALUES (?, ?, '', 'old', '先修改模块 A 的配置 OLD_A', '[]', 'old', '2026-12-27T00:00:00+00:00')",
                ("cp_old_a", cid),
            )
        s1.get_guard().update_settings({"target_context_budget": 0})

        # 1) Small window budget survives reopen (no silent reset to 512K)
        s2 = ACPStore(data_dir=data_dir)
        with s2._connect() as c:
            row = c.execute(
                "SELECT context_window, last_nudge_tier, urgent_nudge_counter FROM sessions WHERE conversation_id = ?",
                (cid,),
            ).fetchone()
        self.assertEqual(int(row["context_window"]), 100000)
        self.assertEqual(str(row["last_nudge_tier"]), "SOFT")
        self.assertEqual(int(row["urgent_nudge_counter"]), 2)
        self.assertEqual(int(s2.get_status(cid, detail="compact")["telemetry"]["effective_budget_tokens"]), 100000)

        # 2) Mixed test output must NOT clear unresolved_errors; latest user turn & conclusion kept
        mixed_steps = steps + [
            {"step_index": 8, "type": "GENERIC", "content": "AssertionError: boom\nTraceback (most recent call last):\n2 passed, 1 failed"},
        ]
        hv = s2.harvest_step_metadata(mixed_steps)
        fold = build_extractive_episode_fold(mixed_steps, hv, 4000, "s00000..s00008")
        self.assertIn("NEW_B", fold["summary"])
        self.assertIn("只排查模块 B", fold["summary"])
        self.assertTrue(any("AssertionError" in e or "Traceback" in e for e in fold["open_questions"]))

        # 3) set_session_keepalive_mode preserves busy phase (TOOL_RUNNING / LLM_INFLIGHT)
        g2 = s2.get_guard()
        for busy_phase in ("TOOL_RUNNING", "LLM_INFLIGHT"):
            g2.update_lease(cid, phase=busy_phase, detail="busy")
            g2.set_session_keepalive_mode(cid, "off")
            with s2._connect() as c:
                lrow = c.execute("SELECT phase, keepalive_mode FROM watchdog_leases WHERE conversation_id = ?", (cid,)).fetchone()
            self.assertEqual(str(lrow["phase"]), busy_phase)
            self.assertEqual(str(lrow["keepalive_mode"]), "off")

        # 4) WAL ID uniqueness within same ms & delayed CHECKPOINT circuit-breaker self-heal
        wids = {g2._record_edit_wal(cid, str(self.tmp_path), []) for _ in range(10)}
        self.assertEqual(len(wids), 10)
        cb_before = g2.inspect_compact_dispatch_safety(
            steps,
            str(tx),
            now_ts=time.time(),
            prev_state={"ts": time.time(), "last_real_activity_idx": 7, "last_checkpoint_count": 0, "last_verified": False, "fail_streak": 2},
            check_file_mtime=False,
        )
        self.assertEqual(cb_before["reason"], "circuit_broken")
        steps_with_cp = steps + [{"step_index": 8, "type": "CHECKPOINT", "content": "done"}]
        cb_after = g2.inspect_compact_dispatch_safety(
            steps_with_cp,
            str(tx),
            now_ts=time.time(),
            prev_state={"ts": time.time(), "last_real_activity_idx": 7, "last_checkpoint_count": 0, "last_verified": False, "fail_streak": 2},
            check_file_mtime=False,
        )
        self.assertNotEqual(cb_after["reason"], "circuit_broken")

        # 5) Rehydration matrix (800/1200/2000/6000) keeps NEW_B + READ_ONLY & flags OLD_A [historical]
        s2.pin(title="[只读铁律]", content="READ_ONLY 全程只读禁止写盘 " + "x" * 90, conversation_id=cid, scope="conversation", category="auto_rule", step_ref=0)
        s2.pin(title="[自动目标]", content="铁律：必须先修改模块 A 的参数", conversation_id=cid, scope="conversation", category="auto_goal", step_ref=4)
        for i in range(6):
            s2.pin(title=f"[Pin{i}]", content=f"rule_{i} " + "y" * 115, conversation_id=cid, scope="conversation", category="manual", step_ref=1)
        for b in (800, 1200, 2000, 6000):
            txt = s2.build_memory_rehydration_block(cid, max_chars=b)
            self.assertIn("NEW_B", txt, f"NEW_B missing at budget={b}")
            self.assertIn("READ_ONLY", txt, f"READ_ONLY missing at budget={b}")
            self.assertIn("[historical]", txt, f"[historical] missing at budget={b}")
        pv = s2.preview_compact(cid, max_chars=2000)
        self.assertTrue(pv["latest_request_present"])
        self.assertTrue(len(pv["conflicts"]) >= 1)

        # 6) Handoff redaction covers JWT, github_pat_, xoxb-, Basic, DB URI
        secret_sample = (
            "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.SflKxwRJSMeKKF2QT4fwpMeJf36POk6yJV_adQssw5c "
            "github_pat_11ABCDE1234567890abcdef "
            "xoxb-1234567890-1234567890-abcdef "
            "Basic dXNlcjpzZWNyZXRwYXNz "
            "postgres://admin:supersecret@db.internal:5432/prod"
        )
        red, cnt = redact_sensitive_text(secret_sample)
        self.assertGreaterEqual(cnt, 5)
        for leak in ("supersecret", "github_pat_", "xoxb-", "SflKxwRJSMeKKF2", "dXNlcjpzZWNyZXRwYXNz"):
            self.assertNotIn(leak, red)

        # 7) Dual-watchdog shared cycle lock & bridge max_pings parity
        from core.guard_engine import acquire_nonblocking_file_lock, release_nonblocking_file_lock
        held = acquire_nonblocking_file_lock(data_dir / ".watchdog_cycle.lock")
        self.assertIsNotNone(held)
        try:
            skipped = g2.run_watchdog_cycle(worker_id="mcp:watchdog")
            self.assertEqual(skipped.get("status"), "skipped_locked")
        finally:
            release_nonblocking_file_lock(held)

        sc_dir = str(PLUGIN_DIR / "sidecars" / "watchdog")
        if sc_dir not in _sys.path:
            _sys.path.insert(0, sc_dir)
        import bridge
        bridge.handle_action(s2, "app_set_keepalive", {"conversation_id": cid, "mode": "auto", "max_pings": 7})
        self.assertEqual(int(g2.get_settings()["keepalive_max_pings"]), 7)

        # 8) Fast-skip PostToolUse ignores noisy UI tools without loading DB
        from scripts.hook_runner import _is_fast_skip_post_tool
        self.assertTrue(_is_fast_skip_post_tool({"hookEventName": "PostToolUse", "toolName": "update_focus"}))
        self.assertFalse(_is_fast_skip_post_tool({"hookEventName": "PostToolUse", "toolName": "read_file"}))
        self.assertFalse(_is_fast_skip_post_tool({"hookEventName": "PostToolUse", "toolName": "billion-context_acp_apply_edits"}))


if __name__ == "__main__":
    unittest.main()

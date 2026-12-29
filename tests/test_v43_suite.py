"""Comprehensive isolated unit & integration tests for Billion Context Studio v4.4.1 (R1-R12)."""

from __future__ import annotations

import base64
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
PLUGIN = ROOT / "plugin"
if str(PLUGIN) not in sys.path:
    sys.path.insert(0, str(PLUGIN))
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.acp_store import ACPStore, estimate_tokens, estimate_tokens_calibrated, pack_memory  # noqa: E402
from core.composer_dispatch import dispatch_composer_compact, notify_compact_ready  # noqa: E402
from core.cost_model import (  # noqa: E402
    calibrate_token_ratio,
    estimate_usage_cost,
    load_pricing_table,
    resolve_model_pricing,
)
from core.error_journal import clear_recent_errors, read_recent_errors, record_silent_error  # noqa: E402
from core.eval_harness import run_eval_harness  # noqa: E402
from core.global_lessons import GlobalLessonsStore  # noqa: E402
from core.llm_distill import maybe_distill_epoch_llm  # noqa: E402


class TestV43Suite(unittest.TestCase):
    def test_r1_cli_filter_min_net_savings(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            # 2401B vs max 2400B -> saved=1B < min_saved=256B -> verbatim passthrough, no footer
            prefix = '& ' if os.name == 'nt' else ''
            cmd_small = f'{prefix}"{sys.executable}" -c "import sys; sys.stdout.write(\'X\'*2401)"'
            b64_small = base64.b64encode(cmd_small.encode("utf-8")).decode("ascii")
            res_small = subprocess.run(
                [sys.executable, str(PLUGIN / "scripts" / "cli_filter.py"), "--data-dir", td, "--cid", "r1_small", "--max-bytes", "2400", "--cmd-b64", b64_small],
                capture_output=True, text=True, encoding="utf-8", env={**os.environ, "PYTHONUTF8": "1"}, timeout=20,
            )
            self.assertEqual(res_small.returncode, 0)
            self.assertNotIn("Billion-Context CLI Guard:", res_small.stdout)
            self.assertGreaterEqual(len(res_small.stdout.encode("utf-8")), 2401)
            self.assertLessEqual(len(res_small.stdout.encode("utf-8")), 2405)

            # Large noisy output (12000B) -> net saving far exceeds 256B -> compressed with footer
            cmd_big = f'{prefix}"{sys.executable}" -c "import sys; print(\'\\n\'.join(f\'line-{{i:04d}}-payload-data\' for i in range(600)))"'
            b64_big = base64.b64encode(cmd_big.encode("utf-8")).decode("ascii")
            res_big = subprocess.run(
                [sys.executable, str(PLUGIN / "scripts" / "cli_filter.py"), "--data-dir", td, "--cid", "r1_big", "--max-bytes", "2400", "--cmd-b64", b64_big],
                capture_output=True, text=True, encoding="utf-8", env={**os.environ, "PYTHONUTF8": "1"}, timeout=20,
            )
            self.assertEqual(res_big.returncode, 0)
            self.assertIn("Billion-Context CLI Guard:", res_big.stdout)
            self.assertLess(len(res_big.stdout.encode("utf-8")), 3000)

    def test_r2_version_and_docs_consistency(self) -> None:
        pj = json.loads((PLUGIN / "plugin.json").read_text(encoding="utf-8"))
        pkg = json.loads((PLUGIN / "sidecars" / "watchdog" / "package.json").read_text(encoding="utf-8"))
        self.assertEqual(pj["version"], "4.4.1")
        self.assertEqual(pkg["version"], "4.4.1")
        mcp_src = (PLUGIN / "server" / "mcp_server.py").read_text(encoding="utf-8")
        self.assertNotIn('"3.5.0"', mcp_src)
        self.assertIn('"4.4.1"', mcp_src)

        from server import mcp_server  # noqa: E402
        public_tools = [t["name"] for t in mcp_server._RAW_TOOLS_SPEC if not t["name"].startswith("app_")]
        self.assertEqual(len(public_tools), 16)
        curator = (PLUGIN / "agents" / "context-curator.md").read_text(encoding="utf-8")
        skill = (PLUGIN / "skills" / "acp-context-management" / "SKILL.md").read_text(encoding="utf-8")
        agents = (PLUGIN / "rules" / "AGENTS.md").read_text(encoding="utf-8")
        self.assertNotIn("v2.0", curator)
        for tn in public_tools:
            self.assertIn(tn, curator, f"Missing {tn} in context-curator.md")
            self.assertIn(tn, skill, f"Missing {tn} in SKILL.md")
            self.assertIn(tn, agents, f"Missing {tn} in AGENTS.md")
        self.assertLess(len(agents.encode("utf-8")), 3500)

    def test_r3_install_safe_uninstall_and_dry_run(self) -> None:
        spec = importlib.util.spec_from_file_location("bili_install_test", str(ROOT / "install.py"))
        mod = importlib.util.module_from_spec(spec)
        assert spec and spec.loader
        spec.loader.exec_module(mod)
        with tempfile.TemporaryDirectory() as td:
            target = Path(td) / "billion-context"
            dry = mod.install(target_dir=target, dry_run=True)
            self.assertTrue(dry["dry_run"])
            self.assertFalse(target.exists())

            inst = mod.install(target_dir=target)
            self.assertGreater(inst["copied"], 10)
            (target / "data").mkdir(parents=True, exist_ok=True)
            (target / "data" / "acp.db").write_text("db-data", encoding="utf-8")
            (target / "rules").mkdir(parents=True, exist_ok=True)
            (target / "rules" / "AGENTS.local.md").write_text("my-local-rule", encoding="utf-8")

            un = mod.uninstall(target_dir=target, purge=False)
            self.assertFalse(un["purged"])
            self.assertTrue((target / "data" / "acp.db").exists())
            self.assertTrue((target / "rules" / "AGENTS.local.md").exists())
            self.assertFalse((target / "plugin.json").exists())

            pg = mod.uninstall(target_dir=target, purge=True)
            self.assertTrue(pg["purged"])
            self.assertFalse(target.exists())

    def test_r4_error_journal_and_doctor(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            clear_recent_errors(data_dir=td)
            record_silent_error("unit.scope", RuntimeError("boom-msg"), data_dir=td, context={"cid": "c1"})
            rep = read_recent_errors(data_dir=td, limit=5)
            self.assertEqual(rep["count"], 1)
            self.assertEqual(rep["items"][0]["scope"], "unit.scope")
            self.assertIn("boom-msg", rep["items"][0]["message"])

            # doctor JSON includes recent_errors
            res = subprocess.run(
                [sys.executable, str(ROOT / "bili.py"), "--data-dir", td, "doctor", "--json"],
                capture_output=True, text=True, encoding="utf-8", env={**os.environ, "PYTHONUTF8": "1"}, timeout=20,
            )
            self.assertEqual(res.returncode, 0)
            doc = json.loads(res.stdout)
            self.assertIn("recent_errors", doc)
            self.assertEqual(doc["recent_errors"]["count"], 1)

    def test_r5_infra_files_exist(self) -> None:
        pyp = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
        ci = (ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
        self.assertIn('version = "4.4.1"', pyp)
        self.assertIn("unittest discover", ci)
        self.assertIn("bili.py eval", ci)

    def test_r6_token_calibration(self) -> None:
        # Too few samples -> uncalibrated 1.0
        low = calibrate_token_ratio([(100, 120), (200, 240)])
        self.assertFalse(low["calibrated"])
        self.assertEqual(low["scale"], 1.0)
        # Valid median ratio
        ok = calibrate_token_ratio([(100, 130), (200, 250), (300, 390)])
        self.assertTrue(ok["calibrated"])
        self.assertAlmostEqual(ok["scale"], 1.3, places=2)
        # Clamping extreme outliers
        hi = calibrate_token_ratio([(100, 500), (100, 600), (100, 700)])
        self.assertEqual(hi["scale"], 1.8)
        lo = calibrate_token_ratio([(500, 100), (500, 100), (500, 100)])
        self.assertEqual(lo["scale"], 0.6)
        # Calibrated estimator respects scale
        base = estimate_tokens("hello world coding test")
        scaled = estimate_tokens_calibrated("hello world coding test", scale=1.5)
        self.assertGreaterEqual(scaled, base)

    def test_r7_cost_model_and_cli(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            custom_p = Path(td) / "pricing.json"
            custom_p.write_text(json.dumps({"my-model": {"input": 2.0, "cache_read": 0.5, "output": 8.0}}), encoding="utf-8")
            tbl = load_pricing_table(custom_p)
            resolved = resolve_model_pricing("my-model", pricing_table=tbl)
            self.assertFalse(resolved["estimated"])
            rep = estimate_usage_cost(
                input_tokens=1_000_000,
                cached_tokens=1_000_000,
                output_tokens=500_000,
                guard_saved_tokens=500_000,
                model_name="my-model",
                pricing_table=tbl,
            )
            self.assertAlmostEqual(rep["actual_usd"], 6.5, places=4)
            self.assertAlmostEqual(rep["cache_saved_usd"], 1.5, places=4)
            self.assertAlmostEqual(rep["compress_saved_usd"], 1.0, places=4)
            self.assertAlmostEqual(rep["total_saved_usd"], 2.5, places=4)

            res = subprocess.run(
                [sys.executable, str(ROOT / "bili.py"), "--data-dir", td, "cost", "--model", "gemini-2.5-pro", "--json"],
                capture_output=True, text=True, encoding="utf-8", env={**os.environ, "PYTHONUTF8": "1"}, timeout=20,
            )
            self.assertEqual(res.returncode, 0)
            data = json.loads(res.stdout)
            self.assertIn("actual_usd", data)
            self.assertEqual(data["model_key"], "gemini-2.5-pro")

    def test_r8_eval_harness_and_cli(self) -> None:
        rep = run_eval_harness()
        self.assertTrue(rep["ok"], f"Eval violations: {rep.get('violations')}")
        self.assertGreaterEqual(rep["total_checks"], 5)
        self.assertEqual(rep["pass_rate"], 1.0)
        with tempfile.TemporaryDirectory() as td:
            res = subprocess.run(
                [sys.executable, str(ROOT / "bili.py"), "--data-dir", td, "eval", "--json"],
                capture_output=True, text=True, encoding="utf-8", env={**os.environ, "PYTHONUTF8": "1"}, timeout=20,
            )
            self.assertEqual(res.returncode, 0)
            data = json.loads(res.stdout)
            self.assertTrue(data["ok"])

    def test_r9_llm_distill_disabled_success_and_fallback(self) -> None:
        blocks = [{"block_id": "b1", "range_ref": "s0..s10", "title": "Auth", "summary": "Fixed refresh token expiry bug in auth.py", "decisions": ["keep v1"]}]
        fb = "Fallback zero-LLM summary"
        # Default disabled
        r_off = maybe_distill_epoch_llm(blocks, fallback_summary=fb, settings={"llm_distill_enabled": False})
        self.assertFalse(r_off["used_llm"])
        self.assertEqual(r_off["summary"], fb)
        # Mock success
        def ok_transport(url, headers, payload, timeout):
            return {"choices": [{"message": {"content": "Semantic epoch digest: fixed refresh token expiry in auth.py while preserving v1 API."}}]}
        r_ok = maybe_distill_epoch_llm(blocks, fallback_summary=fb, settings={"llm_distill_enabled": True}, transport=ok_transport)
        self.assertTrue(r_ok["used_llm"])
        self.assertIn("auth.py", r_ok["summary"])
        # Failure falls back cleanly
        def fail_transport(url, headers, payload, timeout):
            raise TimeoutError("simulated timeout")
        r_fb = maybe_distill_epoch_llm(blocks, fallback_summary=fb, settings={"llm_distill_enabled": True}, transport=fail_transport)
        self.assertFalse(r_fb["used_llm"])
        self.assertEqual(r_fb["summary"], fb)
        self.assertIn("TimeoutError", r_fb["reason"])

    def test_r10_slot_budget_and_pin_conflict_resolution(self) -> None:
        packed = pack_memory(
            {
                "conversation_id": "c_r10",
                "latest_request": ["改为只写测试"],
                "pins": [{"id": "p1", "text": "严禁覆盖用户数据"}],
            },
            max_chars=1200,
        )
        self.assertIn("slot_budget", packed)
        self.assertGreater(packed["slot_budget"]["by_slot"]["latest_request"], 0)
        self.assertGreater(packed["slot_budget"]["by_slot"]["pins"], 0)

        with tempfile.TemporaryDirectory() as td:
            store = ACPStore(data_dir=td)
            tx = Path(td) / "tx.jsonl"
            tx.write_text(json.dumps({"step": 0, "role": "user", "content": "init"}) + "\n", encoding="utf-8")
            store.register_session("c_r10", str(tx), str(td))
            p = store.pin(title="[SUSPECTED_SUPERSEDED] old goal", content="old", conversation_id="c_r10", scope="conversation", category="auto_goal")
            pid = p["pin_id"]
            r1 = store.resolve_pin_conflict(pid, "keep_invariant")
            self.assertTrue(r1["ok"])
            self.assertEqual(r1["category"], "invariant")
            self.assertNotIn("[SUSPECTED_SUPERSEDED]", r1["title"])
            r2 = store.resolve_pin_conflict(pid, "mark_historical")
            self.assertTrue(r2["ok"])
            self.assertIn("[historical]", r2["title"])
            r3 = store.resolve_pin_conflict(pid, "archive")
            self.assertTrue(r3["ok"])
            self.assertEqual(r3["active"], 0)

        # Parity check between mcp_server and bridge
        mcp_src = (PLUGIN / "server" / "mcp_server.py").read_text(encoding="utf-8")
        br_src = (PLUGIN / "sidecars" / "watchdog" / "bridge.py").read_text(encoding="utf-8")
        self.assertIn("app_resolve_pin_conflict", mcp_src)
        self.assertIn("app_resolve_pin_conflict", br_src)

    def test_r11_global_lessons_fts_and_cli(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "global_lessons.db"
            gls = GlobalLessonsStore(db)
            a1 = gls.record_lesson(title="SQLite WAL locked", symptom="OperationalError locked", root_cause="two writers", fix_summary="add busy timeout", tags=["python", "sqlite"], workspace_key="ws_a")
            a2 = gls.record_lesson(title="SQLite WAL locked", symptom="OperationalError locked", root_cause="two writers", fix_summary="add busy timeout", tags=["python", "sqlite"], workspace_key="ws_a")
            self.assertEqual(a1["status"], "CREATED")
            self.assertEqual(a2["status"], "UPDATED")
            self.assertEqual(a2["hit_count"], 2)
            hits = gls.search_lessons("SQLite locked", tag="sqlite")
            self.assertEqual(len(hits), 1)
            self.assertEqual(hits[0]["lesson_id"], a1["lesson_id"])
            self.assertEqual(gls.search_lessons("SQLite", tag="rust"), [])
            pr = gls.prune_lesson(a1["lesson_id"])
            self.assertTrue(pr["deleted"])
            self.assertEqual(gls.list_lessons(), [])

            # CLI smoke
            res = subprocess.run(
                [sys.executable, str(ROOT / "bili.py"), "--data-dir", td, "lessons", "add", "--title", "CLI lesson", "--tags", "cli"],
                capture_output=True, text=True, encoding="utf-8", env={**os.environ, "PYTHONUTF8": "1"}, timeout=20,
            )
            self.assertEqual(res.returncode, 0)
            self.assertEqual(json.loads(res.stdout)["status"], "CREATED")

    def test_r12_cross_platform_fallback(self) -> None:
        with mock.patch.dict(os.environ, {"BILLION_CONTEXT_NO_GUI_SEND": ""}, clear=False):
            with mock.patch("core.composer_dispatch.sys.platform", "linux"):
                with mock.patch("shutil.which", return_value=None):
                    fb = notify_compact_ready("/compact")
                    self.assertEqual(fb["platform"], "linux")
                    self.assertFalse(fb["copied"])
                    self.assertTrue(fb["manual_copy_required"])
                    res = dispatch_composer_compact("/compact")
                    self.assertFalse(res["dispatched"])
                    self.assertEqual(res["method"], "cross_platform_notify_fallback")
                    self.assertIn("fallback", res)

    def test_f1_install_manifest_protects_unmanaged_files(self) -> None:
        spec = importlib.util.spec_from_file_location("bili_install_f1", str(ROOT / "install.py"))
        mod = importlib.util.module_from_spec(spec)
        assert spec and spec.loader
        spec.loader.exec_module(mod)
        with tempfile.TemporaryDirectory() as td:
            target = Path(td) / "billion-context"
            mod.install(target_dir=target)
            self.assertTrue((target / mod.MANIFEST_NAME).is_file())

            # Create unmanaged user files/dirs & a legacy obsolete managed file
            user_note = target / "notes" / "custom.md"
            user_note.parent.mkdir(parents=True, exist_ok=True)
            user_note.write_text("keep-note", encoding="utf-8")
            user_rule = target / "rules" / "team.md"
            user_rule.write_text("keep-team-rule", encoding="utf-8")
            user_root = target / "my.json"
            user_root.write_text("{}", encoding="utf-8")
            data_db = target / "data" / "acp.db"
            data_db.parent.mkdir(parents=True, exist_ok=True)
            data_db.write_text("db", encoding="utf-8")

            # Add an obsolete file entry WITH its matching SHA-256 hash into manifest (verified unmodified old managed file)
            obsolete = target / "legacy_old.py"
            obsolete.write_text("# old", encoding="utf-8")
            mpath = target / mod.MANIFEST_NAME
            mf = json.loads(mpath.read_text(encoding="utf-8"))
            mf["files"]["legacy_old.py"] = {"sha256": mod._sha256_file(obsolete)}
            mf["files"]["../escape_attempt.txt"] = {"sha256": "0" * 64}
            mpath.write_text(json.dumps(mf), encoding="utf-8")
            escape_file = Path(td) / "escape_attempt.txt"
            escape_file.write_text("safe", encoding="utf-8")

            up = mod.install(target_dir=target)
            self.assertTrue(up["ok"])
            self.assertEqual(up["removed"], 1)
            self.assertFalse(obsolete.exists())
            self.assertTrue(escape_file.exists())
            self.assertTrue(user_note.exists())
            self.assertTrue(user_rule.exists())
            self.assertTrue(user_root.exists())
            self.assertTrue(data_db.exists())

            # Default uninstall removes hash-verified managed files & manifest but keeps all unmanaged user files
            mod.uninstall(target_dir=target, purge=False)
            self.assertFalse((target / "plugin.json").exists())
            self.assertFalse(mpath.exists())
            self.assertTrue(user_note.exists())
            self.assertTrue(user_rule.exists())
            self.assertTrue(user_root.exists())
            self.assertTrue(data_db.exists())

            # Legacy install without manifest: default uninstall MUST preserve ALL unverified files & report conflicts
            legacy_dir = Path(td) / "legacy_plugin"
            legacy_dir.mkdir(parents=True)
            (legacy_dir / "plugin.json").write_text("{}", encoding="utf-8")
            (legacy_dir / "README.md").write_text("user-owned-readme", encoding="utf-8")
            (legacy_dir / "user_extra.txt").write_text("keep", encoding="utf-8")
            lu = mod.uninstall(target_dir=legacy_dir, purge=False)
            self.assertEqual(lu["removed"], 0)
            self.assertTrue((legacy_dir / "plugin.json").exists())
            self.assertTrue((legacy_dir / "README.md").exists())
            self.assertTrue((legacy_dir / "user_extra.txt").exists())
            self.assertTrue(lu["conflicts"])

    def test_f2_bili_cost_with_real_session(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            store = ACPStore(data_dir=td)
            tx = Path(td) / "tx.jsonl"
            rows = [
                {"step_index": 0, "type": "USER_INPUT", "content": "Hello"},
                {"step_index": 1, "type": "PLANNER_RESPONSE", "model": "gemini-2.5-pro", "content": "Hi", "input_tokens": 1000, "cache_read_tokens": 500, "output_tokens": 200},
                {"step_index": 2, "type": "PLANNER_RESPONSE", "model": "gemini-2.5-pro", "content": "More", "input_tokens": 200, "cache_read_tokens": 100, "output_tokens": 50},
            ]
            tx.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
            store.register_session("sess_f2_reg", str(tx), str(td))
            res = subprocess.run(
                [sys.executable, str(ROOT / "bili.py"), "--data-dir", td, "cost", "--cid", "sess_f2_reg", "--json"],
                capture_output=True, text=True, encoding="utf-8", env={**os.environ, "PYTHONUTF8": "1"}, timeout=20,
            )
            self.assertEqual(res.returncode, 0, res.stderr)
            data = json.loads(res.stdout)
            self.assertEqual(data["model_key"], "gemini-2.5-pro")
            self.assertEqual(data["tokens"]["input"], 1200)
            self.assertEqual(data["tokens"]["cached"], 600)
            self.assertEqual(data["tokens"]["output"], 250)
            expected = round((1200 * 1.25 + 600 * 0.3125 + 250 * 10.0) / 1_000_000.0, 6)
            self.assertAlmostEqual(data["actual_usd"], expected, places=6)
            # Also verify non-JSON text mode works cleanly
            res_txt = subprocess.run(
                [sys.executable, str(ROOT / "bili.py"), "--data-dir", td, "cost", "--cid", "sess_f2_reg"],
                capture_output=True, text=True, encoding="utf-8", env={**os.environ, "PYTHONUTF8": "1"}, timeout=20,
            )
            self.assertEqual(res_txt.returncode, 0)
            self.assertIn("total=2,050", res_txt.stdout)

    def test_f3_benchmark_cost_exact_1000_500_200(self) -> None:
        from core.agy_benchmark import format_benchmark_markdown, run_benchmark_analysis

        with tempfile.TemporaryDirectory() as td:
            tx = Path(td) / "conv_f3" / ".system_generated" / "logs" / "transcript.jsonl"
            tx.parent.mkdir(parents=True, exist_ok=True)
            rows = [
                {"step_index": 0, "type": "USER_INPUT", "content": "Cost audit"},
                {"step_index": 1, "type": "PLANNER_RESPONSE", "model": "gemini-2.5-pro", "content": "Ok", "input_tokens": 1000, "cache_read_tokens": 500, "output_tokens": 200},
            ]
            tx.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
            rep = run_benchmark_analysis(paths=[tx])
            ov = rep["overall"]
            self.assertEqual(ov["uncached_input_tokens"], 1000)
            self.assertEqual(ov["cache_read_tokens"], 500)
            self.assertEqual(ov["output_tokens"], 200)
            self.assertEqual(ov["total_tokens"], 1700)
            ce = rep["cost_estimate"]
            self.assertEqual(ce["model_key"], "gemini-2.5-pro")
            self.assertEqual(ce["tokens"]["input"], 1000)
            self.assertEqual(ce["tokens"]["cached"], 500)
            self.assertEqual(ce["tokens"]["output"], 200)
            expected_usd = round((1000 * 1.25 + 500 * 0.3125 + 200 * 10.0) / 1_000_000.0, 6)
            expected_cache_saved = round((500 * (1.25 - 0.3125)) / 1_000_000.0, 6)
            self.assertAlmostEqual(ce["actual_usd"], expected_usd, places=6)
            self.assertAlmostEqual(ce["cache_saved_usd"], expected_cache_saved, places=6)
            md = format_benchmark_markdown(rep, "4.4.1")
            self.assertIn("1,000/500/200", md)

    def test_f4_token_calibration_wired_in_business_flow(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            store = ACPStore(data_dir=td)
            chunk = "def compute_metric(alpha, beta): return alpha * beta + 42\n" * 18
            est_c = estimate_tokens(chunk)
            tx_u = Path(td) / "u.jsonl"
            tx_u.write_text(
                "\n".join([
                    json.dumps({"step_index": 0, "type": "USER_INPUT", "content": chunk}),
                    json.dumps({"step_index": 1, "type": "PLANNER_RESPONSE", "content": chunk}),
                ]) + "\n",
                encoding="utf-8",
            )
            tx_c = Path(td) / "c.jsonl"
            cal_rows = [
                {"step_index": 0, "type": "USER_INPUT", "content": chunk},
                {"step_index": 1, "type": "PLANNER_RESPONSE", "content": chunk, "input_tokens": 500, "cache_read_tokens": 0, "output_tokens": 20},
            ]
            prev = 500
            for k in range(1, 5):
                prev += int(round(est_c * 1.5))
                cal_rows.append({"step_index": k * 2, "type": "USER_INPUT", "content": "next"})
                cal_rows.append({"step_index": k * 2 + 1, "type": "PLANNER_RESPONSE", "content": chunk, "input_tokens": prev, "cache_read_tokens": 0, "output_tokens": 20})
            tx_c.write_text("\n".join(json.dumps(r) for r in cal_rows) + "\n", encoding="utf-8")

            store.register_session("sess_u", str(tx_u), str(td))
            store.register_session("sess_c", str(tx_c), str(td))
            su = store.parse_transcript_stats(str(tx_u))
            sc = store.parse_transcript_stats(str(tx_c))
            self.assertEqual(su.token_scale, 1.0)
            self.assertFalse(su.token_calibration["calibrated"])
            self.assertTrue(sc.token_calibration["calibrated"])
            self.assertGreater(sc.token_scale, 1.2)
            self.assertGreater(sc.step_weights[0], su.step_weights[0])

            st_u = store.get_status("sess_u", detail="compact")
            st_c = store.get_status("sess_c", detail="compact")
            self.assertEqual(st_u["telemetry"]["token_scale"], 1.0)
            self.assertAlmostEqual(st_c["telemetry"]["token_scale"], sc.token_scale, places=4)
            pv_c = store.preview_compact("sess_c")
            self.assertTrue(pv_c["ok"])
            self.assertAlmostEqual(pv_c["token_scale"], sc.token_scale, places=4)

    def test_f5_global_lessons_filter_before_limit(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            gls = GlobalLessonsStore(Path(td) / "global_lessons.db")
            for i in range(12):
                gls.record_lesson(title=f"JS timeout {i}", symptom="timeout", root_cause="abort", fix_summary="fix", tags=["js"], workspace_key="ws_js")
                gls.record_lesson(title=f"JS timeout {i}", symptom="timeout", root_cause="abort", fix_summary="fix", tags=["js"], workspace_key="ws_js")
            target = gls.record_lesson(
                title="Python urllib connection handler extra context words timeout",
                symptom="long descriptive socket pool timeout symptom",
                root_cause="missing explicit timeout argument across legacy wrapper",
                fix_summary="pass timeout=10",
                tags=["python", "http"],
                workspace_key="ws_py",
            )
            # Also verify exact tag boundary ("py" must NOT match "python")
            self.assertEqual(gls.search_lessons("timeout", tag="py", limit=10), [])
            h1 = gls.search_lessons("timeout", tag="python", limit=1)
            h10 = gls.search_lessons("timeout", tag="python", limit=10)
            h_ws = gls.search_lessons("timeout", workspace_key="ws_py", limit=1)
            self.assertEqual(len(h1), 1)
            self.assertEqual(h1[0]["lesson_id"], target["lesson_id"])
            self.assertEqual(len(h10), 1)
            self.assertEqual(h10[0]["lesson_id"], target["lesson_id"])
            self.assertEqual(len(h_ws), 1)
            self.assertEqual(h_ws[0]["lesson_id"], target["lesson_id"])
            # Empty query (LIKE path) also filters before limit
            like_h1 = gls.search_lessons("", tag="python", limit=1)
            self.assertEqual(len(like_h1), 1)
            self.assertEqual(like_h1[0]["lesson_id"], target["lesson_id"])
            # list_lessons tag filter
            self.assertEqual(len(gls.list_lessons(tag="python", limit=1)), 1)

    def test_r2_install_ownership_conflicts_and_corrupt_manifest(self) -> None:
        spec = importlib.util.spec_from_file_location("bili_install_r2", str(ROOT / "install.py"))
        mod = importlib.util.module_from_spec(spec)
        assert spec and spec.loader
        spec.loader.exec_module(mod)
        with tempfile.TemporaryDirectory() as td:
            # 1) Pre-existing user README.md (no manifest) must not be overwritten on install
            d1 = Path(td) / "name_conflict"
            d1.mkdir(parents=True)
            (d1 / "README.md").write_text("USER-README", encoding="utf-8")
            r1 = mod.install(target_dir=d1)
            self.assertEqual((d1 / "README.md").read_text(encoding="utf-8"), "USER-README")
            self.assertTrue(any(c["path"] == "README.md" and c["reason"] == "unmanaged_name_conflict" for c in r1["conflicts"]))
            # Idempotent re-install preserves conflict
            r1b = mod.install(target_dir=d1)
            self.assertEqual((d1 / "README.md").read_text(encoding="utf-8"), "USER-README")
            self.assertTrue(r1b["conflicts"])

            # 2) Same-size, same-mtime modification of managed README.md detected by SHA-256
            d2 = Path(td) / "same_mtime_mod"
            mod.install(target_dir=d2)
            rm = d2 / "README.md"
            st0 = rm.stat()
            orig = rm.read_bytes()
            patched = (b"Z" * min(len(orig), 6)) + orig[min(len(orig), 6):]
            rm.write_bytes(patched)
            os.utime(rm, ns=(st0.st_atime_ns, st0.st_mtime_ns))
            r2 = mod.install(target_dir=d2)
            self.assertEqual(rm.read_bytes(), patched)
            self.assertTrue(any(c["path"] == "README.md" and c["reason"] == "user_modified" for c in r2["conflicts"]))
            u2 = mod.uninstall(target_dir=d2, purge=False)
            self.assertEqual(rm.read_bytes(), patched)
            self.assertFalse((d2 / "plugin.json").exists())
            self.assertTrue(any(c["path"] == "README.md" and c["reason"] == "user_modified" for c in u2["conflicts"]))

            # 3) Legacy v1 list manifest (no hashes): unverified files preserved on upgrade & uninstall
            d3 = Path(td) / "v1_manifest"
            d3.mkdir(parents=True)
            (d3 / "README.md").write_text("legacy-user-or-old", encoding="utf-8")
            (d3 / mod.MANIFEST_NAME).write_text(json.dumps({"name": "billion-context", "files": ["README.md"]}), encoding="utf-8")
            r3 = mod.install(target_dir=d3)
            self.assertEqual((d3 / "README.md").read_text(encoding="utf-8"), "legacy-user-or-old")
            self.assertTrue(any(c["reason"] == "unverified_ownership" for c in r3["conflicts"]))
            u3 = mod.uninstall(target_dir=d3, purge=False)
            self.assertTrue((d3 / "README.md").exists())
            self.assertTrue(any(c["reason"] == "unverified_ownership" for c in u3["conflicts"]))

            # 4) Corrupt manifest: preserves all files & manifest itself
            d4 = Path(td) / "corrupt_mf"
            mod.install(target_dir=d4)
            (d4 / mod.MANIFEST_NAME).write_text("{corrupt", encoding="utf-8")
            u4 = mod.uninstall(target_dir=d4, purge=False)
            self.assertEqual(u4["removed"], 0)
            self.assertTrue((d4 / "plugin.json").exists())
            self.assertTrue((d4 / mod.MANIFEST_NAME).exists())
            self.assertTrue(any(c["reason"] == "manifest_corrupt" for c in u4["conflicts"]))

    def test_r2_unified_cost_checkpoint_output_only_and_mixed_models(self) -> None:
        from core.agy_benchmark import run_benchmark_analysis
        from core.cost_model import compute_events_cost, extract_billable_usage_events

        def _compare(rows: list[dict]) -> tuple[dict, dict]:
            with tempfile.TemporaryDirectory() as td:
                store = ACPStore(data_dir=td)
                tx = Path(td) / "conv_u" / ".system_generated" / "logs" / "transcript.jsonl"
                tx.parent.mkdir(parents=True, exist_ok=True)
                tx.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
                store.register_session("conv_u", str(tx), str(td))
                p = subprocess.run(
                    [sys.executable, str(ROOT / "bili.py"), "--data-dir", td, "cost", "--cid", "conv_u", "--json"],
                    capture_output=True, text=True, encoding="utf-8", env={**os.environ, "PYTHONUTF8": "1"}, timeout=20,
                )
                self.assertEqual(p.returncode, 0, p.stderr)
                cli = json.loads(p.stdout)
                bm = run_benchmark_analysis(paths=[tx])["cost_estimate"]
                return cli, bm

        # 1) Normal: 1000/500/200 gemini-2.5-pro -> 0.00340625 -> 0.003406
        c1, b1 = _compare([
            {"step_index": 0, "type": "USER_INPUT", "content": "hi"},
            {"step_index": 1, "type": "PLANNER_RESPONSE", "model": "gemini-2.5-pro", "input_tokens": 1000, "cache_read_tokens": 500, "output_tokens": 200},
        ])
        self.assertAlmostEqual(c1["actual_usd"], 0.003406, places=6)
        self.assertAlmostEqual(b1["actual_usd"], 0.003406, places=6)

        # 2) With CHECKPOINT: excluded from regular billing -> still 0.003406
        c2, b2 = _compare([
            {"step_index": 0, "type": "USER_INPUT", "content": "hi"},
            {"step_index": 1, "type": "PLANNER_RESPONSE", "model": "gemini-2.5-pro", "input_tokens": 1000, "cache_read_tokens": 500, "output_tokens": 200},
            {"step_index": 2, "type": "CHECKPOINT", "model": "gemini-2.5-pro", "input_tokens": 1000, "cache_read_tokens": 500, "output_tokens": 200},
        ])
        self.assertAlmostEqual(c2["actual_usd"], 0.003406, places=6)
        self.assertAlmostEqual(b2["actual_usd"], 0.003406, places=6)
        self.assertEqual(c2["checkpoint_steps_excluded"], 1)
        self.assertEqual(b2["checkpoint_steps_excluded"], 1)

        # 3) Output-only step: 1000/500/200 + 0/0/200 -> 1000/500/400 -> 0.00540625 -> 0.005406
        c3, b3 = _compare([
            {"step_index": 0, "type": "USER_INPUT", "content": "hi"},
            {"step_index": 1, "type": "PLANNER_RESPONSE", "model": "gemini-2.5-pro", "input_tokens": 1000, "cache_read_tokens": 500, "output_tokens": 200},
            {"step_index": 2, "type": "PLANNER_RESPONSE", "model": "gemini-2.5-pro", "input_tokens": 0, "cache_read_tokens": 0, "output_tokens": 200},
        ])
        self.assertEqual(c3["tokens"]["output"], 400)
        self.assertEqual(b3["tokens"]["output"], 400)
        self.assertAlmostEqual(c3["actual_usd"], 0.005406, places=6)
        self.assertAlmostEqual(b3["actual_usd"], 0.005406, places=6)

        # 4) Mixed models: pro(1000/500/200)=0.00340625 + flash(1000/500/200)=0.00083750 -> 0.00424375 -> 0.004244
        c4, b4 = _compare([
            {"step_index": 0, "type": "USER_INPUT", "content": "hi"},
            {"step_index": 1, "type": "PLANNER_RESPONSE", "model": "gemini-2.5-pro", "input_tokens": 1000, "cache_read_tokens": 500, "output_tokens": 200},
            {"step_index": 2, "type": "PLANNER_RESPONSE", "model": "gemini-2.5-flash", "input_tokens": 1000, "cache_read_tokens": 500, "output_tokens": 200},
        ])
        self.assertEqual(c4["model_key"], "mixed")
        self.assertEqual(b4["model_key"], "mixed")
        self.assertAlmostEqual(c4["actual_usd"], 0.004244, places=6)
        self.assertAlmostEqual(b4["actual_usd"], 0.004244, places=6)
        self.assertAlmostEqual(c4["cache_saved_usd"], 0.000581, places=6)
        self.assertAlmostEqual(b4["cache_saved_usd"], 0.000581, places=6)
        self.assertEqual(set(c4["by_model"].keys()), {"gemini-2.5-pro", "gemini-2.5-flash"})
        self.assertEqual(set(b4["by_model"].keys()), {"gemini-2.5-pro", "gemini-2.5-flash"})

        # Direct pure-function math check including camelCase fields
        evs, excl = extract_billable_usage_events([
            {"type": "PLANNER_RESPONSE", "model": "gemini-2.5-pro", "inputTokens": 1000, "cacheReadTokens": 500, "outputTokens": 200},
            {"type": "CHECKPOINT", "model": "gemini-2.5-pro", "input_tokens": 9999, "output_tokens": 9999},
        ])
        self.assertEqual(excl, 1)
        self.assertAlmostEqual(compute_events_cost(evs)["actual_usd"], 0.003406, places=6)

    def test_r3_block_mixed_upgrade_identical_user_rollback_and_baseline(self) -> None:
        spec = importlib.util.spec_from_file_location("bili_install_r3", str(ROOT / "install.py"))
        mod = importlib.util.module_from_spec(spec)
        assert spec and spec.loader
        spec.loader.exec_module(mod)

        def _snap(root: Path) -> dict[str, str]:
            import hashlib
            return {p.relative_to(root).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest() for p in sorted(root.rglob("*")) if p.is_file()}

        with tempfile.TemporaryDirectory() as td:
            # 1) Legacy 4.2.0 directory without manifest -> preflight aborts whole upgrade, zero writes, non-zero exit
            old = Path(td) / "old_420"
            old.mkdir(parents=True)
            (old / "plugin.json").write_text('{"version":"4.2.0"}', encoding="utf-8")
            (old / "README.md").write_text("old readme", encoding="utf-8")
            (old / "core").mkdir()
            (old / "core" / "acp_store.py").write_text("# old", encoding="utf-8")
            before = _snap(old)
            proc = subprocess.run([sys.executable, str(ROOT / "install.py"), "--target", str(old)], capture_output=True, text=True, encoding="utf-8", env={**os.environ, "PYTHONUTF8": "1"}, timeout=20)
            self.assertNotEqual(proc.returncode, 0)
            self.assertEqual(_snap(old), before)
            self.assertFalse((old / "core" / "cost_model.py").exists())

            # 2) Safe migration via trusted baseline manifest succeeds & keeps unknown non-conflicting user file
            (old / "user_notes.txt").write_text("keep-me", encoding="utf-8")
            bl_path = Path(td) / "baseline_420.json"
            clean_old = Path(td) / "clean_old"
            clean_old.mkdir()
            (clean_old / "plugin.json").write_text('{"version":"4.2.0"}', encoding="utf-8")
            (clean_old / "README.md").write_text("old readme", encoding="utf-8")
            (clean_old / "core").mkdir()
            (clean_old / "core" / "acp_store.py").write_text("# old", encoding="utf-8")
            mod.export_baseline_manifest(clean_old, bl_path, version="4.2.0")
            mig = mod.install(target_dir=old, baseline_manifest=bl_path)
            self.assertTrue(mig["ok"])
            self.assertTrue((old / "core" / "cost_model.py").exists())
            self.assertEqual((old / "user_notes.txt").read_text(encoding="utf-8"), "keep-me")
            self.assertEqual(json.loads((old / "plugin.json").read_text(encoding="utf-8"))["version"], "4.4.1")

            # 3) Byte-identical pre-existing user README.md is NOT adopted and survives install+uninstall
            u = Path(td) / "identical_user"
            u.mkdir()
            src_b = (PLUGIN / "README.md").read_bytes()
            (u / "README.md").write_bytes(src_b)
            u_before = _snap(u)
            ri = mod.install(target_dir=u)
            self.assertFalse(ri["ok"])
            self.assertEqual(_snap(u), u_before)
            self.assertTrue(any(c["reason"] == "unmanaged_identical_conflict" for c in ri["conflicts"]))
            ru = mod.uninstall(target_dir=u, purge=False)
            self.assertFalse(ru["ok"])
            self.assertEqual((u / "README.md").read_bytes(), src_b)

            # 4) Write-failure rollback restores target directory exactly
            rb = Path(td) / "rollback_dir"
            mod.install(target_dir=rb)
            rb_before = _snap(rb)
            # Modify manifest hash for one file so copy runs, then fail on the 2nd write
            mpath = rb / mod.MANIFEST_NAME
            mf = json.loads(mpath.read_text(encoding="utf-8"))
            old_dummy = b"old-managed-content"
            (rb / "README.md").write_bytes(old_dummy)
            import hashlib
            mf["files"]["README.md"] = {"sha256": hashlib.sha256(old_dummy).hexdigest()}
            (rb / "plugin.json").write_bytes(b'{"version":"4.2.0"}')
            mf["files"]["plugin.json"] = {"sha256": hashlib.sha256(b'{"version":"4.2.0"}').hexdigest()}
            mpath.write_text(json.dumps(mf), encoding="utf-8")
            rb_state_before = _snap(rb)
            calls = {"n": 0}
            def _boom_copy(src: Path, dst: Path) -> None:
                calls["n"] += 1
                if calls["n"] >= 2:
                    raise OSError("simulated disk full")
                import shutil
                shutil.copy2(src, dst)
            rf = mod.install(target_dir=rb, _copy_hook=_boom_copy)
            self.assertFalse(rf["ok"])
            self.assertTrue(rf.get("rolled_back"))
            self.assertEqual(_snap(rb), rb_state_before)
            self.assertTrue(rb_before)

    def test_r3_unified_nomodel_fallback_and_cache_write_tokens(self) -> None:
        from core.agy_benchmark import run_benchmark_analysis

        with tempfile.TemporaryDirectory() as td:
            p = Path(td)
            store = ACPStore(data_dir=p)
            # 1) Step model missing, session registered as gemini-2.5-pro -> both CLI & Benchmark use gemini-2.5-pro ($0.003406)
            tx1 = p / "nomodel.jsonl"
            tx1.write_text(json.dumps({"step_index": 0, "type": "PLANNER_RESPONSE", "input_tokens": 1000, "cache_read_tokens": 500, "output_tokens": 200, "model": ""}) + "\n", encoding="utf-8")
            store.register_session("nomodel", str(tx1), str(p), model_name="gemini-2.5-pro")
            c1 = json.loads(subprocess.check_output([sys.executable, str(ROOT / "bili.py"), "--data-dir", str(p), "cost", "--cid", "nomodel", "--json"], env={**os.environ, "PYTHONUTF8": "1"}))
            b1 = run_benchmark_analysis(store=store, paths=[tx1])["cost_estimate"]
            self.assertEqual(c1["model_key"], "gemini-2.5-pro")
            self.assertEqual(b1["model_key"], "gemini-2.5-pro")
            self.assertAlmostEqual(c1["actual_usd"], 0.003406, places=6)
            self.assertAlmostEqual(b1["actual_usd"], 0.003406, places=6)
            self.assertFalse(c1["estimated_pricing"])
            self.assertFalse(b1["estimated_pricing"])

            # 2) Truly no model anywhere -> both mark estimated_pricing=True and use default ($0.002375)
            tx2 = p / "trulynomodel.jsonl"
            tx2.write_text(json.dumps({"step_index": 0, "type": "PLANNER_RESPONSE", "input_tokens": 1000, "cache_read_tokens": 500, "output_tokens": 200, "model": ""}) + "\n", encoding="utf-8")
            store.register_session("trulynomodel", str(tx2), str(p), model_name="")
            c2 = json.loads(subprocess.check_output([sys.executable, str(ROOT / "bili.py"), "--data-dir", str(p), "cost", "--cid", "trulynomodel", "--json"], env={**os.environ, "PYTHONUTF8": "1"}))
            b2 = run_benchmark_analysis(store=store, paths=[tx2])["cost_estimate"]
            self.assertEqual(c2["model_key"], "default")
            self.assertEqual(b2["model_key"], "default")
            self.assertTrue(c2["estimated_pricing"])
            self.assertTrue(b2["estimated_pricing"])
            self.assertAlmostEqual(c2["actual_usd"], 0.002375, places=6)
            self.assertAlmostEqual(b2["actual_usd"], 0.002375, places=6)

            # 3) cache_write_tokens=300: overall.total_tokens == 2000 == cost_estimate.tokens.total, core=1700, usd=0.003781
            tx3 = p / "write.jsonl"
            tx3.write_text(json.dumps({"step_index": 0, "type": "PLANNER_RESPONSE", "input_tokens": 1000, "cache_read_tokens": 500, "cache_write_tokens": 300, "output_tokens": 200, "model": "gemini-2.5-pro"}) + "\n", encoding="utf-8")
            store.register_session("write", str(tx3), str(p), model_name="gemini-2.5-pro")
            c3 = json.loads(subprocess.check_output([sys.executable, str(ROOT / "bili.py"), "--data-dir", str(p), "cost", "--cid", "write", "--json"], env={**os.environ, "PYTHONUTF8": "1"}))
            rep3 = run_benchmark_analysis(store=store, paths=[tx3])
            self.assertEqual(rep3["overall"]["total_tokens"], 2000)
            self.assertEqual(rep3["overall"]["cache_write_tokens"], 300)
            self.assertEqual(rep3["overall"]["core_tokens_excl_cache_write"], 1700)
            self.assertEqual(rep3["cost_estimate"]["tokens"]["total"], 2000)
            self.assertEqual(c3["tokens"]["total"], 2000)
            self.assertAlmostEqual(c3["actual_usd"], 0.003781, places=6)
            self.assertAlmostEqual(rep3["cost_estimate"]["actual_usd"], 0.003781, places=6)

    def test_r4_atomic_install_rollback_manifest_fail_and_cleanup_error(self) -> None:
        import hashlib

        spec = importlib.util.spec_from_file_location("bili_install_r4", str(ROOT / "install.py"))
        mod = importlib.util.module_from_spec(spec)
        assert spec and spec.loader
        spec.loader.exec_module(mod)

        def _snap(root: Path) -> dict[str, str]:
            if not root.exists():
                return {}
            return {p.relative_to(root).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest() for p in sorted(root.rglob("*")) if p.is_file()}

        def _partial(src: Path, dst: Path) -> None:
            dst.write_bytes(b"partial")
            raise OSError("simulated partial copy")

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            # 1) Fresh install partial write leaves zero residue & retry succeeds
            d_new = root / "fresh"
            rn = mod.install(d_new, _copy_hook=_partial)
            self.assertFalse(rn["ok"])
            self.assertTrue(rn["rolled_back"])
            self.assertTrue(rn["rollback_ok"])
            self.assertEqual(rn["rollback_errors"], [])
            self.assertEqual(_snap(d_new), {})
            self.assertTrue(mod.install(d_new)["ok"])

            # 2) Upgrade partial write restores exact original directory hash snapshot
            d_upg = root / "upgrade"
            d_upg.mkdir()
            (d_upg / "plugin.json").write_text('{"version":"4.2.0"}', encoding="utf-8")
            bl = root / "bl.json"
            mod.export_baseline_manifest(d_upg, bl)
            (d_upg / "user.txt").write_text("mine", encoding="utf-8")
            before_upg = _snap(d_upg)
            ru = mod.install(d_upg, baseline_manifest=bl, _copy_hook=_partial)
            self.assertFalse(ru["ok"])
            self.assertTrue(ru["rolled_back"])
            self.assertEqual(_snap(d_upg), before_upg)
            # Normal retry succeeds cleanly
            ru_ok = mod.install(d_upg, baseline_manifest=bl)
            self.assertTrue(ru_ok["ok"])
            self.assertEqual((d_upg / "user.txt").read_text(encoding="utf-8"), "mine")

            # 3) Manifest commit failure rolls back all newly written files
            d_mf = root / "mf_fail"
            with mock.patch.object(mod, "_write_manifest", side_effect=OSError("manifest write failed")):
                rmf = mod.install(d_mf)
            self.assertFalse(rmf["ok"])
            self.assertTrue(rmf["rolled_back"])
            self.assertEqual(_snap(d_mf), {})

            # 4) Cleanup failure MUST report rolled_back=False and rollback_errors (never lie!)
            d_cln = root / "cleanup_fail"
            real_unlink = Path.unlink
            def _deny_unlink(self_p: Path, missing_ok: bool = False) -> None:
                if ".bili_tmp_" in self_p.name:
                    raise OSError("simulated unlink denied")
                return real_unlink(self_p, missing_ok=missing_ok)
            with mock.patch.object(Path, "unlink", _deny_unlink):
                rcl = mod.install(d_cln, _copy_hook=_partial)
            self.assertFalse(rcl["ok"])
            self.assertFalse(rcl["rolled_back"])
            self.assertFalse(rcl["rollback_ok"])
            self.assertTrue(rcl["rollback_errors"])

    def test_r4_benchmark_session_lookup_beyond_200(self) -> None:
        from core.agy_benchmark import run_benchmark_analysis

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            store = ACPStore(data_dir=root / "db")
            row = {"step_index": 0, "type": "PLANNER_RESPONSE", "input_tokens": 1000, "cache_read_tokens": 500, "output_tokens": 200, "model": ""}
            f201 = root / "old_201.jsonl"
            f201.write_text(json.dumps(row) + "\n", encoding="utf-8")
            store.register_session("old_201", str(f201), str(root), model_name="gemini-2.5-pro")
            f200 = root / "old_200.jsonl"
            f200.write_text(json.dumps(row) + "\n", encoding="utf-8")
            store.register_session("old_200", str(f200), str(root), model_name="gemini-2.5-pro")
            for i in range(199):
                store.register_session(f"d{i}", str(root / f"d{i}.jsonl"), str(root), model_name="gemini-2.5-pro")
            with store._connect() as conn:
                conn.execute("UPDATE sessions SET updated_at='2000-01-01T00:00:00+00:00' WHERE conversation_id='old_201'")
                conn.execute("UPDATE sessions SET updated_at='2000-01-02T00:00:00+00:00' WHERE conversation_id='old_200'")

            f_unreg = root / "unreg.jsonl"
            f_unreg.write_text(json.dumps(row) + "\n", encoding="utf-8")

            b201 = run_benchmark_analysis(store=store, paths=[f201])["cost_estimate"]
            b200 = run_benchmark_analysis(store=store, paths=[f200])["cost_estimate"]
            bunr = run_benchmark_analysis(store=store, paths=[f_unreg])["cost_estimate"]
            self.assertEqual(b201["model_key"], "gemini-2.5-pro")
            self.assertFalse(b201["estimated_pricing"])
            self.assertAlmostEqual(b201["actual_usd"], 0.003406, places=6)
            self.assertEqual(b200["model_key"], "gemini-2.5-pro")
            self.assertFalse(b200["estimated_pricing"])
            self.assertAlmostEqual(b200["actual_usd"], 0.003406, places=6)
            self.assertEqual(bunr["model_key"], "default")
            self.assertTrue(bunr["estimated_pricing"])
            self.assertAlmostEqual(bunr["actual_usd"], 0.002375, places=6)


if __name__ == "__main__":
    unittest.main()

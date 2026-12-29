import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "plugin"))
from core.acp_store import ACPStore
from core.continuity import (MODES, compare, forecast, hints, log_tool, optimize,
                             setting, strategy, studio, task_list, warnings)
from core.global_lessons import GlobalLessonsStore
from server.mcp_server import _handle_tool_call
from sidecars.watchdog.bridge import handle_action


class ContinuityTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.store = ACPStore(self.root)
        self.tx = self.root/"steps.jsonl"
        self.steps = [{"type":"USER_INPUT", "step_index":0, "content":"调试报错，禁止发布"},
                      {"type":"PLANNER_RESPONSE", "step_index":1, "content":"- [x] 复现\n- [ ] 运行测试"}]
        self.save()
        self.store.register_session("one", transcript_path=str(self.tx), workspace_paths=[tmp.name])
        self.ws = self.store.resolve_session("one")["workspace_key"]
        self.guard = self.store.get_guard()

    def save(self):
        self.tx.write_text("\n".join(map(json.dumps, self.steps)), encoding="utf8")

    def test_audit_overflow_and_recovery(self):
        self.steps[0]["content"] = "谨慎"*480+"最后只读"
        self.save()
        small = self.store.preview_compact("one", 800)
        self.assertFalse(small["latest_request_present"])
        self.assertFalse(small["audit"]["safe"])
        self.assertNotIn("<acp-memory", self.store.build_memory_rehydration_block("one", 800))
        self.assertIn("最后只读", self.store.build_memory_rehydration_block("one"))
        self.store.pin("rule", "禁止"+"变更"*4000, "one")
        self.assertFalse(self.store.preview_compact("one")["audit"]["safe"])

    def test_turns_and_epoch(self):
        steps = [{"type":"USER_INPUT","input_tokens":i*5000} for i in range(1,6)]
        f = forecast(steps, 25000, 50000, 80)
        self.assertEqual((f["remaining"], f["threshold"], f["until_compact"]), (5,70,2))
        self.assertIsNone(forecast(steps+[{"type":"CHECKPOINT"}], 100, 50000, 80)["remaining"])

    def test_stop_auto_handoff(self):
        from scripts.hook_runner import handle_stop
        payload = dict(conversationId="one", transcriptPath=str(self.tx), workspacePaths=[str(self.root)])
        key = "continuity.resume."+self.ws
        for extra in [dict(continuationActive=True), dict(terminationReason="ERROR")]:
            handle_stop(self.store, dict(payload, **extra))
            self.assertFalse(setting(self.store,key,{}))
        handle_stop(self.store,payload)
        packet = setting(self.store,key,{})
        self.assertIn("运行测试",str(hints(self.store,"two",self.ws,"继续上次任务")))
        self.assertFalse(hints(self.store,"two","other","继续上次任务"))
        self.steps.append(dict(step_index=2,type="SYSTEM_MESSAGE",content="Reply with OK only."))
        self.save()
        handle_stop(self.store,payload)
        self.assertEqual(packet,setting(self.store,key,{}))

    def test_relay_hook(self):
        from unittest.mock import patch
        from scripts.hook_runner import handle_stop, handle_pre_invocation
        from core.continuity import accept_relay
        self.steps[1]["content"] = "- [~] 运行测试"
        self.save()
        args = dict(conversationId="one",transcriptPath=str(self.tx),workspacePaths=[str(self.root)])
        status = self.store.get_status("one",detail="compact")
        status["telemetry"].update(physical_prompt_tokens=85000, physical_window_tokens=100000)
        with patch.dict("os.environ",ANTIGRAVITY_LS_ADDRESS="test"), \
                patch.object(self.store,"get_status",return_value=status), \
                patch.object(self.guard,"resolve_agentapi_executable",return_value=["agentapi"]), \
                patch("core.continuity.git_state",return_value=[]), \
                patch("core.continuity.subprocess.run") as run:
            run.return_value.returncode = 0
            handle_stop(self.store,args)
            run.assert_called_once()
            command = run.call_args.args[0]
            self.assertEqual(command[1],"new-conversation")
            prompt = command[-1]
            self.assertNotIn("运行测试",prompt)
            self.store.register_session("two",workspace_paths=[str(self.root)])
            self.store.register_session("three",workspace_paths=[str(self.root)])
            self.assertFalse(accept_relay(self.store,"two","other",prompt))
            self.assertFalse(accept_relay(self.store,"two",self.ws,prompt+"x"))
            self.assertFalse(accept_relay(self.store,"one",self.ws,prompt))
            packet = setting(self.store,"continuity.resume."+self.ws,{})
            from core.continuity import put
            with self.store._connect() as db:
                put(db,"continuity.resume."+self.ws,dict(packet,text="broken"))
            self.assertFalse(accept_relay(self.store,"two",self.ws,prompt))
            with self.store._connect() as db:
                put(db,"continuity.resume."+self.ws,packet)
            tx2 = self.root/"new.jsonl"
            tx2.write_text(json.dumps(dict(type="USER_INPUT",step_index=0,content=prompt)),encoding="utf8")
            res = handle_pre_invocation(self.store,dict(args,conversationId="two",lastUserInput=prompt,transcriptPath=str(tx2)))
            self.assertIn("已验证同项目交接",str(res))
            self.assertTrue(next(s["relayed"] for s in self.guard.list_watchdog_sessions() if s["conversation_id"]=="one"))
            from core.continuity import auto_handoff
            auto_handoff(self.store,"two")
            self.assertEqual(packet,setting(self.store,"continuity.resume."+self.ws,{}))
            self.assertIn("运行测试",str(res))
            self.assertFalse(accept_relay(self.store,"three",self.ws,prompt))
            handle_stop(self.store,args)
            run.assert_called_once()

    def test_relay_gates(self):
        from core.continuity import start_relay
        sess = self.store.resolve_session("one")
        tel = dict(physical_prompt_tokens=85000, physical_window_tokens=100000)
        for reply,used,on in [("- [ ] 建议",85000,True),("- [~] 测试",20000,True),
                              ("请确认\n- [~] 测试",85000,True),("- [~] 测试",85000,False),
                              ("已完成",85000,True)]:
            self.steps[1]["content"] = reply
            start_relay(self.store,sess,self.steps,dict(tel,physical_prompt_tokens=used),
                        dict(auto_new_session=on),"[进行中] 测试")
            self.assertFalse(setting(self.store,"continuity.relay."+self.ws,{}))

    def test_controls_and_resume(self):
        args = dict(conversation_id="one", op="note", value="运行 unittest")
        view = handle_action(self.store,"app_continuity",args)["action_result"]
        self.assertEqual(view["effective"], "debug")
        self.assertEqual(len(view["notes"]), 1)
        self.assertEqual(len(view["tasks"]), 2)
        args.update(op="mode", value="research")
        view = _handle_tool_call(self.store,"app_continuity",args)["structuredContent"]["action_result"]
        self.assertEqual(view["effective"], "research")
        packet = studio(self.store,"one",{"op":"handoff"})["handoff"]
        self.assertIn("运行测试", packet)
        self.assertIn("运行测试", str(hints(self.store,"two",self.ws,"继续上次任务")))
        self.assertFalse(hints(self.store,"two","elsewhere","继续上次任务"))
        self.assertIsNone(self.store.get_latest_checkpoint("two","elsewhere"))
        self.assertNotIn("continuity.events.one", self.guard.get_settings())

    def test_workspace_lessons(self):
        index = GlobalLessonsStore(self.root/"global_lessons.db")
        index.record_lesson(title="ValueError", symptom="ValueError", fix_summary="check inputs", workspace_key=self.ws)
        self.assertIn("check inputs", str(hints(self.store,"one",self.ws,"ValueError")))
        self.assertEqual(hints(self.store,"one","other","ValueError"), [])

    def test_dedup_and_cold_storage(self):
        for i in range(6):
            log_tool(self.store,"one","run_command",str(i%2),"ValueError",23,None,None)
        key = "continuity.events.one"
        before = setting(self.store,key,[])
        self.assertEqual(len(warnings(before)),3)
        with self.store._connect() as db:
            db.execute("UPDATE continuity_state SET updated_at='2020-01-01'")
        optimize(self.store)
        self.assertEqual(setting(self.store,key,[]),before)
        log_tool(self.store,"one","edit_file","x","",1,None,True)
        self.assertEqual(len(setting(self.store,key,[])),7)

    def test_snapshot_and_modes(self):
        self.assertEqual(strategy("auto","研究来源"),"research")
        for mode in MODES[1:]:
            self.assertEqual(strategy(mode,"报错"),mode)
        self.assertEqual(compare({"memory":{"p":"a"}},{"memory":{"p":"b"}})["memory"]["changed"],["p"])
        self.assertEqual(task_list(self.steps+[{"type":"PLANNER_RESPONSE","content":"- [x] 运行测试"}])[-1],"[完成] 运行测试")

    def test_compaction_preserves_vault(self):
        self.guard.ctx_index(text="persisted archive", conversation_id="one")
        self.guard.ctx_purge("transient","one")
        self.assertTrue(self.guard.ctx_vault_search("persisted"))

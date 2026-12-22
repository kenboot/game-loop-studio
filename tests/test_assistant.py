"""The global assistant: read-only tools that stay inside the workbench, a snapshot that starts from facts,
tool-calling over OpenAI-compatible and Anthropic APIs, and the panel in the window."""
import io
import json
import os
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock
from urllib.parse import urlsplit

os.environ.setdefault("QT_QPA_PLATFORM","offscreen")

from game_loop_studio import assistant,item_import,packs,schema

ROOT = Path(__file__).resolve().parents[1]


class FakeAPI:
    """First reply asks for a tool, the second answers using what the tool returned."""
    def __init__(self):
        self.seen = []

    def open(self, request, *, timeout):
        path = urlsplit(request.full_url).path
        body = json.loads(request.data)
        assert request.get_method()=="POST"
        self.seen.append((path,{k.lower():v for k,v in request.header_items()},body))
        if path=="/v1/chat/completions":
            tool_msgs = [m for m in body["messages"] if m["role"]=="tool"]
            if not tool_msgs:
                reply = {"choices":[{"message":{"role":"assistant","content":"","tool_calls":[{"id":"c1","type":"function",
                         "function":{"name":"query_db","arguments":json.dumps({"sql":"SELECT name FROM projects"})}}]}}]}
            else:
                reply = {"choices":[{"message":{"role":"assistant","content":"任务组有："+tool_msgs[-1]["content"][:200]}}]}
        elif path=="/v1/messages":
            results = [b for m in body["messages"] if m["role"]=="user" and isinstance(m["content"],list) for b in m["content"]]
            if not results:
                reply = {"content":[{"type":"tool_use","id":"t1","name":"read_guide","input":{}}]}
            else:
                reply = {"content":[{"type":"text","text":"指南主题："+results[-1]["content"][:80]}]}
        else:
            raise AssertionError(f"unexpected API path: {path}")
        return io.BytesIO(json.dumps(reply).encode("utf-8"))


class AssistantTest(unittest.TestCase):
    def setUp(self):
        (ROOT/".test-runs").mkdir(exist_ok=True)
        tmp = tempfile.TemporaryDirectory(dir=ROOT/".test-runs")
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)/"studio"
        self.db = schema.init(self.home)
        self.addCleanup(self.db.close)
        self.pid = packs.demo(self.db,self.home)

    def test_tools_stay_inside_the_workbench(self):
        allowed = assistant.roots(self.db,self.home)
        db_path = self.home/"studio.db"
        self.assertIn("workflow.yaml",assistant.run_tool("list_dir",{"path":str(self.home/"packs"/"local_demo")},db_path,allowed))
        self.assertIn("def ask",assistant.run_tool("search",{"pattern":"def ask","path":str(assistant.PROGRAM),"glob":"assistant.py"},
                                                   db_path,allowed))
        source = assistant.run_tool("read_file",{"path":str(assistant.PROGRAM/"assistant.py"),"max_lines":5},db_path,allowed)
        self.assertTrue(source.startswith("1\t"))
        outside = Path(tempfile.gettempdir())/"elsewhere.txt"
        self.assertIn("只能读取",assistant.run_tool("read_file",{"path":str(outside)},db_path,allowed))
        self.assertIn("只能执行",assistant.run_tool("query_db",{"sql":"DELETE FROM projects"},db_path,allowed))
        self.assertIn("只能执行",assistant.run_tool("query_db",{"sql":"SELECT 1; DROP TABLE projects"},db_path,allowed))
        rows = json.loads(assistant.run_tool("query_db",{"sql":"SELECT name FROM projects"},db_path,allowed))
        self.assertEqual(rows["rows"][0][0],"本地演练")
        self.assertIn("05-human.md",assistant.run_tool("read_guide",{},db_path,allowed))

    def test_snapshot_starts_from_facts(self):
        text = assistant.snapshot(self.db,self.home,self.pid,"用户在看 DEMO-03")
        for part in ("当前任务组 #1","阶段：","## 工人","最近事件","用户在看 DEMO-03",str(assistant.PROGRAM)):
            self.assertIn(part,text)

    def test_key_is_stored_encrypted(self):
        assistant.save_config(self.db,"openai","deepseek-chat","https://api.deepseek.com/v1","sk-test-1234567890")
        raw = self.db.execute("SELECT value FROM settings WHERE key='assistant_key'").fetchone()[0]
        self.assertNotIn("sk-test",raw)
        cfg = assistant.config(self.db)
        self.assertEqual((cfg["api_key"],cfg["model"]),("sk-test-1234567890","deepseek-chat"))
        assistant.save_config(self.db,"openai","deepseek-chat","https://api.deepseek.com/v1",None)    # blank keeps the key
        self.assertEqual(assistant.config(self.db)["api_key"],"sk-test-1234567890")

    def test_missing_key_explains_itself(self):
        assistant.save_config(self.db,"anthropic")
        with self.assertRaises(assistant.AssistantError) as caught:
            assistant.ask(self.home,"为什么不动了")
        self.assertIn("API Key",str(caught.exception))

    def tool_loop(self, provider):
        api = FakeAPI()
        base = "https://assistant.test"+("/v1" if provider=="openai" else "")
        assistant.save_config(self.db,provider,"test-model",base,"test-key")
        steps = []
        with mock.patch("urllib.request.urlopen",side_effect=api.open):
            answer = assistant.ask(self.home,"现在有哪些任务组？",[],self.pid,"",steps.append)
        self.assertEqual(len(api.seen),2)
        return answer,steps,api.seen[0]

    def test_openai_compatible_tool_loop(self):
        answer,steps,(path,headers,body) = self.tool_loop("openai")
        self.assertIn("本地演练",answer)
        self.assertTrue(any(s.startswith("query_db") for s in steps))
        self.assertEqual(path,"/v1/chat/completions")
        self.assertEqual(headers["authorization"],"Bearer test-key")
        self.assertEqual(body["model"],"test-model")
        self.assertIn("工作台现状",body["messages"][-1]["content"])

    def test_anthropic_tool_loop(self):
        answer,steps,(path,headers,body) = self.tool_loop("anthropic")
        self.assertIn("05-human.md",answer)
        self.assertEqual(path,"/v1/messages")
        self.assertEqual(headers["x-api-key"],"test-key")
        self.assertIn("Loop 助手",body["system"])

    def test_history_is_kept_between_sessions(self):
        assistant.remember(self.home,"user","问题")
        assistant.remember(self.home,"assistant","回答")
        self.assertEqual([m["content"] for m in assistant.recall(self.home)],["问题","回答"])
        assistant.forget(self.home)
        self.assertEqual(assistant.recall(self.home),[])


class PanelTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from PySide6.QtWidgets import QApplication
        cls.app = QApplication.instance() or QApplication([])

    def make_window(self):
        from game_loop_studio.ui import Window
        (ROOT/".test-runs").mkdir(exist_ok=True)
        tmp = tempfile.TemporaryDirectory(dir=ROOT/".test-runs")
        self.addCleanup(tmp.cleanup)
        w = Window(Path(tmp.name)/"studio")
        w.error = self.fail
        self.addCleanup(lambda:(setattr(w,"force_close",True),w.close()))
        return w

    def test_panel_asks_with_what_is_on_screen(self):
        w = self.make_window()
        self.assertEqual(w.nav.layout().itemAt(1).widget(),w.assistant_button)      # first thing in the sidebar
        seen = {}
        def fake(home,question,history,pid,focus,progress,cancel):
            seen.update(question=question,focus=focus,pid=pid)
            return "**结论**：工人额度用完了"
        with mock.patch.object(assistant,"ask",side_effect=fake):
            w.assistant.open_with("为什么不动了？","错误信息：额度用完")
            end = time.time()+5
            while w.assistant.future is not None and time.time()<end:
                self.app.processEvents()
                time.sleep(0.02)
        self.assertEqual(seen["question"],"为什么不动了？")
        self.assertEqual(seen["pid"],w.pid)
        self.assertIn("结论",w.assistant.view.toPlainText())
        self.assertIn("工人额度用完了",w.assistant.view.toPlainText())
        self.assertFalse(w.assistant.isHidden())

    def test_decision_button_sends_selection_beyond_snapshot_with_evidence(self):
        w = self.make_window()
        item_import.import_items(w.db,w.pid,[{"id":f"D-{n}","title":f"验收 {n}","question":f"如何确认第 {n} 项？"}
                                      for n in range(1,14)])
        iid = w.db.execute("SELECT id FROM work_items WHERE external_id='D-13'").fetchone()[0]
        file = str(w.home/"evidence"/"preview.wav")
        w.db.execute("""INSERT INTO stage_runs(item,stage,version,attempt,status,started,result)
            SELECT i.id,i.stage,p.active_version,1,'COMPLETED',0,? FROM work_items i JOIN projects p ON p.id=i.project
            WHERE i.id=?""",(json.dumps({"attachments":[file]}),iid))
        w.refresh()
        w.tabs.setCurrentIndex(1)
        self.assertTrue(w.select_row(w.queue,iid))
        with mock.patch.object(assistant,"resolve",return_value=("openai","")), mock.patch.object(
            assistant,"http_json",return_value={"choices":[{"message":{"content":"可以对照材料"}}]}) as api:
            w.ask_decision.click()
            w.assistant.future.result(5)
            w.assistant.poll()
        prompt = api.call_args.args[1]["messages"][-1]["content"]
        self.assertNotIn("D-13",prompt.split("待你决定：",1)[1].split("## 工人",1)[0])
        focus = prompt.split("## 用户正在看的内容",1)[1]
        for part in ("D-13","如何确认第 13 项？",file,f"决定 #{w.decision_id}"):
            self.assertIn(part,focus)
        self.assertIn("D-13",w.assistant.view.toPlainText())

    def test_stop_accepts_new_question_while_old_api_is_still_blocked(self):
        w = self.make_window()
        panel = w.assistant
        entered,release = threading.Event(),threading.Event()
        def reply(url,payload,headers):
            if payload["messages"][-1]["content"].endswith("旧问题"):
                entered.set()
                release.wait(10)
                return {"choices":[{"message":{"content":"迟到回复"}}]}
            self.assertNotIn("旧问题",str(payload["messages"][:-1]))
            return {"choices":[{"message":{"content":"新回复"}}]}
        with mock.patch.object(assistant,"resolve",return_value=("openai","")), mock.patch.object(assistant,"http_json",reply):
            panel.ask("旧问题")
            old = panel.future
            try:
                self.assertTrue(entered.wait(5))
                panel.stop_button.click()
                self.assertIn("已停止",panel.view.toPlainText())
                self.assertTrue(panel.send_button.isEnabled())
                panel.input.setPlainText("新问题")
                panel.send_button.click()
                self.assertEqual(panel.future.result(5),"新回复")
                panel.poll()
            finally:
                release.set()
            with self.assertRaisesRegex(assistant.AssistantError,"已停止"):
                old.result(5)
            panel.poll()
        self.assertNotIn("迟到回复",panel.view.toPlainText())
        self.assertEqual([m["content"] for m in assistant.recall(w.home)],["旧问题","已停止","新问题","新回复"])

    def test_group_switch_updates_panel_and_preserves_inflight_origin(self):
        from game_loop_studio import projects
        w = self.make_window()
        panel = w.assistant
        first = w.pid
        other = projects.create_project(w.db,w.home,"北港配音")
        entered,release = threading.Event(),threading.Event()
        def reply(home,question,history,pid,focus,progress,cancel):
            if question=="旧组问题":
                entered.set()
                release.wait(10)
            if question=="新组追问":
                self.assertEqual([m["content"] for m in history],["新组问题",f"组 {other} 回答"])
            return f"组 {pid} 回答"
        with mock.patch.object(assistant,"ask",side_effect=reply):
            panel.open_with("旧组问题")
            old = panel.future
            try:
                self.assertTrue(entered.wait(5))
                w.project_list(other)
                self.assertIn("北港配音",panel.context_note.text())
                panel.ask("新组问题")
                panel.future.result(5)
                panel.poll()
            finally:
                release.set()
            old.result(5)
            panel.poll()
            panel.ask("新组追问")
            panel.future.result(5)
            panel.poll()
        answers = [m for m in assistant.recall(w.home) if m["role"]=="assistant"]
        self.assertEqual([m["group_id"] for m in answers],[other,first,other])
        for m in answers:
            self.assertIn(m["group_title"],panel.view.toPlainText())


if __name__ == "__main__":
    unittest.main()

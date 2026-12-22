import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import yaml

from game_loop_studio import flows,item_control,item_import,packs,runner,schema,store
from game_loop_studio.scheduler import claim,finish,project_queue

os.environ.setdefault("QT_QPA_PLATFORM","offscreen")


class DecisionDispatchTest(unittest.TestCase):
    def setUp(self):
        base = Path(__file__).resolve().parents[1]/".test-runs"
        base.mkdir(exist_ok=True)
        tmp = tempfile.TemporaryDirectory(dir=base)
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.db = schema.init(self.home)
        self.addCleanup(self.db.close)
        self.pid = packs.demo(self.db,self.home)

    def item(self,external,**fields):
        item_import.import_items(self.db,self.pid,[{"id":external,"title":external,"acceptance":["按工单交付"],**fields}])
        return self.db.execute("SELECT id FROM work_items WHERE project=? AND external_id=?",(self.pid,external)).fetchone()[0]

    def pending(self,item):
        return self.db.execute("SELECT * FROM decisions WHERE item=? AND resolved IS NULL",(item,)).fetchone()

    def test_prestart_requires_answer_before_production_and_delivers_it(self):
        item = self.item("A",question="前景用哪种颜色？")
        child = self.item("B",depends_on=[["A","prepare"]])
        d = self.pending(item)
        self.assertEqual(d["reason"],"PRESTART_QUESTION")
        for action in ("approve","retry","answer","rerun"):
            with self.subTest(action=action), self.assertRaises(ValueError):
                item_control.control(self.db,item,action,decision_id=d["id"])
        item_control.control(self.db,item,"freeze",decision_id=d["id"])
        item_control.control(self.db,item,"retry")
        current = self.pending(item)
        self.assertNotEqual(current["id"],d["id"])
        with self.assertRaisesRegex(ValueError,"已变更"):
            item_control.control(self.db,item,"answer",notes="旧答复",decision_id=d["id"])
        item_control.control(self.db,item,"answer",notes="蓝色",decision_id=current["id"])
        self.assertIsNone(claim(self.db,item_id=child))
        run = claim(self.db,item_id=item)
        self.assertEqual(run["stage"]["id"],"prepare")
        self.assertEqual(run["item"]["human_notes"],{"action":"answer","notes":"蓝色","question":"前景用哪种颜色？"})
        self.assertFalse(self.db.execute("SELECT 1 FROM passed_stages WHERE item=?",(item,)).fetchone())
        finish(self.db,run,"COMPLETED",{"verdict":"PASS","summary":"已制作"},"")
        self.assertIsNotNone(claim(self.db,item_id=child))

    def test_gate_only_approval_reaches_dependent_without_inventing_a_delivery(self):
        parent = self.item("SAMPLE",stage="signoff",metadata={"delivery":str(self.home/"samples")})
        child = self.item("BATCH",depends_on=[["SAMPLE","DONE"]])
        self.assertIsNone(claim(self.db,item_id=parent))
        decision = self.pending(parent)
        # An empty delivery folder is not a delivery: every dependent would stop to ask where the files are.
        with self.assertRaisesRegex(ValueError,"下游 1 项"):
            item_control.control(self.db,parent,"approve",notes="采用第三版",decision_id=decision["id"])
        # A sign-off that is itself the deliverable (a choice, not files) is declared with outputs: [].
        meta = json.loads(self.db.execute("SELECT metadata FROM work_items WHERE id=?",(parent,)).fetchone()[0])
        self.db.execute("UPDATE work_items SET metadata=? WHERE id=?",(json.dumps({**meta,"outputs":[]}),parent))
        item_control.control(self.db,parent,"approve",notes="采用第三版",decision_id=decision["id"])
        job = claim(self.db,item_id=child)
        upstream = job["item"]["upstream_items"]["SAMPLE"]
        self.assertEqual(upstream["results"],{})
        self.assertEqual(upstream["delivery"],str(self.home/"samples"))
        self.assertEqual(upstream["gate_approval"]["id"],decision["id"])
        self.assertIn("采用第三版",runner.handoff_brief(job["item"]))

    def test_no_human_pass_for_missing_files_before_deliverables_check(self):
        path = Path(self.db.execute("SELECT path FROM projects WHERE id=?",(self.pid,)).fetchone()[0])
        flow = yaml.safe_load(path.read_text("utf-8-sig"))
        check = flow["stages"][1]
        check["script"] = "scripts/deliverables_check.py"
        (path.parent/check["script"]).write_text("# fixture","utf-8")
        flows.activate(self.db,path,source=yaml.safe_dump(flow),write=True)
        item = self.item("ASSET")
        child = self.item("PACK",depends_on=[["ASSET","prepare"]])
        job = claim(self.db,item_id=item)
        finish(self.db,job,"COMPLETED",{"verdict":"NEED_HUMAN","summary":"首次制作尚缺首样"},"")
        decision = self.pending(item)
        with self.assertRaisesRegex(ValueError,"尚未登记交付文件"):
            item_control.control(self.db,item,"accept",notes="继续做",decision_id=decision["id"])
        self.assertIsNone(claim(self.db,item_id=child))
        item_control.control(self.db,item,"answer",notes="按已签收首样开始制作",decision_id=decision["id"])
        made = claim(self.db,item_id=item)
        self.assertEqual(made["stage"]["id"],"prepare")
        delivered = self.home/"sample.md"
        delivered.write_text("首样定调记录","utf-8")
        finish(self.db,made,"COMPLETED",{"verdict":"NEED_HUMAN","summary":"请裁定首样",
               "attachments":[str(delivered)]},"")
        item_control.control(self.db,item,"accept",notes="采用此版",decision_id=self.pending(item)["id"])
        self.assertEqual(claim(self.db,item_id=item)["stage"]["id"],"check")

    def test_worker_question_blocker_and_stale_decisions(self):
        item = self.item("A")
        job = claim(self.db,item_id=item)
        finish(self.db,job,"COMPLETED",{"verdict":"NEED_HUMAN","summary":"格式？"},"")
        first = self.pending(item)
        self.assertEqual(first["reason"],"WORKER_QUESTION")
        item_control.control(self.db,item,"answer",notes="PNG",decision_id=first["id"])
        job = claim(self.db,item_id=item)
        self.assertEqual(job["stage"]["id"],"prepare")
        self.assertEqual(job["item"]["human_notes"]["notes"],"PNG")
        finish(self.db,job,"COMPLETED",{"verdict":"BLOCKED","summary":"缺少素材"},"")
        current = self.pending(item)
        for action in ("freeze","repair","approve","return","rerun"):
            with self.subTest(action=action), self.assertRaisesRegex(ValueError,"已变更"):
                item_control.control(self.db,item,action,target="prepare",notes="旧记录",worker=1,decision_id=first["id"])
        with self.assertRaises(ValueError):
            item_control.control(self.db,item,"approve",decision_id=current["id"])
        item_control.control(self.db,item,"repair",notes="素材已补齐",decision_id=current["id"])
        job = claim(self.db,item_id=item)
        self.assertEqual(job["stage"]["id"],"prepare")
        self.assertEqual(job["item"]["human_notes"]["notes"],"素材已补齐")

    def test_old_open_questions_and_actual_gates_migrate_once(self):
        pre = self.item("ASK",question="风格？")
        gate = self.item("GATE",stage="signoff")
        self.assertIsNone(claim(self.db,item_id=gate))
        worker = self.item("WORK")
        job = claim(self.db,item_id=worker)
        finish(self.db,job,"COMPLETED",{"verdict":"NEED_HUMAN","summary":"颜色？"},"")
        self.db.execute("UPDATE decisions SET reason='STAGE_NEED_HUMAN'")
        self.db.execute("DELETE FROM settings WHERE key='decision_origins_v1'")
        schema.init(self.home).close()
        schema.init(self.home).close()
        self.assertEqual(self.pending(pre)["reason"],"PRESTART_QUESTION")
        self.assertEqual(self.pending(worker)["reason"],"WORKER_QUESTION")
        self.assertEqual(self.pending(gate)["reason"],"STAGE_NEED_HUMAN")
        item_control.control(self.db,gate,"approve",decision_id=self.pending(gate)["id"])
        self.assertEqual(self.db.execute("SELECT status FROM work_items WHERE id=?",(gate,)).fetchone()[0],"DONE")

    def test_command_line_displays_question_id_and_checks_it_before_answering(self):
        item = self.item("CLI",question="给谁看？")
        d = self.pending(item)["id"]
        cmd = [sys.executable,"-m","game_loop_studio","--data-dir",str(self.home)]
        status = subprocess.run(cmd+["status"],capture_output=True,encoding="utf-8",check=True)
        self.assertIn(f"决定 #{d}  给谁看？",status.stdout)
        def answer(token):
            return subprocess.run(cmd+["answer",str(item),"--decision",str(token),"测试组"],
                                  capture_output=True,encoding="utf-8")
        self.assertNotEqual(answer(d+1).returncode,0)
        self.assertEqual(answer(d).returncode,0)
        self.assertEqual(claim(self.db,item_id=item)["item"]["human_notes"]["notes"],"测试组")

    def test_exact_review_worker_reserved_for_one_claim(self):
        path = self.home/"review.yaml"
        (self.home/"review.md").write_text("验收清单","utf-8")
        stage = {"kind":"agent","required_capabilities":["review"],"use_item_pin":False,"prompt_file":"review.md",
                 "review_order":["codex"],"worker_routes":{"codex":{},"agy":{"lane":"model"}}}
        path.write_text(yaml.safe_dump({"id":"reviews","name":"验收","schema_version":1,"capabilities":{"review":"验收"},
                        "stages":[dict(stage,id="A",name="首轮",transitions={"PASS":"B"}),
                                  dict(stage,id="B",name="复验",transitions={"PASS":"done"}),
                                  {"id":"done","name":"完成","kind":"terminal"}]},allow_unicode=True),"utf-8")
        self.pid = flows.activate(self.db,path)
        item = self.item("R",metadata={"lane":"model"})
        codex = self.db.execute("SELECT id FROM workers WHERE backend='codex'").fetchone()[0]
        agy = self.db.execute("SELECT id FROM workers WHERE backend='agy'").fetchone()[0]
        self.db.execute("UPDATE workers SET role='PRIMARY' WHERE id IN (?,?)",(codex,agy))
        item_control.control(self.db,item,"pin",worker=codex)
        job = claim(self.db,item_id=item)
        self.assertEqual(job["worker"]["id"],codex)
        finish(self.db,job,"COMPLETED",{"verdict":"BLOCKED","summary":"复查"},"")
        d = self.pending(item)["id"]
        self.db.execute("UPDATE workers SET auth_error=1 WHERE id=?",(agy,))
        with self.assertRaisesRegex(ValueError,"需要登录"):
            item_control.control(self.db,item,"rerun",worker=agy,decision_id=d)
        self.assertEqual(self.pending(item)["id"],d)
        self.db.execute("UPDATE workers SET auth_error=0 WHERE id=?",(agy,))
        # The stage assignment's condition (lane=model) does not match, but an explicit 「指定工人重跑」 overrides it:
        # who works a stage is a preference of the task group, not a gate in the flow.
        self.db.execute("""UPDATE work_items SET metadata='{"acceptance":["按工单交付"]}' WHERE id=?""",(item,))
        item_control.control(self.db,item,"rerun",worker=agy,decision_id=d)
        self.db.execute("UPDATE workers SET role='DISABLED' WHERE id=?",(agy,))
        self.assertIsNone(claim(self.db,item_id=item))
        items = self.db.execute("SELECT * FROM work_items WHERE project=?",(self.pid,)).fetchall()
        predicted = project_queue(self.db,self.pid,flows.project_flow(self.db,self.pid),items)
        self.assertIn("Antigravity 已停用",predicted[item][3])
        self.db.execute("UPDATE workers SET role='PRIMARY' WHERE id=?",(agy,))
        self.assertIsNone(claim(self.db,item_id=item,worker_backend="codex"))
        job = claim(self.db,item_id=item)
        self.assertEqual(job["worker"]["id"],agy)
        assignment = self.db.execute("SELECT assignment FROM stage_runs WHERE id=?",(job["run"],)).fetchone()[0]
        self.assertIn("本次指定重跑",assignment)
        self.assertEqual(self.db.execute("SELECT pinned FROM work_items WHERE id=?",(item,)).fetchone()[0],codex)
        finish(self.db,job,"COMPLETED",{"verdict":"PASS","summary":"交付"},"")
        self.assertEqual(claim(self.db,item_id=item)["worker"]["id"],codex)
        self.assertFalse(self.db.execute("SELECT * FROM rerun_requests").fetchall())

    def test_ui_answer_stays_bound_while_dialog_is_open(self):
        from PySide6.QtWidgets import QApplication,QInputDialog
        from game_loop_studio.ui import Window
        app = QApplication.instance() or QApplication([])
        item = self.item("ASK",question="请选择配色",metadata={"acceptance":["背景清晰"]})
        self.item("NEXT",depends_on=[["ASK","DONE"]])
        w = Window(self.home)
        try:
            w.refresh()
            self.assertIn("背景清晰",w.question.toPlainText())
            self.assertIn("1 个工作项正在等待",w.question.toPlainText())
            self.assertIn("填写答复",w.approve_button.text())
            self.assertFalse(w.rerun_button.isEnabled())
            old = self.pending(item)["id"]
            def replaced(*args,**kwargs):
                store.open_decision(self.db,item,"PRESTART_QUESTION","请选择字体")
                w.refresh()
                return "暖色",True
            with patch("game_loop_studio.ui.note_dialog",side_effect=replaced), self.assertRaisesRegex(ValueError,"已变更"):
                w.item_action("answer",True)
            self.assertNotEqual(old,self.pending(item)["id"])
            with patch("game_loop_studio.ui.note_dialog",return_value=("黑体",True)):
                w.approve_button.click()
            self.assertIsNone(self.pending(item))
            self.assertEqual(claim(self.db,item_id=item)["item"]["human_notes"]["notes"],"黑体")
        finally:
            w.close()
            app.processEvents()

    def test_ui_two_clicks_approve_one_gate_and_keep_prior_evidence(self):
        from PySide6.QtWidgets import QApplication
        from game_loop_studio.ui import Window
        app = QApplication.instance() or QApplication([])
        item = self.item("FIRST",metadata={"acceptance":["尺寸合规"]})
        for conclusion,file in (("PASS","first.png"),("REWORK","changes.txt"),("PASS","fixed.png"),("PASS","accepted.txt")):
            job = claim(self.db,item_id=item)
            finish(self.db,job,"COMPLETED",{"verdict":conclusion,"summary":"检查","feedback":"扩大前景",
                   "attachments":[file]},"")
        self.assertIsNone(claim(self.db,item_id=item))
        second = self.item("SECOND",stage="signoff")
        self.assertIsNone(claim(self.db,item_id=second))
        w = Window(self.home)
        try:
            w.refresh()
            self.assertEqual(w.decision_id,self.pending(item)["id"])
            self.assertIn("默认回到「生成交付清单」",w.question.toPlainText())
            self.assertEqual(w.decision_attachments,["accepted.txt","fixed.png","changes.txt","first.png"])
            w.approve_button.click()
            w.approve_button.click()
            self.assertIsNone(self.pending(item))
            self.assertIsNotNone(self.pending(second))
        finally:
            w.close()
            app.processEvents()

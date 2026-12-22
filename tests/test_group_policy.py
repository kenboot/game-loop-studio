"""Task group settings: delivery mode, one completion standard every worker and sign-off sees, and group rules —
including rules made from a decision and one answer applied to every item stuck on the same question."""
import json
import os
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM","offscreen")

from game_loop_studio import diagnosis,flows,group_policy as policy,item_import,projects,schema,store
from game_loop_studio.runner import handoff_brief
from game_loop_studio.scheduler import handoff

ROOT = Path(__file__).resolve().parents[1]


class PolicyTest(unittest.TestCase):
    def setUp(self):
        (ROOT/".test-runs").mkdir(exist_ok=True)
        tmp = tempfile.TemporaryDirectory(dir=ROOT/".test-runs")
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.home = self.tmp/"studio"
        self.db = schema.init(self.home)
        self.addCleanup(self.db.close)
        self.pid,_ = projects.create_group(self.db,self.home,"纸上花园","音频制作",("template","audio_production"))
        item_import.import_items(self.db,self.pid,[{"id":"S1","title":"破水"},{"id":"S2","title":"帆风"}])

    def item(self, key):
        return self.db.execute("SELECT * FROM work_items WHERE external_id=?",(key,)).fetchone()

    def test_files_mode_keeps_delivery_routes(self):
        policy.set_delivery(self.db,self.home,self.pid,policy.FILES)
        by_id = {s["id"]:s for s in flows.project_flow(self.db,self.pid)["stages"]}
        self.assertNotIn("integrate",by_id)
        self.assertEqual(by_id["mix_review"]["transitions"]["PASS"],"listen_signoff")
        self.assertEqual(policy.settings(self.db,self.pid)["integration_stages"],[])
        self.assertEqual(diagnosis.integration_gaps(self.db,self.pid),[])

    def test_integrate_mode_rejected_before_creating_rules_or_versions(self):
        repo = self.tmp/"game"
        repo.mkdir()
        subprocess.run(["git","init","-q"],cwd=repo,check=True)
        version = self.db.execute("SELECT active_version FROM projects WHERE id=?",(self.pid,)).fetchone()[0]
        with self.assertRaisesRegex(ValueError,"项目侧"):
            policy.set_delivery(self.db,self.home,self.pid,policy.INTEGRATE,str(repo),"Godot 4.3")
        self.assertEqual(self.db.execute("SELECT active_version FROM projects WHERE id=?",(self.pid,)).fetchone()[0],version)
        self.assertEqual(policy.settings(self.db,self.pid)["rules"],[])

    def test_standard_and_rules_reach_workers_and_signoffs(self):
        policy.set_standard(self.db,self.pid,"只交付 WAV，游戏接入另行安排")
        policy.add_rule(self.db,self.pid,"首轮只做 8 组首样","S1 的人工决定")
        s1 = self.item("S1")["id"]
        version = self.db.execute("SELECT active_version FROM projects WHERE id=?",(self.pid,)).fetchone()[0]
        with store.transaction(self.db):
            run = self.db.execute("""INSERT INTO stage_runs(item,version,stage,worker,attempt,status,started)
                                     VALUES(?,?,'sound_brief',1,1,'RUNNING',?)""",(s1,version,time.time())).lastrowid
        context = handoff(self.db,s1,run,{})
        self.assertEqual(context["group_rules"],["首轮只做 8 组首样"])
        brief = handoff_brief({"stage":"sound_brief",**context})
        self.assertIn("完成标准：只交付 WAV",brief)
        self.assertIn("- 首轮只做 8 组首样",brief)
        self.assertIn("本组完成标准：只交付 WAV",policy.gate_question(self.db,self.pid,"请试听"))
        rule = policy.settings(self.db,self.pid)["rules"][0]["id"]
        policy.remove_rule(self.db,rule)
        self.assertEqual(policy.prompt_context(self.db,self.pid)["rules"],[])

    def test_a_bare_ok_is_not_a_rule(self):
        for vague in ("OK","ok很好","可以。"):
            with self.assertRaisesRegex(ValueError,"太笼统"):
                policy.add_rule(self.db,self.pid,vague)
        with store.transaction(self.db):     # saved by an older version before the check existed
            self.db.execute("INSERT INTO group_rules(project,text,source,created) VALUES(?,?,?,?)",(self.pid,"ok","",time.time()))
        policy.add_rule(self.db,self.pid,"缺少游戏内实测时按 WAV 试听判断")
        self.assertEqual(policy.prompt_context(self.db,self.pid)["rules"],["缺少游戏内实测时按 WAV 试听判断"])

    def test_deleting_the_group_removes_its_rules(self):
        policy.add_rule(self.db,self.pid,"首轮只做 8 组首样")
        projects.create_group(self.db,self.home,"纸上花园","另一组")
        projects.delete_group(self.db,self.home,self.pid)
        self.assertEqual(self.db.execute("SELECT count(*) FROM group_rules").fetchone()[0],0)


class DecisionRuleTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from PySide6.QtWidgets import QApplication
        cls.app = QApplication.instance() or QApplication([])

    def test_one_answer_for_every_item_asking_the_same_thing(self):
        from game_loop_studio.ui import Window
        (ROOT/".test-runs").mkdir(exist_ok=True)
        tmp = tempfile.TemporaryDirectory(dir=ROOT/".test-runs")
        self.addCleanup(tmp.cleanup)
        w = Window(Path(tmp.name)/"studio")
        w.error = self.fail
        self.addCleanup(lambda:(setattr(w,"force_close",True),w.close()))
        pid,_ = projects.create_group(w.db,w.home,"纸上花园","音频制作",("template","audio_production"))
        item_import.import_items(w.db,pid,[{"id":f"S{n}","title":f"音效 {n}"} for n in range(1,5)])
        ids = [r[0] for r in w.db.execute("SELECT id FROM work_items WHERE project=? ORDER BY id",(pid,))]
        for iid in ids:
            with store.transaction(w.db):
                w.db.execute("UPDATE work_items SET stage='mix_review' WHERE id=?",(iid,))
            store.open_decision(w.db,iid,"WORKER_QUESTION","需要游戏内实测吗？" if iid!=ids[-1] else "缺少 WAV，请补交")
        w.project_list(pid)
        w.tabs.setCurrentIndex(1)
        w.select_row(w.queue,ids[0])
        self.assertEqual(len(w.same_stage_questions(ids[0],w.decision_id)),2)
        self.assertIn("同阶段还有 2 项",w.question.toPlainText())
        with mock.patch("game_loop_studio.ui.note_dialog",return_value=("不需要，只按 WAV 试听",True,[True,True])):
            message = w.item_action("answer",True)
        self.assertIn("另外 2 项已同样处理",message)
        pending = w.db.execute("""SELECT i.external_id,d.question FROM decisions d JOIN work_items i ON i.id=d.item
                                         WHERE i.project=? AND d.resolved IS NULL""",(pid,)).fetchall()
        self.assertEqual([tuple(row) for row in pending],[("S4","缺少 WAV，请补交")])
        self.assertEqual([r["text"] for r in policy.settings(w.db,pid)["rules"]],["不需要，只按 WAV 试听"])

    def test_ticking_rule_on_a_bare_ok_asks_for_real_wording(self):
        from game_loop_studio.ui import Window
        (ROOT/".test-runs").mkdir(exist_ok=True)
        tmp = tempfile.TemporaryDirectory(dir=ROOT/".test-runs")
        self.addCleanup(tmp.cleanup)
        w = Window(Path(tmp.name)/"studio")
        w.error = self.fail
        self.addCleanup(lambda:(setattr(w,"force_close",True),w.close()))
        pid,_ = projects.create_group(w.db,w.home,"纸上花园","音频制作",("template","audio_production"))
        item_import.import_items(w.db,pid,[{"id":"S1","title":"音效 1","acceptance":["按工单交付"]}])
        iid = w.db.execute("SELECT id FROM work_items WHERE project=?",(pid,)).fetchone()[0]
        with store.transaction(w.db):
            w.db.execute("UPDATE work_items SET stage='mix_review' WHERE id=?",(iid,))
        store.open_decision(w.db,iid,"WORKER_QUESTION","需要游戏内实测吗？")
        w.project_list(pid)
        w.tabs.setCurrentIndex(1)
        w.select_row(w.queue,iid)
        answers = [("OK",True,[True]),("不需要游戏内实测，按 WAV 试听判断",True)]
        with mock.patch("game_loop_studio.ui.note_dialog",side_effect=lambda *a,**k:answers.pop(0)) as dialog:
            message = w.item_action("answer",True)
        self.assertEqual(dialog.call_count,2)
        self.assertIn("太笼统",dialog.call_args.args[2])
        self.assertIn("已加入本组规则",message)
        self.assertEqual([r["text"] for r in policy.settings(w.db,pid)["rules"]],["不需要游戏内实测，按 WAV 试听判断"])


if __name__ == "__main__":
    unittest.main()

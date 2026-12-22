from routing_fixture import routing_group
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM","offscreen")

from game_loop_studio import item_control,item_import,packs,schema,store
from game_loop_studio.scheduler import claim,dependencies_ready,finish

ROOT = Path(__file__).resolve().parents[1]


class HumanJudgmentTest(unittest.TestCase):
    """A worker asking for a human judgment must be resolvable by that judgment, unlocking stage milestones."""

    def setUp(self):
        (ROOT/".test-runs").mkdir(exist_ok=True)
        self.tmp = tempfile.TemporaryDirectory(dir=ROOT/".test-runs")
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name)/"studio"
        self.db = schema.init(self.home)
        self.addCleanup(self.db.close)
        self.pid,_ = routing_group(self.db)
        store.set_paused(self.db,self.pid,False)
        self.db.execute("UPDATE workers SET role='PRIMARY'")
        item_import.import_items(self.db,self.pid,[
            {"id":"BOX-A","title":"盆栽","acceptance":["按工单交付"],"stage":"draft_review"},
            {"id":"BOX-B","title":"花洒","acceptance":["按工单交付"],"depends_on":[["BOX-A","draft_review"]]}])

    def ask(self, item=1, verdict="NEED_HUMAN"):
        job = claim(self.db,item_id=item)
        finish(self.db,job,"COMPLETED",{"verdict":verdict,"summary":"需要主美判断线条粗细",
                                        "feedback":"线条粗细是否可接受？","attachments":["E:/shot.png"]},"log")
        return self.db.execute("SELECT id,reason FROM decisions WHERE item=? AND resolved IS NULL",(item,)).fetchone()

    def test_accept_passes_the_stage_and_unlocks_milestone_dependents(self):
        decision = self.ask()
        self.assertEqual(decision["reason"],"WORKER_QUESTION")
        self.assertFalse(dependencies_ready(self.db,2))
        with self.assertRaisesRegex(ValueError,"判断"):
            item_control.control(self.db,1,"accept",notes="  ",decision_id=decision["id"])
        message = item_control.control(self.db,1,"accept",notes="线条粗细可接受，按现状进入材质",decision_id=decision["id"])
        self.assertIn("已按人工判断通过",message)
        self.assertIn("定稿制作",message)
        self.assertEqual(self.db.execute("SELECT stage FROM work_items WHERE id=1").fetchone()[0],"final_make")
        self.assertIn(("draft_review",),
                      [tuple(r) for r in self.db.execute("SELECT stage FROM passed_stages WHERE item=1")])
        self.assertTrue(dependencies_ready(self.db,2))
        run = self.db.execute("""SELECT worker,verdict,dispatch_mode,result FROM stage_runs
                                 WHERE item=1 ORDER BY id DESC LIMIT 1""").fetchone()
        self.assertEqual((run["worker"],run["verdict"],run["dispatch_mode"]),(None,"PASS","human"))
        self.assertEqual(json.loads(run["result"])["attachments"],["E:/shot.png"])
        # The next stage sees who passed the stage and why.
        nxt = claim(self.db,item_id=1)
        self.assertEqual(nxt["stage"]["id"],"final_make")
        self.assertEqual(nxt["item"]["stage_results"]["draft_review"]["worker"],"人工")
        self.assertIn("线条粗细可接受",nxt["item"]["human_notes"]["notes"])
        # BOX-B shares BOX-A's production workspace lock, so let that run return first.
        finish(self.db,nxt,"COMPLETED",{"verdict":"PASS","summary":"材质完成"},"log")
        dependent = claim(self.db,item_id=2)
        self.assertIsNotNone(dependent)
        self.assertIn("draft_review",dependent["item"]["upstream_items"]["BOX-A"]["results"])

    def test_coincident_clock_ticks_keep_the_note_for_exactly_one_completed_run(self):
        import time
        with patch("time.time", return_value=time.time()):
            decision = self.ask()
            item_control.control(self.db,1,"accept",notes="按绿色线稿继续",decision_id=decision["id"])
            job = claim(self.db,item_id=1)
            self.assertEqual(job["item"]["human_notes"]["notes"], "按绿色线稿继续")
            finish(self.db, job, "COMPLETED", {"verdict":"PASS","summary":"定稿完成"}, "")
            following = claim(self.db,item_id=1)
            self.assertEqual(following["item"]["human_notes"], {})

    def test_accept_on_last_review_finishes_the_item(self):
        self.db.execute("UPDATE work_items SET stage='final_review' WHERE id=1")
        decision = self.ask()
        item_control.control(self.db,1,"accept",notes="材质由主美签收",decision_id=decision["id"])
        self.assertEqual(self.db.execute("SELECT status FROM work_items WHERE id=1").fetchone()[0],"DONE")

    def test_accept_is_only_for_worker_questions(self):
        decision = self.ask(verdict="BLOCKED")
        self.assertEqual(decision["reason"],"STAGE_BLOCKED")
        with self.assertRaisesRegex(ValueError,"只有工人请人工判断"):
            item_control.control(self.db,1,"accept",notes="通过",decision_id=decision["id"])
        self.assertFalse(self.db.execute("SELECT 1 FROM passed_stages WHERE item=1").fetchone())

    def test_cli_accept(self):
        decision = self.ask()
        out = subprocess.run([sys.executable,"-m","game_loop_studio","--data-dir",str(self.home),"accept","1",
                              "--decision",str(decision["id"]),"主美认可"],capture_output=True,text=True,encoding="utf-8",timeout=60)
        self.assertEqual(out.returncode,0,out.stderr)
        self.assertIn("已按人工判断通过",out.stdout)


class HumanJudgmentUiTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from PySide6.QtWidgets import QApplication
        cls.app = QApplication.instance() or QApplication([])

    def test_button_offered_only_for_worker_questions(self):
        from game_loop_studio.ui import Window
        (ROOT/".test-runs").mkdir(exist_ok=True)
        with tempfile.TemporaryDirectory(dir=ROOT/".test-runs") as name:
            w = Window(Path(name))
            try:
                w.error = self.fail
                store.set_paused(w.db,w.pid,False)
                job = claim(w.db,item_id=1)
                finish(w.db,job,"COMPLETED",{"verdict":"NEED_HUMAN","summary":"清单命名需要确认","feedback":"用哪种命名？"},"log")
                w.refresh()
                w.tabs.setCurrentIndex(1)
                w.select_row(w.queue,1)
                self.assertTrue(w.accept_button.isEnabled())
                self.assertIn("按人工判断通过",w.question.toPlainText())
                with patch("game_loop_studio.ui.note_dialog",return_value=("沿用现有命名",True)):
                    w.accept_button.click()
                self.assertIn("已按人工判断通过",w.statusBar().currentMessage())
                self.assertEqual(w.db.execute("SELECT stage FROM work_items WHERE id=1").fetchone()[0],"check")
                store.open_decision(w.db,2,"STAGE_BLOCKED","工作区被占用","BLOCKED")
                w.refresh()
                w.select_row(w.queue,2)
                self.assertFalse(w.accept_button.isEnabled())
            finally:
                w.close()


if __name__ == "__main__":
    unittest.main()

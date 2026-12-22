import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM","offscreen")

from game_loop_studio import flows,item_control,item_import,packs,reporting,schema,store
from game_loop_studio.diagnosis import coverage,needs_action,open_decisions,queue_problems
from game_loop_studio.runner import handoff_brief
from game_loop_studio.scheduler import NO_MATCH,claim,finish,project_queue
from game_loop_studio.workflow import stages


class ChainFeedbackTest(unittest.TestCase):
    def setUp(self):
        root = Path(__file__).resolve().parents[1]/".test-runs"
        root.mkdir(exist_ok=True)
        self.tmp = tempfile.TemporaryDirectory(dir=root)
        self.home = Path(self.tmp.name)/"studio"
        self.db = schema.init(self.home)
        self.pid = packs.demo(self.db,self.home)
        store.set_paused(self.db,self.pid,False)

    def tearDown(self):
        self.db.close()
        self.tmp.cleanup()

    def done(self,job,v="PASS",feedback="意见"):
        finish(self.db,job,"COMPLETED",{"verdict":v,"summary":"回件 "+v,"feedback":feedback},"output.log")

    def test_handoff_carries_upstream_receipts_rework_trail_and_fresh_human_notes(self):
        self.done(claim(self.db))
        job = claim(self.db)
        self.assertEqual(job["stage"]["id"],"check")
        self.assertEqual(job["item"]["stage_results"]["prepare"]["verdict"],"PASS")
        self.assertEqual(job["item"]["rework_trail"],[])
        self.done(job,"REWORK","补齐尺寸")
        again = claim(self.db)
        self.assertEqual(again["stage"]["id"],"prepare")
        self.assertEqual(again["item"]["rework_trail"][-1]["feedback"],"补齐尺寸")
        self.assertIn("补齐尺寸",handoff_brief({**again["item"],"stage_name":"生成交付清单","attempt":2}))
        self.done(again)
        store.open_decision(self.db,1,"STAGE_NEED_HUMAN","请确认")
        message = item_control.control(self.db,1,"return","prepare","改为 256 尺寸")
        self.assertIn("已打回",message)
        self.assertIn("生成交付清单",message)
        human = claim(self.db)
        self.assertEqual(human["item"]["human_notes"]["notes"],"改为 256 尺寸")
        self.assertIn("人工处理意见",handoff_brief({**human["item"],"stage_name":"x","attempt":3}))
        self.done(human)
        # Notes stay with the run that received them, not every later stage.
        self.assertEqual(claim(self.db)["item"]["human_notes"],{})

    def test_daemon_check_reads_prepare_output_through_stage_results(self):
        subprocess.run([sys.executable,"-m","game_loop_studio","--data-dir",str(self.home),"daemon","--drain"],
                       check=True,timeout=45)
        run = self.db.execute("""SELECT id FROM stage_runs WHERE item=2 AND stage='check' ORDER BY id DESC LIMIT 1""").fetchone()[0]
        context = json.loads((self.home/"runs"/str(run)/"input.json").read_text("utf-8"))
        self.assertIn("prepare",context["stage_results"])
        self.assertEqual(context["rework_trail"][0]["stage"],"check")

    def test_structural_gaps_are_explained_and_flagged(self):
        self.db.execute("UPDATE workers SET tags='[]' WHERE backend='script'")
        flow = flows.project_flow(self.db,self.pid)
        items = self.db.execute("SELECT * FROM work_items").fetchall()
        queue = project_queue(self.db,self.pid,flow,items)
        reason = queue[1][3]
        self.assertTrue(reason.startswith(NO_MATCH),reason)
        self.assertIn("verify",reason)
        self.assertTrue(needs_action(reason))
        self.assertFalse(needs_action("本地脚本 并发已满"))
        problems = queue_problems(queue,stages(flow))
        self.assertEqual(problems[0][2],2)
        self.assertEqual(len(coverage(self.db,flow)),2)
        body = reporting.make_digest(self.db,self.home,self.pid).read_text("utf-8")
        self.assertIn("## 需要处理",body)
        self.assertIn("无法自动派出",body)

    def test_rework_without_exit_names_the_missing_route(self):
        job = claim(self.db)
        self.assertEqual(job["stage"]["id"],"prepare")
        self.done(job,"REWORK")
        row = self.db.execute("SELECT reason,question FROM decisions WHERE item=1").fetchone()
        self.assertEqual(row["reason"],"NO_REWORK_ROUTE")
        self.assertIn("返修出口",row["question"])

    def test_digest_period_statistics(self):
        self.done(claim(self.db))
        self.done(claim(self.db),"REWORK")
        body = reporting.make_digest(self.db,self.home,self.pid).read_text("utf-8")
        self.assertIn("## 本期统计",body)
        self.assertIn("回件 2 次",body)
        self.assertIn("本地脚本：2 次",body)

    def test_decisions_rank_only_pending_milestones_and_report_manual_completion(self):
        item_import.import_items(self.db,self.pid,[{"id":"LATER","title":"下一份交付",
            "depends_on":[["DEMO-02","prepare"],["DEMO-02","check"]]}])
        store.open_decision(self.db,1,"STAGE_NEED_HUMAN","确认第一项")
        store.open_decision(self.db,2,"STAGE_BLOCKED","缺原稿","BLOCKED")
        rows = open_decisions(self.db,self.pid)
        self.assertEqual([(r["item_id"],r["waiting_count"]) for r in rows],[(2,2),(1,1)])
        self.db.executemany("INSERT INTO passed_stages VALUES(2,?)",[("prepare",),("check",)])
        self.assertEqual([r["waiting_count"] for r in open_decisions(self.db,self.pid)],[1,1])
        first = reporting.make_digest(self.db,self.home,self.pid).read_text("utf-8")
        self.assertIn("阶段阻塞",first)
        self.assertIn("缺原稿",first)
        self.assertIn(f"gls://project/{self.pid}/decision/{rows[0]['decision_id']}",first)
        self.db.execute("UPDATE work_items SET stage='signoff' WHERE id=1")
        item_control.control(self.db,1,"approve")
        second = reporting.make_digest(self.db,self.home,self.pid).read_text("utf-8")
        self.assertIn("本期完成工作项 1 件",second)
        self.assertIn("人工处理 1 次",second)
        self.assertIn("回件 0 次",second)


class DesktopFeedbackTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from PySide6.QtWidgets import QApplication
        cls.app = QApplication.instance() or QApplication([])

    def test_worker_edit_decision_preview_and_stall_banner(self):
        from game_loop_studio.ui import Window
        from game_loop_studio.worker_ui import edit_worker
        root = Path(__file__).resolve().parents[1]/".test-runs"
        root.mkdir(exist_ok=True)
        with tempfile.TemporaryDirectory(dir=root) as name:
            w = Window(Path(name))
            errors = []
            w.error = errors.append
            try:
                worker = w.db.execute("SELECT * FROM workers WHERE backend='codex'").fetchone()
                with patch("game_loop_studio.worker_ui.QDialog.exec",return_value=1), \
                     patch("game_loop_studio.worker_ui.QSpinBox.value",return_value=2):
                    # Changing fields but not the name used to raise KeyError and roll back.
                    self.assertEqual(edit_worker(w,w.db,worker),"已保存工人 Codex")
                self.assertEqual(w.db.execute("SELECT capacity FROM workers WHERE id=?",(worker["id"],)).fetchone()[0],2)
                store.open_decision(w.db,1,"STAGE_NEED_HUMAN","请确认交付")
                w.refresh()
                self.assertIn("需你决定 · 1",w.tabs.tabText(1))
                text = w.question.toPlainText()
                self.assertIn("处理方式",text)
                self.assertIn("批准 → 进入「核对交付清单」",text)
                self.assertTrue(w.approve_button.isEnabled())
                w.do(lambda:w.item_action("approve",True))()
                self.assertIn("已批准",w.statusBar().currentMessage())
                w.db.execute("UPDATE workers SET tags='[]' WHERE backend='script'")
                w.refresh_board()
                self.assertFalse(w.action_panel.isHidden())
                self.assertIn("无法自动派出",w.action_choice.currentText())
                self.assertEqual(w.action_button.text(),"配置工人")
                w.action_button.click()
                self.assertEqual(w.tabs.currentIndex(),3)
                self.assertFalse(errors,errors)
            finally:
                w.close()

    def test_follow_dependency_and_resolved_report_link(self):
        from PySide6.QtCore import QUrl
        from game_loop_studio.ui import Window
        from game_loop_studio.widgets import selected
        root = Path(__file__).resolve().parents[1]/".test-runs"
        root.mkdir(exist_ok=True)
        with tempfile.TemporaryDirectory(dir=root) as name:
            w = Window(Path(name))
            try:
                w.search.setText("DEMO-03")
                self.assertIn("前置待完成",w.detail.toPlainText())
                w.detail.anchorClicked.emit(QUrl(f"gls://project/{w.pid}/item/2"))
                self.assertEqual(selected(w.board),2)
                store.open_decision(w.db,2,"STAGE_BLOCKED","缺少原稿","BLOCKED")
                w.refresh()
                self.assertIn("1 项等候",w.action_choice.currentText())
                w.action_button.click()
                self.assertEqual((w.tabs.currentIndex(),selected(w.queue)),(1,2))
                w.report()
                dec = w.db.execute("SELECT id FROM decisions WHERE item=2").fetchone()[0]
                url = QUrl(f"gls://project/{w.pid}/decision/{dec}")
                self.assertIn(url.toString(),w.report_view.toHtml())
                item_control.control(w.db,2,"freeze")
                w.refresh()
                w.tabs.setCurrentIndex(6)
                w.report_view.anchorClicked.emit(url)
                self.assertEqual((w.tabs.currentIndex(),selected(w.board)),(0,2))
                self.assertIn("已处理",w.statusBar().currentMessage())
            finally:
                w.close()

    def test_quick_entry_preserves_input_and_creates_a_linked_task(self):
        from PySide6.QtWidgets import QComboBox,QDialogButtonBox,QLineEdit,QPlainTextEdit
        from game_loop_studio.ui import Window
        from game_loop_studio.widgets import selected
        root = Path(__file__).resolve().parents[1]/".test-runs"
        root.mkdir(exist_ok=True)
        with tempfile.TemporaryDirectory(dir=root) as name:
            w = Window(Path(name))
            try:
                dlg = w.add_item()
                title,identifier = dlg.findChildren(QLineEdit)
                title.setText("核对界面音效")
                brief,acceptance = dlg.findChildren(QPlainTextEdit)
                brief.setPlainText("在背包实机界面试听")
                acceptance.setPlainText("确认只播放一次\n取消也有反馈")
                dependency = dlg.findChild(QComboBox)
                dependency.setCurrentIndex(dependency.findData("DEMO-02"))
                buttons = dlg.findChild(QDialogButtonBox)
                create = next(b for b in buttons.buttons() if b.text()=="创建并入队")
                identifier.setText("DEMO-02")
                create.click()
                # An ID collision leaves the form intact, allowing automatic allocation.
                self.assertTrue(dlg.isVisible())
                self.assertEqual(title.text(),"核对界面音效")
                identifier.clear()
                create.click()
                item = w.db.execute("SELECT * FROM work_items WHERE title='核对界面音效'").fetchone()
                self.assertEqual(item["id"],selected(w.board))
                self.assertEqual(item["status"],"WAITING_DEPS")
                self.assertEqual(json.loads(item["metadata"])["acceptance"],["确认只播放一次","取消也有反馈"])
                self.assertIn("DEMO-02",w.detail.toPlainText())
                self.assertIn("取消也有反馈",w.detail.toPlainText())
                self.assertEqual(w.db.execute("SELECT count(*) FROM work_items").fetchone()[0],4)
            finally:
                w.close()


if __name__ == "__main__":
    unittest.main()

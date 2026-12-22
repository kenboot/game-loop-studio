import os
import tempfile
import time
import unittest
from unittest.mock import patch
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM","offscreen")

from PySide6.QtWidgets import QApplication
from game_loop_studio import item_control,item_import,projects,store
from game_loop_studio.daemon import exclusive
from game_loop_studio.ui import Window


class DesktopTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])
        (Path(__file__).resolve().parents[1]/".test-runs").mkdir(exist_ok=True)

    def test_offline_queue_search_and_scope_follow_current_group(self):
        with tempfile.TemporaryDirectory(dir=Path(__file__).resolve().parents[1]/".test-runs") as name:
            w = Window(Path(name))
            try:
                w.error = self.fail
                store.set_paused(w.db,w.pid,False)
                item_import.import_items(w.db,w.pid,[{"id":"ASK","title":"交付预览","question":"用哪种格式？"}])
                w.tick()
                self.assertEqual(w.run_button.text(),"启动调度")
                self.assertIn("已停止",w.daemon_label.text())
                self.assertIn("启动调度",w.call_reason.text())
                w.search.setText("找不到的名称")
                w.filter.setCurrentIndex(w.filter.findData("DONE"))
                self.assertEqual(w.board.rowCount(),0)
                self.assertIn("没有匹配",w.board.empty)
                w.clear_filters.click()
                self.assertEqual(w.board.rowCount(),4)
                w.tabs.setCurrentWidget(w.insights_view.parentWidget())
                new,_ = projects.create_group(w.db,w.home,"新项目","音效")
                w.project_list(new)
                self.assertIn("新项目 · 音效",w.insights_view.toPlainText().splitlines()[0])
                w.tabs.setCurrentIndex(0)
                self.assertIn("还没有工作项",w.board.empty)
                self.assertTrue(w.clear_filters.isHidden())
            finally:
                w.close()

    def test_other_group_reminder_opens_its_decision_without_auto_switch(self):
        with tempfile.TemporaryDirectory(dir=Path(__file__).resolve().parents[1]/".test-runs") as name:
            w = Window(Path(name))
            try:
                w.error = self.fail
                w.show()
                current = w.pid
                other,_ = projects.create_group(w.db,w.home,"游戏","配音")
                item_import.import_items(w.db,other,[{"id":"ASK","title":"旁白","question":"用哪种语言？"}])
                store.set_paused(w.db,other,False)
                with patch.object(w,"call_human",wraps=w.call_human) as alert:
                    w.tick()
                    w.refresh()
                    self.assertEqual(alert.call_count,1)
                    self.assertEqual(w.pid,current)
                    self.assertEqual(w.nav.buttons[1].badge,1)
                    self.assertEqual(w.metrics["decision"].text(),"0")
                    self.assertFalse(w.other_groups.isHidden())
                    self.assertIn("游戏 · 配音",w.other_groups.menu().actions()[0].text())
                    self.assertFalse(w.toast.action_button.isHidden())
                    w.toast.action_button.click()
                    self.assertEqual(w.pid,other)
                    self.assertEqual(w.tabs.currentIndex(),1)
                    self.assertIn("用哪种语言",w.question.toPlainText())
                    self.assertTrue(w.approve_button.isEnabled())
                    self.assertEqual(alert.call_count,1)
                    w.project_list(current)
                    w.other_groups.menu().actions()[0].trigger()
                    self.assertEqual(w.pid,other)
                    item = w.current_item(True)
                    previous = w.decision_id
                    item_control.control(w.db,item,"answer",notes="普通话",decision_id=previous)
                    store.open_decision(w.db,item,"WORKER_QUESTION","需要背景音乐吗？")
                    w.project_list(current)
                    message = w.open_group_call(other,("decision",previous))
                    self.assertIn("已处理",message)
                    self.assertEqual(w.tabs.currentIndex(),0)
                    self.assertEqual(w.db.execute("SELECT question FROM decisions WHERE item=? AND resolved IS NULL",(item,)).fetchone()[0],
                                     "需要背景音乐吗？")
            finally:
                w.close()

    def test_failed_dispatcher_start_keeps_queue_paused(self):
        root = Path(__file__).resolve().parents[1]/".test-runs"
        root.mkdir(exist_ok=True)
        with tempfile.TemporaryDirectory(dir=root) as name:
            w = Window(Path(name))
            errors = []
            w.error = errors.append
            try:
                with patch("game_loop_studio.ui.QProcess") as launcher:
                    launcher.return_value.startDetached.return_value = (True,123)
                    w.run_button.click()
                    launcher.return_value.startDetached.assert_called_once()
                w.starting -= 13
                w.tick()
                self.assertTrue(any("调度未能启动" in error for error in errors))
                self.assertEqual(w.db.execute("SELECT paused FROM projects WHERE id=?",(w.pid,)).fetchone()[0],1)
                self.assertIn("自动派单已暂停",w.queue_hint.text())
            finally:
                w.close()

    def test_start_approve_report_and_stop_from_window(self):
        root = Path(__file__).resolve().parents[1]/".test-runs"
        root.mkdir(exist_ok=True)
        with tempfile.TemporaryDirectory(dir=root) as name:
            home = Path(name)
            w = Window(home)
            errors = []
            w.error = errors.append
            w.designer.notify = errors.append
            try:
                w.show()
                self.app.processEvents()
                self.assertEqual([w.tabs.tabText(i) for i in range(5,7)],["设置","工作汇报"])
                self.assertEqual(w.board.rowCount(),3)
                self.assertIn("自动派单已暂停",w.queue_hint.text())
                self.assertEqual(w.board.item(0,0).text(),"1")
                w.search.setText("DEMO-02")
                self.assertEqual(w.board.item(0,0).text(),"2")
                with patch("game_loop_studio.ui.QInputDialog.getInt",return_value=(50,True)):
                    w.priority_button.click()
                self.assertEqual(w.board.item(0,0).text(),"1")
                self.assertEqual(w.board.item(0,1).text(),"50")
                self.assertEqual(w.db.execute("SELECT count(*) FROM stage_runs").fetchone()[0],0)
                w.search.clear()
                self.assertEqual(w.files_button.text(),"打开交付文件与日志")
                self.assertFalse(w.files_button.isEnabled())
                self.assertTrue(all(not lamp.icon().isNull() for lamp in w.lamps.values()))
                w.tabs.setCurrentIndex(2)
                graph = w.designer
                graph.select("check")
                graph.fields["name"].setText("回件复核")
                graph.update_stage()
                self.assertEqual(graph.nodes["check"].stage["name"],"回件复核")
                graph.nodes["check"].setPos(223,147)
                self.assertEqual(graph.nodes["check"].stage["ui"],{"x":220,"y":150})
                w.run_button.click()
                self.assertFalse(errors,errors)
                deadline = time.monotonic()+30
                while not w.queue.rowCount() and time.monotonic()<deadline:
                    self.app.processEvents()
                    time.sleep(0.05)
                self.assertEqual(w.queue.rowCount(),1)
                self.assertTrue(w.files_button.isEnabled())
                self.assertIn("累计执行用时",w.detail.toPlainText())
                w.tabs.setCurrentIndex(1)
                w.item_action("approve",True)
                w.refresh()
                self.assertEqual(w.metrics["done"].text(),"3")
                self.assertEqual(w.queue.rowCount(),0)
                w.tabs.setCurrentIndex(6)
                w.report()
                self.assertIn("已完成 · 3",w.report_view.toPlainText())
            finally:
                w.close()
            db = store.connect(home)
            try:
                deadline = time.monotonic()+25
                while time.monotonic()<deadline:
                    stopped = db.execute("SELECT value FROM settings WHERE key='daemon_seen'").fetchone()
                    if stopped and stopped[0]=="0":
                        with exclusive(home/"daemon.lock") as released:
                            if released:
                                # The detached interpreter releases its database lock just
                                # before exit. Windows can still hold redirected stderr/stdout
                                # for a moment. Require the test log to be movable as well.
                                try:
                                    (home / "daemon.log").rename(home / "stopped.log")
                                except PermissionError as exc:
                                    if getattr(exc, "winerror", None) != 32:
                                        raise
                                else:
                                    break
                    time.sleep(0.1)
                else:
                    self.fail("关窗后调度未安全停止")
            finally:
                db.close()

"""Running in the background: tray icon, what closing the window does, one workbench per data folder, start with Windows."""
import os
import tempfile
import time
import unittest
from concurrent.futures import Future
from pathlib import Path
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM","offscreen")

from PySide6.QtWidgets import QApplication,QSystemTrayIcon

from game_loop_studio import tray

ROOT = Path(__file__).resolve().parents[1]


class InstanceTest(unittest.TestCase):
    def test_second_launch_wakes_the_first(self):
        with tempfile.TemporaryDirectory() as name:
            first,second = tray.Instance(name),tray.Instance(name)
            self.assertTrue(first.claim())
            try:
                self.assertFalse(second.claim())
                self.assertFalse(first.woken())
                second.wake_other()
                self.assertTrue(first.woken())
                self.assertFalse(first.woken())       # one request, one wake-up
            finally:
                first.handle.close()
            third = tray.Instance(name)
            self.assertTrue(third.claim())           # released when the first one ends
            third.handle.close()

    def test_launch_hands_over_to_a_running_copy(self):
        from game_loop_studio import ui
        with tempfile.TemporaryDirectory() as name:
            running = tray.Instance(name)
            self.assertTrue(running.claim())
            try:
                self.assertEqual(ui.launch(Path(name)),0)
                self.assertTrue(running.woken())
            finally:
                running.handle.close()


class AutostartTest(unittest.TestCase):
    def setUp(self):
        self.registry = {}
        self.exe = Path(tempfile.gettempdir())/"Game Loop Studio.exe"
        for target,value in (("_read_run",lambda:self.registry.get("value")),
                             ("_write_run",lambda command:self.registry.update(value=command)),
                             ("launcher_path",lambda:self.exe),("autostart_supported",lambda:True)):
            patcher = mock.patch.object(tray,target,value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_turn_on_and_off(self):
        home = Path(tempfile.gettempdir())/"gls-data"
        self.assertEqual(tray.autostart_state(home)[0],False)
        self.assertIn("已开启",tray.set_autostart(home,True))
        command = self.registry["value"]
        self.assertIn(str(self.exe),command)
        self.assertIn("--hidden",command)
        self.assertIn(str(home.resolve()),command)
        self.assertEqual(tray.autostart_state(home),(True,tray.autostart_state(home)[1]))
        self.assertNotIn("另一份",tray.autostart_state(home)[1])
        tray.set_autostart(home,False)
        self.assertIsNone(self.registry["value"])

    def test_points_elsewhere_is_explained(self):
        self.registry["value"] = '"D:\\other\\Game Loop Studio.exe" --hidden'
        on,note = tray.autostart_state(Path(tempfile.gettempdir())/"gls-data")
        self.assertTrue(on)
        self.assertIn("另一份",note)

    def test_needs_a_launcher(self):
        with mock.patch.object(tray,"launcher_path",lambda:None):
            with self.assertRaises(ValueError) as caught:
                tray.set_autostart(Path("data"),True)
        self.assertIn("启动程序",str(caught.exception))
        self.assertNotIn("value",self.registry)


class TrayWindowTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def make(self, available=True):
        from game_loop_studio.ui import Window
        (ROOT/".test-runs").mkdir(exist_ok=True)
        tmp = tempfile.TemporaryDirectory(dir=ROOT/".test-runs")
        self.addCleanup(tmp.cleanup)
        with mock.patch.object(QSystemTrayIcon,"isSystemTrayAvailable",return_value=available):
            w = Window(Path(tmp.name))
        w.error = self.fail
        def quit_for_real():
            w.force_close = True
            w.close()
        self.addCleanup(quit_for_real)
        w.show()
        self.app.processEvents()
        return w

    def test_tray_shows_dispatch_state(self):
        w = self.make()
        self.assertTrue(w.tray_ui.available)
        w.refresh()
        tip = w.tray.toolTip()
        self.assertIn(w.project_title(),tip)
        self.assertIn(w.daemon_text,tip)
        self.assertEqual(w.tray_ui.toggle_action.text(),w.run_button.text())
        self.assertIn(w.daemon_text,w.tray_ui.status_action.text())
        self.assertFalse(w.tray.icon().isNull())

    def test_idle_refresh_removes_expired_probe_from_global_occupancy(self):
        import time
        w = self.make()
        worker = w.db.execute("SELECT id FROM workers WHERE backend='agy'").fetchone()[0]
        w.db.execute("UPDATE workers SET capacity=1 WHERE id=?",(worker,))
        now = time.time()
        eid = w.db.execute("""INSERT INTO executions(worker,backend,model,started,updated,activity,source_dir)
            VALUES(?,'agy','',?,?,'试调用','probe')""",(worker,now,now)).lastrowid
        w.tick()
        row = next(row for row in range(w.workers.rowCount()) if w.workers.item(row,0).text()=="Antigravity")
        w.workers.selectRow(row)
        self.assertEqual(w.metrics["running"].text(),"0")
        self.assertIn(f"试调用 #{eid}",w.metric_cards["running"].toolTip())
        self.assertIn("全工作台 1/1",w.usage_detail.text())
        w.queue_refresh_due = 0
        with mock.patch("time.time",return_value=now+901):
            w.tick()
        self.assertIn("全工作台 0/1",w.usage_detail.text())
        self.assertNotIn("试调用 #",w.metric_cards["running"].toolTip())

    def test_execution_progress_updates_usage_without_rebuilding_the_board(self):
        w = self.make()
        w.queue_refresh_due = time.monotonic()+60
        worker = w.db.execute("SELECT id FROM workers WHERE backend='agy'").fetchone()[0]
        now = time.time()
        eid = w.db.execute("""INSERT INTO executions(worker,backend,model,started,updated,activity,source_dir)
            VALUES(?,'agy','',?,?,'试调用','probe')""",(worker,now,now)).lastrowid
        w.tick()
        w.db.execute("UPDATE executions SET updated=?,called=1,total_tokens=42 WHERE id=?",(now+1,eid))
        with mock.patch.object(w,"refresh",wraps=w.refresh) as full, \
                mock.patch.object(w,"refresh_board",wraps=w.refresh_board) as board:
            w.tick()
        full.assert_not_called()
        board.assert_not_called()
        self.assertEqual(w.today_usage[worker]["tokens"],42)

    def test_prerequisite_filter_shows_waiting_items_with_named_dependencies(self):
        w = self.make()
        w.filter.setCurrentIndex(w.filter.findData("WAITING_DEPS"))
        self.assertEqual(w.board.rowCount(),1)
        self.assertEqual(w.board.item(0,2).text(),"DEMO-03")
        self.assertIn("DEMO-01",w.board.item(0,5).text())

    def test_closing_during_a_tick_defers_db_shutdown_until_it_returns(self):
        import sqlite3
        w = self.make()
        w.force_close = True
        report_timer = w.handoff_panel.timer
        report_timer.start(60000)
        def close_while_polling():
            w.close()
            self.assertFalse(report_timer.isActive())
            self.assertEqual(w.db.execute("SELECT 1").fetchone()[0],1)
            w.tick()
        with mock.patch.object(w,"check_planning",side_effect=close_while_polling) as check:
            w.tick()
            w.tick()
        check.assert_called_once()
        with self.assertRaises(sqlite3.ProgrammingError):
            w.db.execute("SELECT 1")

    def test_latest_planning_notification_opens_its_brief(self):
        from game_loop_studio import brief_ui,briefs,projects
        w = self.make()
        first = w.pid
        other = projects.create_project(w.db,w.home,"配音")
        bid = briefs.create(w.db,other,"录制旁白")
        w.project_list(first)
        w.hide()
        with mock.patch.object(w.tray,"showMessage") as shown, mock.patch.object(brief_ui,"review",return_value=None) as review:
            w.call_human({"pid":first,"target":("decision",1),"title":"演练","count":1,"minutes":1,"why":"请确认"})
            finished = Future()
            w.track_planning(finished,briefs.load(w.db,bid))
            finished.set_result((True,"已完成，请核对"))
            w.check_planning()
            self.assertEqual(shown.call_args.args[0],"任务书规划完成")
            w.tray.messageClicked.emit()
            self.assertEqual(w.pid,other)
            review.assert_called_once_with(w,bid)
            w.hide()
            w.tray_ui.message("收到新的任务书","请看任务板")
            w.tabs.setCurrentIndex(1)
            w.tray.messageClicked.emit()
            self.assertEqual(w.tabs.currentIndex(),0)
            review.assert_called_once()

    def test_login_launch_resumes_once_without_enabling_current_paused_group(self):
        from game_loop_studio import projects,store,ui
        from game_loop_studio.daemon import exclusive,put
        from PySide6.QtWidgets import QCheckBox
        w = self.make()
        current = w.pid
        other = projects.create_project(w.db,w.home,"配音")
        store.set_paused(w.db,other,False)
        w.project_list(current)
        put(w.db,"onboarded","1")
        w.hide()
        with mock.patch.object(ui,"Window",return_value=w), mock.patch.object(ui,"QApplication"), mock.patch.object(
            tray,"Instance"), mock.patch.object(ui,"windowless_errors"), mock.patch.object(ui,"QProcess") as launcher:
            process = launcher.return_value
            process.startDetached.return_value = (True,42)
            resume = next(box for box in w.findChildren(QCheckBox) if box.text()=="登录启动时恢复已开启任务组的派单")
            resume.setChecked(False)
            ui.launch(w.home,hidden=True)
            process.startDetached.assert_not_called()
            resume.setChecked(True)
            ui.launch(w.home,hidden=True)
            self.assertFalse(w.isVisible())
            w.resume_enabled_groups()
            process.startDetached.assert_called_once()
            put(w.db,"daemon_seen",time.time())
            w.instance = None
            w.tick()
            self.assertFalse(w.starting)
            w.resume_enabled_groups()
            process.startDetached.assert_called_once()
            self.assertEqual(dict(w.db.execute("SELECT id,paused FROM projects")),{current:1,other:0})
            put(w.db,"daemon_seen","0")
            with exclusive(w.home/"daemon.lock") as held:
                self.assertTrue(held)
                w.resume_enabled_groups()
                self.assertTrue(w.starting)
                process.startDetached.assert_called_once()
                put(w.db,"daemon_seen",time.time())
                w.tick()
            put(w.db,"daemon_seen","0")
            store.set_paused(w.db,other,True)
            w.resume_enabled_groups()
            process.startDetached.assert_called_once()
        w.quit_on_close = False

    def test_login_failure_shows_reason_and_retry_only_resumes_enabled_groups(self):
        from game_loop_studio import store,ui
        w = self.make()
        store.set_paused(w.db,w.pid,False)
        w.hide()
        with mock.patch.object(ui,"QProcess") as launcher, mock.patch.object(w.tray,"showMessage") as shown:
            launcher.return_value.startDetached.side_effect = [(False,0),(True,43)]
            launcher.return_value.errorString.return_value = "无法打开程序"
            w.resume_enabled_groups()
            self.assertIn("无法打开程序",shown.call_args.args[1])
            self.assertIn("重试",shown.call_args.args[1])
            self.assertTrue(w.tray_ui.retry_action.isVisible())
            w.tray_ui.retry_action.trigger()
            self.assertEqual(launcher.return_value.startDetached.call_count,2)
            self.assertFalse(w.tray_ui.retry_action.isVisible())
            w.starting -= 13
            w.tick()
            self.assertIn("心跳",shown.call_args.args[1])
            self.assertTrue(w.tray_ui.retry_action.isVisible())

    def test_unexpected_dispatcher_exit_recovers_twice_and_respects_stop(self):
        from game_loop_studio import store,ui
        from game_loop_studio.daemon import put
        w = self.make()
        store.set_paused(w.db,w.pid,False)
        with mock.patch.object(ui,"QProcess") as launcher:
            launch = launcher.return_value.startDetached
            launch.return_value = (True,42)
            for stops,expected in [(1,0),(0,1),(0,2),(0,2)]:
                put(w.db,"daemon_stop",stops)
                put(w.db,"daemon_seen",0)
                w.was_alive,w.launched_daemon,w.starting = True,True,0
                w.tick()
                self.assertEqual(launch.call_count,expected)
            self.assertIn("两次",w.resume_error)

    def test_close_to_tray_keeps_running(self):
        w = self.make()
        w.set_close_mode("tray")
        with mock.patch.object(w.tray,"showMessage") as shown:
            w.close()
            self.assertFalse(w.isVisible())
            self.assertTrue(w.timer.isActive())          # still dispatching in the background
            shown.assert_called_once()                   # first time: explain where the window went
            w.restore_window()
            w.close()
            shown.assert_called_once()                   # only once
        self.assertEqual(w.db.execute("SELECT value FROM settings WHERE key='tray_hint_shown'").fetchone()[0],"1")
        with mock.patch.object(w.tray,"showMessage") as shown:
            self.assertTrue(w.tray_ui.message("标题","内容"))   # hidden: system notification
            shown.assert_called_once()
        w.restore_window()
        self.app.processEvents()
        self.assertTrue(w.isVisible())
        self.assertFalse(w.tray_ui.message("标题","内容"))      # visible: the in-window toast is enough

    def test_first_close_asks_and_remembers(self):
        w = self.make()
        self.assertEqual(w.close_mode.currentData(),"ask")
        with mock.patch.object(tray,"ask_close",return_value=None) as asked:
            w.close()
        asked.assert_called_once()
        self.assertTrue(w.isVisible())                    # cancelled: nothing happens
        def choose(window):
            window.set_close_mode("tray")
            return "tray"
        with mock.patch.object(tray,"ask_close",side_effect=choose):
            w.close()
        self.assertFalse(w.isVisible())
        self.assertEqual(w.close_mode.currentData(),"tray")
        self.assertEqual(w.db.execute("SELECT value FROM settings WHERE key='close_mode'").fetchone()[0],"tray")

    def test_close_mode_saves_when_picked(self):
        w = self.make()
        w.close_mode.setCurrentIndex(w.close_mode.findData("stop"))
        self.assertEqual(w.db.execute("SELECT value FROM settings WHERE key='close_mode'").fetchone()[0],"stop")
        w.tray_ui.keep_action.setChecked(True)
        w.tray_ui.toggle_keep()
        self.assertEqual(w.close_mode.currentData(),"tray")

    def test_no_tray_closes_normally(self):
        w = self.make(available=False)
        self.assertFalse(w.tray_ui.available)
        self.assertFalse(w.tray_ui.message("标题","内容"))
        w.tray_ui.update(title="a",label="b",button="c",running=0,candidates=0,attention=0)   # harmless

    def test_window_place_and_tab_are_remembered(self):
        w = self.make(available=False)
        w.resize(1000,700)
        w.tabs.setCurrentIndex(2)
        w.save_window_state()
        w.resize(1300,900)
        w.tabs.setCurrentIndex(0)
        w.restore_window_state()
        self.assertEqual(w.tabs.currentIndex(),2)
        self.assertNotEqual(w.width(),1300)      # offscreen screens are small, so Qt fits the saved size to them

    def test_title_names_the_task_group(self):
        w = self.make(available=False)
        self.assertIn(w.project_title(),w.windowTitle())


if __name__ == "__main__":
    unittest.main()

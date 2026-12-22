"""Why a started task group sat still: a quota-exhausted worker came back every 20 minutes and a capable worker
was silently left out. Also: the decision note dialog must fit the screen however long the question is."""
import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM","offscreen")

from game_loop_studio import assignments,flows,item_import,packs,projects,scheduler,schema,store

ROOT = Path(__file__).resolve().parents[1]
AGY = ('AGY_ERROR: {"short_error":"RESOURCE_EXHAUSTED (code 429): Individual quota reached. Please upgrade your '
       'subscription to increase your limits. Resets in 121h14m48s.","status":"RESOURCE_EXHAUSTED"}')


class ResetTimeTest(unittest.TestCase):
    def test_provider_reset_hints(self):
        self.assertEqual(assignments.reset_delay(AGY),121*3600+14*60+48)
        self.assertEqual(assignments.reset_delay("Rate limit reached. Please try again in 5m30s."),330)
        self.assertEqual(assignments.reset_delay("HTTP 429, Retry-After: 3600"),3600)
        self.assertEqual(assignments.reset_delay("额度已用完，请 2 小时后重试"),7200)
        self.assertEqual(assignments.reset_delay("usage limit resets in 3 days"),3*86400)
        self.assertIsNone(assignments.reset_delay("429 Too Many Requests"))

    def test_cooldown_follows_the_reset_time(self):
        now = 1_000_000.0
        self.assertEqual(assignments.cooldown_until(AGY,now),now+121*3600+14*60+48)
        self.assertEqual(assignments.cooldown_until("429 Too Many Requests",now),now+assignments.RETRY_FLOOR)
        self.assertEqual(assignments.cooldown_until("try again in 10s",now),now+assignments.RETRY_FLOOR)
        self.assertEqual(assignments.cooldown_until("resets in 900h",now),now+assignments.RETRY_CEILING)

    def test_long_cooldown_shows_the_date(self):
        now = time.time()
        worker = {"role":"PRIMARY","auth_error":0,"cooldown":now+3*86400,"daily_cap":0,"used":0,"usage_day":"","busy":0,"capacity":1}
        text = assignments.availability(worker,now)
        self.assertIn("暂缓派单",text)
        self.assertIn("冷却至",text)
        self.assertRegex(text,r"\d\d-\d\d \d\d:\d\d")
        for prefix in ("启动失败","工具权限受限"):
            self.assertTrue(assignments.availability({**worker,"error":prefix+"：本机环境"},now).startswith(prefix))


class RoutedOnlyTest(unittest.TestCase):
    def setUp(self):
        (ROOT/".test-runs").mkdir(exist_ok=True)
        tmp = tempfile.TemporaryDirectory(dir=ROOT/".test-runs")
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)/"studio"
        self.db = schema.init(self.home)
        self.addCleanup(self.db.close)
        packs.demo(self.db,self.home)
        self.pid,_ = projects.create_group(self.db,self.home,"纸上花园","音频制作",("template","audio_production"))
        item_import.import_items(self.db,self.pid,[{"id":"TASK3-02","title":"制作私船帆风循环","acceptance":["按工单交付"]}])
        with store.transaction(self.db):
            self.db.execute("UPDATE workers SET role='PRIMARY' WHERE backend IN ('agy','kimi')")
            self.db.execute("UPDATE workers SET cooldown=?,error=? WHERE backend='agy'",(time.time()+86400,AGY))

    def reason(self):
        flow = flows.project_flow(self.db,self.pid)
        items = self.db.execute("SELECT * FROM work_items WHERE project=?",(self.pid,)).fetchall()
        return scheduler.project_queue(self.db,self.pid,flow,items)[items[0]["id"]]

    def test_kimi_left_out_is_named(self):
        position,stage,worker,reason = self.reason()
        self.assertIsNone(worker)
        self.assertIn("Antigravity 额度用完",reason)
        self.assertIn("Kimi Code 只接阶段分工里指定给它的阶段",reason)

    def test_turning_it_off_lets_kimi_take_the_work(self):
        with store.transaction(self.db):
            self.db.execute("UPDATE workers SET routed_only=0 WHERE backend='kimi'")
        position,stage,worker,reason = self.reason()
        self.assertEqual(worker,"Kimi Code")

    def test_launch_failure_survives_cooldown_in_auto_routing_until_a_successful_delivery(self):
        self.db.execute("""UPDATE workers SET role='PRIMARY',priority=1,tags='["produce"]' WHERE backend='codex'""")
        self.db.execute("UPDATE workers SET cooldown=0 WHERE backend='agy'")
        item = self.db.execute("SELECT id FROM work_items WHERE project=?",(self.pid,)).fetchone()[0]
        start = time.time()
        job = scheduler.claim(self.db,item_id=item,now=start)
        self.assertEqual(job["worker"]["backend"],"codex")
        scheduler.finish(self.db,job,"LAUNCH_ERROR",{"summary":"命令进程未启动"},"",now=start+1)
        later = start+scheduler.LAUNCH_REST+2
        def predicted():
            flow = flows.project_flow(self.db,self.pid)
            items = self.db.execute("SELECT * FROM work_items WHERE project=?",(self.pid,)).fetchall()
            return scheduler.project_queue(self.db,self.pid,flow,items,now=later)[item][2]
        self.assertEqual(predicted(),"Antigravity")
        alternative = scheduler.claim(self.db,item_id=item,now=later)
        self.assertEqual(alternative["worker"]["backend"],"agy")
        scheduler.finish(self.db,alternative,"TIMEOUT",{"summary":"超时"},"",now=later)
        self.assertIsNone(scheduler.failover_worker(self.db,job["item"],job["stage"],"auto_switch",
                                                    skip_workers=(alternative["worker"]["id"],)))
        self.db.execute("UPDATE workers SET role='DISABLED' WHERE backend='agy'")
        self.assertEqual(predicted(),"Codex")
        recovered = scheduler.claim(self.db,item_id=item,now=later)
        scheduler.finish(self.db,recovered,"COMPLETED",{"verdict":"PASS","summary":"已交付"},"",now=later)
        self.assertFalse(scheduler.recent_launch_failures(self.db,self.pid,later))

    def test_single_executor_profile_denial_leaves_desktop_worker_available(self):
        self.db.execute("""UPDATE workers SET role='PRIMARY',tags='["produce"]' WHERE backend='codex'""")
        item = self.db.execute("SELECT id FROM work_items WHERE project=?",(self.pid,)).fetchone()[0]
        now = time.time()
        result = {"summary":assignments.CODEX_LOCAL_START_ERROR+"拒绝访问 (os error 5)"}
        single = scheduler.claim(self.db,item_id=item,worker_backend="codex",now=now)
        scheduler.finish(self.db,single,"LAUNCH_ERROR",result,"",now=now)
        self.assertEqual(self.reason()[2],"Codex")
        self.assertFalse(scheduler.recent_launch_failures(self.db,self.pid,now))
        store.set_paused(self.db,self.pid,False)
        normal = scheduler.claim(self.db,worker_backend="codex",now=now)
        self.assertEqual(normal["item"]["id"],item)
        scheduler.finish(self.db,normal,"LAUNCH_ERROR",result,"",now=now)
        self.assertIsNone(self.reason()[2])
        self.assertTrue(scheduler.recent_launch_failures(self.db,self.pid,now))

    def test_busy_worker_identifies_other_group_and_releases_after_finish(self):
        from game_loop_studio.diagnosis import needs_action,worker_alerts
        from game_loop_studio.probe import probe_worker
        self.db.execute("UPDATE workers SET cooldown=0,capacity=1 WHERE backend='agy'")
        other,_ = projects.create_group(self.db,self.home,"纸上花园","环境音",("template","audio_production"))
        item_import.import_items(self.db,other,[{"id":"SFX-07","title":"风声","acceptance":["按工单交付"]}])
        owner = self.db.execute("SELECT id FROM work_items WHERE project=? AND external_id='SFX-07'",(other,)).fetchone()[0]
        job = scheduler.claim(self.db,item_id=owner,worker_backend="agy")
        worker = job["worker"]["id"]
        now = time.time()
        self.db.execute("""INSERT INTO executions(run,worker,backend,model,started,updated,activity,source_dir)
                        VALUES(?,?,'agy','',?,?,'已接单','run')""",(job["run"],worker,now,now))
        self.assertEqual(self.db.execute("SELECT count(*) FROM work_items WHERE project=? AND status='RUNNING'",(self.pid,)).fetchone()[0],0)
        reason = self.reason()[3]
        for part in ("全工作台 1/1",f"任务组 #{other}","环境音","SFX-07",f"运行 #{job['run']}"):
            self.assertIn(part,reason)
        self.assertFalse(needs_action(reason))
        self.assertFalse(any("Antigravity" in alert for alert in worker_alerts(self.db)))
        with self.assertRaisesRegex(ValueError,"SFX-07"):
            probe_worker(self.home,worker,force=True)
        waiting = self.db.execute("SELECT id FROM work_items WHERE project=?",(self.pid,)).fetchone()[0]
        store.set_paused(self.db,other,True)
        self.assertIsNone(scheduler.claim(self.db,item_id=waiting,worker_backend="agy"))
        scheduler.finish(self.db,job,"COMPLETED",{"verdict":"PASS","summary":"已交付"},"log")
        self.assertEqual(scheduler.worker_roster(self.db,"agy")[0]["busy_sources"],"")
        self.assertEqual(scheduler.claim(self.db,item_id=waiting,worker_backend="agy")["worker"]["id"],worker)

    def test_crashed_probe_releases_slot_while_a_live_probe_keeps_it(self):
        from game_loop_studio.daemon import exclusive
        worker = scheduler.worker_roster(self.db,"agy")[0]["id"]
        folder = self.home/"probes"/"connection-check"
        folder.mkdir(parents=True)
        now=time.time()
        with exclusive(folder/"owner.lock") as held:
            self.assertTrue(held)
            self.db.execute("""INSERT INTO executions(worker,backend,model,started,updated,activity,source_dir)
                VALUES(?,'agy','',?,?,'连接测试',?)""",(worker,now,now,str(folder)))
            schema.recover_background_calls(self.db,self.home)
            self.assertEqual(scheduler.worker_roster(self.db,"agy")[0]["busy"],1)
        schema.recover_background_calls(self.db,self.home)
        self.assertEqual(scheduler.worker_roster(self.db,"agy")[0]["busy"],0)
        self.assertEqual(self.db.execute("SELECT state FROM executions").fetchone()[0],"CANCELLED")

    def test_missing_program_waits_for_file_without_spending_another_run(self):
        from game_loop_studio.runner import execute
        program=self.home/"temporary-worker.exe"
        self.db.execute("UPDATE workers SET cooldown=0,executable=? WHERE backend='agy'",(str(program),))
        item = self.db.execute("SELECT id FROM work_items WHERE project=?",(self.pid,)).fetchone()[0]
        first = scheduler.claim(self.db,item_id=item,worker_backend="agy")
        state,result,log = execute(self.home,first)
        self.assertEqual(state,"LAUNCH_ERROR",result)
        scheduler.finish(self.db,first,state,result,log)
        self.assertIsNone(scheduler.claim(self.db,item_id=item,worker_backend="agy",now=time.time()+7200))
        self.assertIn("安装或修正路径后自动恢复",self.reason()[3])
        program.write_bytes(b"fixture")
        self.assertIsNotNone(scheduler.claim(self.db,item_id=item,worker_backend="agy"))

    def test_only_one_job_retries_a_broken_worker_after_cooldown(self):
        self.db.execute("UPDATE workers SET cooldown=0,capacity=4 WHERE backend='agy'")
        item_import.import_items(self.db,self.pid,[{"id":"A2","title":"风声","acceptance":["交付"]}])
        first,second=[r[0] for r in self.db.execute("SELECT id FROM work_items WHERE project=? ORDER BY id",(self.pid,))]
        start=time.time()
        failed=scheduler.claim(self.db,item_id=first,worker_backend="agy",now=start)
        scheduler.finish(self.db,failed,"LAUNCH_ERROR",{"summary":"启动失败"},"",now=start+1)
        now=start+700
        trial=scheduler.claim(self.db,item_id=first,worker_backend="agy",now=now)
        self.assertIsNotNone(trial)
        self.assertIsNone(scheduler.claim(self.db,item_id=second,worker_backend="agy",now=now))
        scheduler.finish(self.db,trial,"COMPLETED",{"summary":"恢复并完成","verdict":"PASS"},"",now=now+1)
        self.assertIsNotNone(scheduler.claim(self.db,item_id=second,worker_backend="agy",now=now+2))

    def test_default_follows_the_tool(self):
        kimi = self.db.execute("SELECT * FROM workers WHERE backend='kimi'").fetchone()
        codex = self.db.execute("SELECT * FROM workers WHERE backend='codex'").fetchone()
        self.assertIsNone(kimi["routed_only"])
        self.assertTrue(assignments.routed_only(kimi))
        self.assertFalse(assignments.routed_only(codex))
        self.assertFalse(assignments.routed_only({**dict(kimi),"routed_only":0}))


class NoteDialogTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from PySide6.QtWidgets import QApplication
        cls.app = QApplication.instance() or QApplication([])

    def test_long_question_stays_inside_the_screen(self):
        from PySide6.QtGui import QGuiApplication
        from PySide6.QtWidgets import QDialog,QPlainTextEdit
        from game_loop_studio.widgets import note_dialog
        question = "\n\n".join("回件 `front.png` 保留上收叉尖、细柱和分瓣礁座，"*30 for _ in range(6))
        seen = {}
        def run(dlg):
            dlg.show()
            self.app.processEvents()
            seen["width"] = dlg.width()
            seen["min"] = dlg.minimumSizeHint().width()
            dlg.findChild(QPlainTextEdit).setPlainText("比例符合原稿，放行")
            dlg.accept()
            return 1
        with mock.patch.object(QDialog,"exec",run):
            text,ok = note_dialog(None,"按人工判断通过","你的判断与依据（必填）",question,required=True)
        room = QGuiApplication.primaryScreen().availableGeometry().width()
        self.assertLessEqual(seen["width"],room)
        self.assertLess(seen["min"],room)
        self.assertEqual((text,ok),("比例符合原稿，放行",True))

    def test_required_note_cannot_be_empty(self):
        from PySide6.QtWidgets import QDialog,QDialogButtonBox,QLabel
        from game_loop_studio.widgets import note_dialog
        seen = {}
        def run(dlg):
            dlg.show()
            dlg.findChild(QDialogButtonBox).button(QDialogButtonBox.StandardButton.Ok).click()
            seen["open"] = dlg.isVisible()
            seen["error"] = any(l.objectName()=="error" and l.isVisible() for l in dlg.findChildren(QLabel))
            dlg.reject()
            return 0
        with mock.patch.object(QDialog,"exec",run):
            text,ok = note_dialog(None,"给工人的答复","答复（必填）","问题",required=True)
        self.assertTrue(seen["open"])
        self.assertTrue(seen["error"])
        self.assertFalse(ok)


if __name__ == "__main__":
    unittest.main()

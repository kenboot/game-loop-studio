from routing_fixture import routing_group
import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM","offscreen")

from game_loop_studio import briefs,flows,item_control,item_import,packs,reporting,schema,store
from game_loop_studio.diagnosis import human_call
from game_loop_studio.runner import handoff_brief
from game_loop_studio.scheduler import claim,finish,project_queue
from game_loop_studio.workflow import encode

ROOT = Path(__file__).resolve().parents[1]


class Base(unittest.TestCase):
    def setUp(self):
        (ROOT/".test-runs").mkdir(exist_ok=True)
        self.tmp = tempfile.TemporaryDirectory(dir=ROOT/".test-runs")
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name)/"studio"
        self.db = schema.init(self.home)
        self.addCleanup(self.db.close)

    def open_decisions(self, item):
        return [tuple(r) for r in self.db.execute("SELECT reason FROM decisions WHERE item=? AND resolved IS NULL",(item,))]


class SelfResolveTest(Base):
    def review_task(self,order):
        self.pid,_ = routing_group(self.db)
        self.db.execute("UPDATE workers SET role='PRIMARY' WHERE backend IN ('codex','agy')")
        self.stage = "draft_review"
        item_import.import_items(self.db,self.pid,[{"id":"R1","title":"验收","acceptance":["按工单交付"],"stage":self.stage}])
        self.set_order(order)
        store.set_paused(self.db,self.pid,False)

    def set_order(self,order):
        self.db.execute("INSERT OR REPLACE INTO review_assignments VALUES(?,?,?)",(self.pid,self.stage,encode(order)))

    def fail_twice(self):
        for _ in range(2):
            job = claim(self.db)
            self.assertEqual(job["worker"]["backend"],"codex")
            finish(self.db,job,"FAILED",{"summary":"执行失败"},"")

    def run_missing_reference(self, external=True):
        from game_loop_studio.runner import execute
        self.review_task(["codex"])
        job = claim(self.db)
        delivery = self.home/"assets"
        delivery.mkdir()
        reference = (self.home if external else delivery)/"signed.png"
        # Exercise the actual subprocess/receipt boundary with a disposable local validator.
        script = self.home/"review.py"
        script.write_text("import json,sys\nfrom pathlib import Path\n"
                          f"try: Path({str(reference)!r}).read_bytes()\n"
                          "except FileNotFoundError as exc:\n"
                          "    Path(sys.argv[-1]).write_text(json.dumps(dict(verdict='REWORK',"
                          "summary='Missing file',feedback=str(exc))), encoding='utf8')\n","utf8")
        job["item"]["path"] = str(self.home/"workflow.yaml")
        job["item"]["metadata"]["delivery"] = str(delivery)
        job["stage"].update(prepare_script=script.name,workdir=None)
        job["flow"]["context_files"] = []
        with patch("game_loop_studio.runner.agent_command") as model:
            status,result,log = execute(self.home,job)
            model.assert_not_called()
        return job,status,result,log,reference,script

    def check_waiting_review(self, change_script):
        job,status,result,log,reference,script = self.run_missing_reference()
        self.assertEqual(status,"WAITING_INPUT",result)
        finish(self.db,job,status,result,log)
        items = self.db.execute("SELECT * FROM work_items").fetchall()
        self.assertIn(str(reference),project_queue(self.db,self.pid,job["flow"],items)[1][3])
        for _ in range(50):
            self.assertIsNone(claim(self.db))
        self.assertEqual(self.db.execute("SELECT count(*) FROM stage_runs").fetchone()[0],1)
        self.assertFalse(self.open_decisions(1))
        if change_script:
            modified = script.stat().st_mtime_ns + 2_000_000_000
            os.utime(script,ns=(modified,modified))
        else:
            reference.write_bytes(b"available")
        self.assertEqual(claim(self.db)["stage"]["id"],self.stage)

    def test_missing_external_review_file_resumes_on_arrival(self):
        self.check_waiting_review(False)

    def test_missing_external_review_file_resumes_on_validator_update(self):
        self.check_waiting_review(True)

    def test_missing_file_inside_delivery_still_returns_to_production(self):
        job,status,result,log,_,_ = self.run_missing_reference(False)
        self.assertEqual((status,result.get("verdict")),("COMPLETED","REWORK"),result)
        finish(self.db,job,status,result,log)
        self.assertEqual(self.db.execute("SELECT stage FROM work_items WHERE id=1").fetchone()[0],"draft_make")

    def test_review_failover_after_cooldown_stays_inside_current_roster(self):
        self.review_task(["codex","agy"])
        now = time.time()
        first = claim(self.db,now=now)
        finish(self.db,first,"LAUNCH_ERROR",{"summary":"工作进程无法启动"},"",now=now+1)
        second = claim(self.db,now=now+700)
        self.assertEqual(second["worker"]["backend"],"agy")
        note = self.db.execute("SELECT assignment FROM stage_runs WHERE id=?",(second["run"],)).fetchone()[0]
        self.assertIn("执行环境故障",note)
        finish(self.db,second,"TOOL_DENIED",{"summary":"读取被拒","denied_actions":["read_file"]},"",now=now+701)
        self.set_order(["codex"])
        third = claim(self.db,now=now+1400)
        self.assertEqual(third["worker"]["backend"],"codex")
        finish(self.db,third,"LAUNCH_ERROR",{"summary":"工作进程无法启动"},"",now=now+1401)
        until = self.db.execute("SELECT cooldown FROM workers WHERE id=?",(third["worker"]["id"],)).fetchone()[0]
        self.assertEqual(until,now+1401+1200)
        self.assertFalse(self.open_decisions(1))

    def test_visual_rework_gets_one_evidence_guided_round_with_sole_maker(self):
        self.review_task(["codex"])
        self.db.execute("UPDATE workers SET tags='[\"review\"]' WHERE backend='codex'")
        self.db.execute("UPDATE work_items SET stage='draft_make' WHERE id=1")
        while not self.open_decisions(1):
            job = claim(self.db,item_id=1)
            self.assertIsNotNone(job)
            if job["stage"]["id"]==self.stage:
                proof=self.home/f"review-{job['run']}.png"
                proof.write_bytes(b"fixture")
                result={"verdict":"REWORK","summary":"亮部反复","feedback":"修改上方亮部",
                        "review_evidence":[str(proof)],"attachments":[str(proof)]}
            else:
                result={"verdict":"PASS","summary":"交付"}
                if job["item"]["rework_trail"]:
                    self.assertTrue(job["item"]["rework_trail"][-1]["attachments"])
            finish(self.db,job,"COMPLETED",result,"")
            self.assertLess(job["attempt"],10)
        self.assertEqual(self.db.execute("SELECT count(*) FROM decisions WHERE action='auto_revision'").fetchone()[0],1)
        self.assertEqual(self.open_decisions(1),[("REWORK_LIMIT",)])

    def test_recovery_obeys_disabled_backup_and_live_policy(self):
        self.review_task(["codex","agy"])
        job = claim(self.db)
        finish(self.db,job,"FAILED",{"summary":"失败"},"")
        job = claim(self.db)
        # The roster is editable while this attempt is running.
        self.set_order(["codex"])
        finish(self.db,job,"FAILED",{"summary":"失败"},"")
        self.assertEqual(self.open_decisions(1),[("EXEC_ERROR",)])
        self.assertIsNone(claim(self.db))
        # The human can still explicitly grant this single run to someone outside that roster.
        agy = self.db.execute("SELECT id FROM workers WHERE backend='agy'").fetchone()[0]
        item_control.control(self.db,1,"rerun",worker=agy)
        job = claim(self.db)
        self.assertEqual(job["worker"]["id"],agy)
        assignment = self.db.execute("SELECT assignment FROM stage_runs WHERE id=?",(job["run"],)).fetchone()[0]
        self.assertIn("人工 · 本次指定重跑",assignment)

    def test_pending_automatic_rerun_rechecks_individual_worker_ids_at_claim(self):
        self.review_task(["codex","agy"])
        extra = self.db.execute("""INSERT INTO workers(name,backend,role,priority,capacity,tags)
                VALUES('第二名验收工人','agy','PRIMARY',200,1,'["review"]')""").lastrowid
        self.fail_twice()
        self.assertEqual(self.db.execute("SELECT origin FROM rerun_requests").fetchone()[0],"auto_failover")
        self.set_order(["codex",extra])
        items = self.db.execute("SELECT * FROM work_items").fetchall()
        view = project_queue(self.db,self.pid,flows.project_flow(self.db,self.pid),items)
        self.assertEqual(view[1][2],"第二名验收工人")
        job = claim(self.db)
        self.assertEqual(job["worker"]["id"],extra)
        assignment = self.db.execute("SELECT assignment FROM stage_runs WHERE id=?",(job["run"],)).fetchone()[0]
        self.assertIn("自动换人",assignment)
        self.assertNotIn("指定重跑",assignment)
        self.db.execute("UPDATE stage_runs SET assignment='实际签收 第二名验收工人（本次指定重跑）' WHERE id=?",(job["run"],))
        self.db.execute("ALTER TABLE rerun_requests DROP COLUMN origin")
        schema.init(self.home).close()
        old = self.db.execute("SELECT assignment FROM stage_runs WHERE id=?",(job["run"],)).fetchone()[0]
        self.assertIn("自动换人",old)

    def test_old_pending_automatic_rerun_cannot_escape_changed_roster(self):
        self.review_task(["codex","agy"])
        self.fail_twice()
        self.db.execute("ALTER TABLE rerun_requests DROP COLUMN origin")
        schema.init(self.home).close()
        self.assertEqual(self.db.execute("SELECT origin FROM rerun_requests").fetchone()[0],"auto_failover")
        self.set_order(["codex"])
        self.assertIsNone(claim(self.db))
        self.assertEqual(self.open_decisions(1),[("EXEC_ERROR",)])

    def test_repeated_failure_switches_worker_before_asking(self):
        pid = packs.demo(self.db,self.home)
        store.set_paused(self.db,pid,False)
        self.db.execute("""INSERT INTO workers(name,backend,role,priority,capacity,tags,quota_group)
                           VALUES('备用脚本','script','BACKUP',100,1,'["verify"]','script2')""")
        backup = self.db.execute("SELECT id FROM workers WHERE name='备用脚本'").fetchone()[0]
        workers = []
        while not self.open_decisions(1):
            job = claim(self.db,item_id=1)
            workers.append(job["worker"]["id"])
            finish(self.db,job,"FAILED",{"summary":"脚本崩溃"},"log")
            self.assertLess(len(workers),8)
        self.assertEqual(workers[:3],[1,1,backup])
        self.assertEqual(self.db.execute("SELECT count(*) FROM decisions WHERE item=1 AND action='auto_failover'").fetchone()[0],1)
        question = self.db.execute("SELECT question FROM decisions WHERE item=1 AND resolved IS NULL").fetchone()[0]
        self.assertIn("都已尝试",question)
        self.assertIn("自动化自行处理 1 次",reporting.make_digest(self.db,self.home,pid).read_text("utf-8"))

    def test_rework_limit_switches_producer_once(self):
        pid,_ = routing_group(self.db)
        store.set_paused(self.db,pid,False)
        self.db.execute("UPDATE workers SET role='PRIMARY',capacity=2")
        item_import.import_items(self.db,pid,[{"id":"P1","title":"件","acceptance":["按工单交付"]}])
        # Pinned to one producer, so only that producer keeps failing review; the system tries another once.
        self.db.execute("UPDATE work_items SET pinned=(SELECT id FROM workers WHERE backend='agy') WHERE id=1")
        makers = []
        while not self.open_decisions(1):
            job = claim(self.db,item_id=1)
            if job["stage"]["id"]=="draft_make":
                makers.append(job["worker"]["backend"])
                finish(self.db,job,"COMPLETED",{"verdict":"PASS","summary":"交付"},"log")
            else:
                finish(self.db,job,"COMPLETED",{"verdict":"REWORK","summary":"面数超标","feedback":"减面"},"log")
            self.assertLess(len(makers),12)
        switch = self.db.execute("SELECT question FROM decisions WHERE item=1 AND action='auto_switch'").fetchone()
        self.assertIsNotNone(switch)
        self.assertEqual(set(makers[:-1]),{"agy"})
        self.assertEqual(makers[-1],"kimi")
        self.assertEqual(self.open_decisions(1),[("REWORK_LIMIT",)])
        self.assertIn("已换过制作工人",self.db.execute("SELECT question FROM decisions WHERE item=1 AND resolved IS NULL").fetchone()[0])


class PrestartAnswerTest(Base):
    def test_questions_answered_at_confirmation_never_interrupt(self):
        pid = packs.demo(self.db,self.home)
        doc = [{"id":"Q1","title":"有疑问的任务","acceptance":["按工单交付"],"question":"图标用哪个尺寸？"},
               {"id":"Q2","title":"另一个","acceptance":["按工单交付"],"question":"需要阴影吗？"}]
        bid = briefs.create(self.db,pid,json.dumps(doc,ensure_ascii=False))
        row = briefs.load(self.db,bid)
        self.assertEqual(briefs.prestart_questions(json.loads(row["plan"]),{}),{"Q1":"图标用哪个尺寸？","Q2":"需要阴影吗？"})
        message = briefs.confirm(self.db,bid,answers={"Q1":"128×128","Q2":"  "})
        self.assertIn("1 个开工前问题已答复",message)
        self.assertIn("1 个问题留到集中处理",message)
        q1 = self.db.execute("SELECT id,status,metadata FROM work_items WHERE external_id='Q1'").fetchone()
        self.assertEqual(q1["status"],"QUEUED")
        self.assertEqual(self.open_decisions(q1["id"]),[])
        meta = json.loads(q1["metadata"])
        self.assertIn("128×128",handoff_brief({"metadata":meta,"stage_name":"x"}))
        q2 = self.db.execute("SELECT id FROM work_items WHERE external_id='Q2'").fetchone()[0]
        self.assertEqual(self.open_decisions(q2),[("PRESTART_QUESTION",)])

    def test_one_answer_serves_every_task_asking_the_same(self):
        pid = packs.demo(self.db,self.home)
        ask = "授权主体全称、登记信息和联系邮箱是什么？"
        doc = [{"id":f"V{n}","title":f"特效 {n}","acceptance":["按工单交付"],"question":ask} for n in range(1,4)]
        bid = briefs.create(self.db,pid,json.dumps(doc,ensure_ascii=False))
        message = briefs.confirm(self.db,bid,answers={"V1":"示例工作室，登记号 123，art@example.com，签署日 2026-11-30"})
        self.assertIn("3 个开工前问题已答复",message)
        for n in range(1,4):
            item = self.db.execute("SELECT id,metadata FROM work_items WHERE external_id=?",(f"V{n}",)).fetchone()
            self.assertEqual(self.open_decisions(item["id"]),[])
            self.assertIn("示例工作室",json.loads(item["metadata"])["prestart_answers"][0]["answer"])
        rules = [r[0] for r in self.db.execute("SELECT text FROM group_rules WHERE project=? AND active=1",(pid,))]
        self.assertTrue(any("示例工作室" in r and "授权主体" in r for r in rules),rules)


class HumanCallTest(Base):
    def test_call_waits_for_batch_idle_or_age(self):
        pid = packs.demo(self.db,self.home)
        flow = flows.project_flow(self.db,pid)
        queue = lambda: project_queue(self.db,pid,flow,self.db.execute("SELECT * FROM work_items").fetchall())
        self.assertIsNone(human_call(self.db,pid,queue()))
        store.open_decision(self.db,3,"STAGE_NEED_HUMAN","请签收")
        self.assertIn("暂停",human_call(self.db,pid,queue())["why"])
        store.set_paused(self.db,pid,False)
        call = human_call(self.db,pid,queue())
        self.assertTrue(call["ready"])
        self.assertIn("后台调度已停止",call["why"])
        self.db.execute("INSERT OR REPLACE INTO settings VALUES('daemon_seen',?)",(str(time.time()),))
        call = human_call(self.db,pid,queue())
        self.assertFalse(call["ready"])
        self.assertIn("自动派单已开启",call["why"])
        self.db.execute("INSERT INTO settings VALUES('human_batch_size','1')")
        self.assertTrue(human_call(self.db,pid,queue())["ready"])
        self.db.execute("UPDATE settings SET value='9' WHERE key='human_batch_size'")
        self.assertTrue(human_call(self.db,pid,queue(),now=time.time()+300*60)["ready"])
        for item in (1,2):
            store.open_decision(self.db,item,"STAGE_NEED_HUMAN","请签收")
        call = human_call(self.db,pid,queue())
        self.assertTrue(call["ready"])
        self.assertIn("没有能自行推进",call["why"])
        self.assertEqual(call["minutes"],9)


class BatchUiTest(Base):
    @classmethod
    def setUpClass(cls):
        from PySide6.QtWidgets import QApplication
        cls.app = QApplication.instance() or QApplication([])

    def test_one_alert_per_batch_and_continuous_processing(self):
        from game_loop_studio.ui import Window
        w = Window(self.home)
        try:
            w.error = self.fail
            calls = []
            w.call_human = calls.append
            w.call_ready.clear()
            for item in (1,2):
                store.open_decision(w.db,item,"STAGE_NEED_HUMAN","请签收")
            w.refresh()
            w.refresh()
            store.open_decision(w.db,3,"STAGE_NEED_HUMAN","请签收")
            w.refresh()
            self.assertEqual(len(calls),1)
            self.assertIn("现在适合集中处理",w.action_count.text())
            self.assertFalse(w.batch_button.isHidden())
            w.batch_button.click()
            self.assertEqual(w.tabs.currentIndex(),1)
            self.assertFalse(w.batch_label.isHidden())
            for _ in range(3):
                w.last_decision_click = 0
                w.approve_button.click()
            self.assertIsNone(w.batch)
            self.assertEqual(w.queue.rowCount(),0)
            self.assertIn("本批已处理 3 项",w.statusBar().currentMessage())
            self.assertEqual(w.tabs.currentIndex(),0)
        finally:
            w.close()


class PrestartFormTest(Base):
    @classmethod
    def setUpClass(cls):
        from PySide6.QtWidgets import QApplication
        cls.app = QApplication.instance() or QApplication([])

    def test_dialog_collects_answers_and_keeps_them_when_put_aside(self):
        from game_loop_studio.brief_ui import BriefDialog
        from game_loop_studio.ui import Window
        w = Window(self.home)
        try:
            w.error = self.fail
            bid = briefs.create(w.db,w.pid,json.dumps([{"id":"F1","title":"需确认","acceptance":["按工单交付"],"question":"用哪种字体？"}],ensure_ascii=False))
            dialog = BriefDialog(w,bid)
            self.assertTrue(dialog.tabs.isTabVisible(dialog.qa_index))
            self.assertEqual(dialog.tabs.currentIndex(),dialog.qa_index)
            dialog.answer_edits["F1"].setPlainText("思源黑体")
            self.assertIn("1/1",dialog.tabs.tabText(dialog.qa_index))
            dialog.reject()
            row = briefs.load(w.db,bid)
            self.assertEqual(briefs.stored_answers(row),{"F1":"思源黑体"})
            self.assertEqual(json.loads(row["answers"])["F1"]["question"],"用哪种字体？")
            dialog = BriefDialog(w,bid)
            self.assertEqual(dialog.answer_edits["F1"].toPlainText(),"思源黑体")
            dialog.confirm_button.click()
            self.assertIn("1 个开工前问题已答复",dialog.result_message)
        finally:
            w.close()


if __name__ == "__main__":
    unittest.main()

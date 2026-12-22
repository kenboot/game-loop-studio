from routing_fixture import routing_group
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM","offscreen")

from game_loop_studio import briefs,flows,insights,item_control,item_import,packs,projects,schema,store
from game_loop_studio.diagnosis import human_call
from game_loop_studio.runner import handoff_brief
from game_loop_studio.scheduler import claim,finish,project_queue

ROOT = Path(__file__).resolve().parents[1]


class Base(unittest.TestCase):
    def setUp(self):
        (ROOT/".test-runs").mkdir(exist_ok=True)
        self.tmp = tempfile.TemporaryDirectory(dir=ROOT/".test-runs")
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name)/"studio"
        self.db = schema.init(self.home)
        self.addCleanup(self.db.close)
        insights._SCORES.clear()

    def tokens(self, job, total, cached=0):
        """What the runner would have recorded for a model call."""
        w = job["worker"]
        self.db.execute("""INSERT INTO executions(run,worker,backend,model,started,updated,finished,state,activity,called,
            prompt_bytes,response_bytes,input_tokens,output_tokens,cached_tokens,total_tokens,source_dir)
            VALUES(?,?,?,'',?,?,?,'COMPLETED','',1,1000,1000,?,?,?,?,'')""",
            (job["run"],w["id"],w["backend"],time.time(),time.time(),time.time(),total*3//4,total//4,cached,total))


class CostTest(unittest.TestCase):
    def test_usage_bills_cached_input_separately_and_estimates_unreported(self):
        row = {"backend":"codex","input_tokens":1_000_000,"cached_tokens":400_000,"output_tokens":100_000,
               "total_tokens":1_100_000,"price_in":10,"price_cached":1,"price_out":30}
        tokens,cost,estimated = insights.usage(row)
        self.assertEqual((tokens,estimated),(1_100_000,False))
        self.assertAlmostEqual(cost,6+0.4+3)
        tokens,cost,estimated = insights.usage({"backend":"agy","prompt_bytes":3000,"response_bytes":300,
                                                "price_in":0,"price_out":0})
        self.assertEqual((tokens,cost,estimated),(1100,0.0,True))
        self.assertEqual(insights.usage({"backend":"script"}),(0,0.0,False))


class HumanReviewMetricsTest(Base):
    def setUp(self):
        super().setUp()
        self.pid = projects.create_project(self.db,self.home,"人工签收")
        self.db.execute("UPDATE workers SET role='PRIMARY' WHERE backend='agy'")
        self.bid = briefs.create(self.db,self.pid,'[{"id":"P","title":"制作图标","acceptance":["按工单交付"]}]')
        briefs.confirm(self.db,self.bid)
        self.iid, = insights.brief_items(self.db,self.bid)

    def produce(self,summary):
        job = claim(self.db,item_id=self.iid)
        self.tokens(job,1000)
        finish(self.db,job,"COMPLETED",{"verdict":"PASS","summary":summary},"")
        self.assertIsNone(claim(self.db,item_id=self.iid))
        return job

    def return_and_sign_off(self):
        self.produce("第一版")
        item_control.control(self.db,self.iid,"return","produce","颜色不符合验收标准")
        job = self.produce("第二版")
        item_control.control(self.db,self.iid,"approve")
        return job

    def test_return_identifies_the_delivered_revision_in_every_report(self):
        job = self.return_and_sign_off()
        item_import.import_items(self.db,self.pid,[{"id":"OTHER","title":"同组另一本任务书","acceptance":["按工单交付"],"question":"选哪个文件？"}])
        d = insights.summarize(self.db,self.pid,[self.iid])
        self.assertEqual([r["outcome"] for r in d["rows"]],["rejected","accepted"])
        self.assertEqual(d["rows"][0]["rejected_for"],"颜色不符合验收标准")
        self.assertEqual(d["rework"],(1000,0.5))
        sheet = insights.performance(self.db,self.pid,[self.iid])
        self.assertEqual((sheet["first_pass"],sheet["interventions"]),(0,2))
        self.assertEqual(sheet["workers"][str(job["worker"]["id"])]["acceptance"],0.5)
        profile = insights.profiles(self.db,self.pid)[job["worker"]["id"]]
        self.assertTrue(any("颜色不符合验收标准" in s for s in profile["limits"]))

    def test_legacy_return_rebuilds_pending_survey_from_actual_rerun(self):
        self.return_and_sign_off()
        survey, = insights.create_due(self.db)
        self.db.execute("UPDATE surveys SET snapshot='{}' WHERE id=?",(survey,))
        self.db.execute("DROP INDEX decision_receipts")
        self.db.execute("ALTER TABLE decisions DROP COLUMN reviewed_run")
        schema.init(self.home).close()
        runs = insights.summarize(self.db,self.pid)["rows"]
        self.assertEqual([r["outcome"] for r in runs],["rejected","accepted"])
        sheet = json.loads(self.db.execute("SELECT snapshot FROM surveys WHERE id=?",(survey,)).fetchone()[0])
        self.assertEqual(sheet["first_pass"],0)
        self.assertEqual(next(iter(sheet["workers"].values()))["acceptance"],0.5)

    def test_legacy_return_waiting_for_a_worker_keeps_its_rejected_receipt(self):
        first = self.produce("等待修订的第一版")
        item_control.control(self.db,self.iid,"return","produce","请重新导出")
        self.db.execute("DROP INDEX decision_receipts")
        self.db.execute("ALTER TABLE decisions DROP COLUMN reviewed_run")
        schema.init(self.home).close()
        receipt = self.db.execute("SELECT reviewed_run FROM decisions WHERE action='return'").fetchone()[0]
        self.assertEqual(receipt,first["run"])


class ProfileTest(Base):
    def setUp(self):
        super().setUp()
        self.pid,_ = routing_group(self.db)
        store.set_paused(self.db,self.pid,False)
        self.db.execute("UPDATE workers SET role='PRIMARY',capacity=4")
        self.agy = self.db.execute("SELECT id FROM workers WHERE backend='agy'").fetchone()[0]
        self.kimi = self.db.execute("SELECT id FROM workers WHERE backend='kimi'").fetchone()[0]
        item_import.import_items(self.db,self.pid,[{"id":f"M{n}","title":f"件{n}","acceptance":["按工单交付"]} for n in range(1,5)])
        for item,worker in ((1,self.agy),(2,self.agy),(3,self.kimi),(4,self.kimi)):
            self.db.execute("UPDATE work_items SET pinned=? WHERE id=?",(worker,item))
        # Antigravity's first delivery always misses the separate views; Kimi passes first time but costs less.
        for item in (1,2,3,4):
            first = True
            while True:
                job = claim(self.db,item_id=item)
                if job["stage"]["id"]=="draft_make":
                    self.tokens(job,10_000 if job["worker"]["backend"]=="agy" else 4_000)
                    finish(self.db,job,"COMPLETED",{"verdict":"PASS","summary":"交付"},"log")
                    continue
                miss = job["item"]["pinned"]==self.agy and first
                first = False
                finish(self.db,job,"COMPLETED",{"verdict":"REWORK" if miss else "PASS","summary":"检查",
                       "feedback":"缺少独立四视图，请补 front/back/left/right" if miss else ""},"log")
                if not miss:
                    break

    def test_profiles_find_strengths_boundaries_and_recommendation(self):
        prof = insights.profiles(self.db,self.pid)
        kimi,agy = prof[self.kimi],prof[self.agy]
        self.assertTrue(any("草图制作" in s and "100%" in s for s in kimi["strengths"]),kimi)
        self.assertTrue(any("草图制作" in s for s in kimi["recommended"]),kimi)
        self.assertTrue(any("50%" in s and "四视图" in s for s in agy["limits"]),agy)
        self.assertEqual(agy["tokens"],40_000)

    def test_suggestions_cut_rework_and_prefer_cheaper_equal_quality(self):
        tips,lessons = insights.suggestions(self.db,self.pid)
        text = "\n".join(tips)
        self.assertIn("返修消耗",text)
        self.assertIn("四视图",text)
        self.assertIn("可优先派给 Kimi Code",text)
        self.assertTrue(any(s=="draft_make" and "四视图" in t for s,_,t in lessons))
        report = insights.report_markdown(self.db,self.pid)
        for section in ("## 成本","## 耗时","## 工人画像","## 改进建议","## 追踪调查"):
            self.assertIn(section,report)

    def test_learned_routing_is_opt_in_and_prefers_track_record(self):
        item_import.import_items(self.db,self.pid,[{"id":"N1","title":"新件","acceptance":["按工单交付"]}])
        item = self.db.execute("SELECT id FROM work_items WHERE external_id='N1'").fetchone()[0]
        # Both are PRIMARY with equal priority; opting in breaks the tie by track record instead of rotation.
        self.db.execute("INSERT OR REPLACE INTO settings VALUES('learned_routing','1')")
        insights._SCORES.clear()
        job = claim(self.db,item_id=item)
        self.assertEqual(job["worker"]["id"],self.kimi)

    def test_lessons_reach_the_prompt_of_that_stage(self):
        self.db.execute("""INSERT INTO lessons(project,stage,text,source,created)
                           VALUES(?,'draft_make','交付前确认四张独立视图都在','survey:1',?)""",(self.pid,time.time()))
        item_import.import_items(self.db,self.pid,[{"id":"L1","title":"新件","acceptance":["按工单交付"]}])
        item = self.db.execute("SELECT id FROM work_items WHERE external_id='L1'").fetchone()[0]
        job = claim(self.db,item_id=item)
        self.assertEqual(job["item"]["lessons"],["交付前确认四张独立视图都在"])
        self.assertIn("本阶段历史经验",handoff_brief({**job["item"],"stage_name":"草图制作"}))


class SurveyTest(Base):
    def setUp(self):
        super().setUp()
        self.pid = packs.demo(self.db,self.home)
        store.set_paused(self.db,self.pid,False)
        bid = briefs.create(self.db,self.pid,json.dumps({"defaults":{"metadata":{"needs_signoff":"no"}},"tasks":[{"id":"S1","title":"签","acceptance":["按工单交付"]},{"id":"S2","title":"牌","acceptance":["按工单交付"]}]},ensure_ascii=False))
        briefs.confirm(self.db,bid)
        self.bid = bid
        self.items = insights.brief_items(self.db,bid)

    def run_all(self):
        for iid in self.items:
            while True:
                job = claim(self.db,item_id=iid)
                if not job:
                    break
                finish(self.db,job,"COMPLETED",{"verdict":"PASS","summary":"好"},"log")

    def test_survey_opens_when_whole_brief_is_done_and_closes_the_loop(self):
        self.assertEqual(len(self.items),2)
        self.assertEqual(insights.create_due(self.db),[])
        self.run_all()
        self.assertEqual(self.db.execute("SELECT count(*) FROM work_items WHERE id IN (?,?) AND status='DONE'",self.items).fetchone()[0],2)
        created = insights.create_due(self.db)
        self.assertEqual(len(created),1)
        self.assertEqual(insights.create_due(self.db),[])
        sheet = json.loads(self.db.execute("SELECT snapshot FROM surveys").fetchone()[0])
        self.assertEqual((sheet["items"],sheet["first_pass"]),(2,2))
        self.assertIn(sheet["auto_grade"],"ABCD")
        # A survey alone never interrupts; it rides along with the next batch.
        flow = flows.project_flow(self.db,self.pid)
        queue = project_queue(self.db,self.pid,flow,self.db.execute("SELECT * FROM work_items").fetchall())
        call = human_call(self.db,self.pid,queue)
        self.assertFalse(call["ready"])
        self.assertIn("随下一批",call["why"])
        with self.assertRaisesRegex(ValueError,"1 到 5"):
            insights.submit_survey(self.db,created[0],overall=9,quality=4,met="yes",timeliness=4)
        script = self.db.execute("SELECT id FROM workers WHERE backend='script'").fetchone()[0]
        message = insights.submit_survey(self.db,created[0],overall=5,quality=4,met="yes",timeliness=4,
            comment="准时",workers={script:5},adopt=[{"stage":"prepare","text":"清单要写尺寸"}])
        self.assertIn("绩效",message)
        self.assertIn("1 条经验",message)
        row = self.db.execute("SELECT status,grade,score FROM surveys").fetchone()
        self.assertEqual(row["status"],"DONE")
        self.assertIn(row["grade"],"AB")
        self.assertEqual(insights.profiles(self.db,self.pid)[script]["rating"],5)
        self.assertEqual(insights.stage_lessons(self.db,self.pid,"prepare"),["清单要写尺寸"])
        self.assertIn("追踪调查完成",self.db.execute("SELECT message FROM events WHERE kind='SURVEY' ORDER BY id DESC").fetchone()[0])

    def test_time_split_counts_human_waiting(self):
        job = claim(self.db,item_id=self.items[0])
        finish(self.db,job,"COMPLETED",{"verdict":"PASS","summary":"好"},"log")
        store.open_decision(self.db,self.items[0],"STAGE_NEED_HUMAN","请签收")
        self.db.execute("UPDATE stage_runs SET started=started-900,finished=finished-890 WHERE item=?",(self.items[0],))
        self.db.execute("UPDATE decisions SET created=created-600 WHERE item=?",(self.items[0],))
        split = insights.item_times(self.db,[self.items[0]])[self.items[0]]
        self.assertGreaterEqual(split["human"],9)

    def test_cli_insights_json_and_survey_answer(self):
        self.run_all()
        run = lambda *a: subprocess.run([sys.executable,"-m","game_loop_studio","--data-dir",str(self.home),*a],
                                        capture_output=True,text=True,encoding="utf-8",timeout=60)
        out = run("insights",str(self.pid),"--json")
        self.assertEqual(out.returncode,0,out.stderr)
        data = json.loads(out.stdout)
        self.assertIn("workers",data)
        self.assertIn("suggestions",data)
        listing = run("surveys",str(self.pid)).stdout
        sid = listing.split("]")[0].strip("[")
        out = run("answer-survey",sid,"--overall","4","--quality","4","--timeliness","5","--met","partly")
        self.assertEqual(out.returncode,0,out.stderr)
        self.assertIn("绩效",out.stdout)


class SurveyUiTest(Base):
    @classmethod
    def setUpClass(cls):
        from PySide6.QtWidgets import QApplication
        cls.app = QApplication.instance() or QApplication([])

    def test_survey_dialog_and_insights_page(self):
        from game_loop_studio.survey_ui import SurveyDialog
        from game_loop_studio.ui import Window
        w = Window(self.home)
        try:
            w.error = self.fail
            store.set_paused(w.db,w.pid,False)
            bid = briefs.create(w.db,w.pid,json.dumps([{"id":"U1","title":"界面","acceptance":["按工单交付"],"metadata":{"needs_signoff":"no"}}],ensure_ascii=False))
            briefs.confirm(w.db,bid)
            iid = insights.brief_items(w.db,bid)[0]
            while (job:=claim(w.db,item_id=iid)):
                finish(w.db,job,"COMPLETED",{"verdict":"PASS","summary":"好"},"log")
            sid = insights.create_due(w.db)[0]
            w.refresh()
            self.assertTrue(any(a.kind=="survey" for a in w.actions))
            dialog = SurveyDialog(w,sid)
            dialog.scores["overall"].setCurrentIndex(0)
            dialog.own_text.setText("签收前对照清单")
            dialog.submit_button.click()
            self.assertIn("绩效",dialog.result_message)
            self.assertEqual(len(insights.stage_lessons(w.db,w.pid,dialog.own_stage.currentData())),1)
            index = next(i for i in range(w.tabs.count()) if w.tabs.tabText(i)=="复盘与绩效")
            w.tabs.setCurrentIndex(index)
            text = w.insights_view.toPlainText()
            self.assertIn("工人画像",text)
            self.assertIn("已采纳的经验",text)
            w.learned.setChecked(True)
            self.assertEqual(w.db.execute("SELECT value FROM settings WHERE key='learned_routing'").fetchone()[0],"1")
        finally:
            w.close()


if __name__ == "__main__":
    unittest.main()

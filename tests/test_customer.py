"""The customer edition: a studio hands in a requirement and its originals, answers what is unclear once, gets the
finished batch, and can send back one item with a sentence that later batches also follow."""
import json
import os
import tempfile
import unittest
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM","offscreen")

from game_loop_studio import briefs,customer,schema,studio
from game_loop_studio.flows import project_flow

ROOT = Path(__file__).resolve().parents[1]
from tests.test_work_order import wav


def task(key, title, question=None, channels=1):
    row = {"id":key,"title":title,"acceptance":["清晰"],"metadata":{"audio":{"channels":channels,"min_sec":0.1,"max_sec":2}}}
    if question:
        row["question"] = question
    return row


class CustomerCase(unittest.TestCase):
    def setUp(self):
        (ROOT/".test-runs").mkdir(exist_ok=True)
        tmp = tempfile.TemporaryDirectory(dir=ROOT/".test-runs")
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)/"studio"
        self.outside = Path(tmp.name)/"customer"
        self.db = schema.init(self.home)
        self.addCleanup(self.db.close)

    def planned(self, *tasks):
        """Stand in for the AI breakdown: the planner's result lands in the draft as a revision."""
        pid,bid = customer.start(self.db,self.home,"audio_production","港口音效","港口场景需要铃声和绳索声",
                                 {"reference":[wav(self.outside/"refs"/"bell.wav")]})
        briefs.revise(self.db,bid,json.dumps({"title":"港口音效","tasks":list(tasks)},ensure_ascii=False))
        return pid,bid


class CustomerFlowTest(CustomerCase):
    def test_feedback_on_an_archived_batch_starts_its_rework(self):
        from game_loop_studio import projects
        pid,bid = self.planned(task("BELL","铃"))
        customer.launch(self.db,bid)
        iid = self.db.execute("SELECT id FROM work_items WHERE project=?",(pid,)).fetchone()[0]
        self.db.execute("UPDATE work_items SET status='DONE',stage='done' WHERE id=?",(iid,))
        projects.archive_group(self.db,pid)
        customer.feedback(self.db,iid,"尾音再短一点")
        self.assertEqual(tuple(self.db.execute("SELECT archived,paused FROM projects WHERE id=?",(pid,)).fetchone()),(None,0))
        self.assertEqual(customer.batch_state(self.db,pid)["state"],"running")

    def test_failed_second_attachment_leaves_no_half_created_batch(self):
        original = wav(self.outside/"bell.wav")
        def snapshot():
            return ({p for base in ("packs","library") for p in (self.home/base).glob("*")},
                    [self.db.execute("SELECT count(*) FROM "+t).fetchone()[0]
                     for t in ("projects","briefs","library_inputs")])
        before = snapshot()
        with self.assertRaisesRegex(ValueError,"找不到文件"):
            customer.start(self.db,self.home,"audio_production","港口音效","铃声",
                           {"reference":[original],"docs":[self.outside/"gone.md"]})
        self.assertEqual(snapshot(),before)
        self.assertTrue(original.is_file())
        pid,bid = customer.start(self.db,self.home,"audio_production","港口音效","铃声",{"reference":[original]})
        self.assertEqual([b["id"] for b in briefs.pending(self.db,pid)],[bid])

    def test_direct_customer_start_cannot_create_an_expert_batch(self):
        before = self.db.execute("SELECT count(*) FROM projects").fetchone()[0]
        with self.assertRaisesRegex(ValueError,"模板"):
            customer.start(self.db,self.home,"novel_writing","小说","写一章")
        self.assertEqual(self.db.execute("SELECT count(*) FROM projects").fetchone()[0],before)

    def test_only_certified_templates_are_offered(self):
        from game_loop_studio import certify
        found = customer.templates()
        self.assertTrue(all(t["typed"] for t in found))
        self.assertEqual(sorted(t["key"] for t in found),sorted(certify.certifiable()))
        self.assertNotIn("novel_writing",[t["key"] for t in found])

    def test_a_batch_never_stops_for_a_person_midway(self):
        from game_loop_studio import boundary
        pid,_ = self.planned(task("BELL","铃"))
        flow = project_flow(self.db,pid)
        kinds = [s["kind"] for s in flow["stages"]]
        self.assertNotIn("human_gate",kinds)
        self.assertNotIn("integrate",[s["id"] for s in flow["stages"]])
        self.assertEqual(boundary.mode(self.db,pid),"files")
        review = next(s for s in flow["stages"] if s["id"]=="mix_review")
        self.assertEqual(review["transitions"]["PASS"],"done")

    def test_an_update_brief_keeps_the_answers_given_before_the_start(self):
        pid,bid = self.planned(task("BELL","铃","铃声要几下？"),task("ROPE","绳"))
        customer.launch(self.db,bid,{"BELL":"两下"})
        rows = json.loads(briefs.load(self.db,bid)["plan"])
        for row in rows:
            row.pop("question",None)
            row["metadata"]["instruction"] = "做"+row["title"]
        fix = briefs.create(self.db,pid,json.dumps(rows,ensure_ascii=False))
        briefs.confirm(self.db,fix)
        data = {e:json.loads(m) for e,m in self.db.execute("SELECT external_id,metadata FROM work_items WHERE project=?",(pid,))}
        self.assertEqual(data["BELL"]["prestart_answers"][0]["answer"],"两下")
        self.assertEqual(data["ROPE"]["batch_answers"][0]["answer"],"两下")
        self.assertEqual(data["ROPE"]["instruction"],"做绳")
        self.assertNotIn("prestart_answers",json.loads(briefs.load(self.db,fix)["plan"])[0]["metadata"])

    def test_one_round_of_questions_then_the_batch_starts(self):
        pid,bid = self.planned(task("BELL","铃","铃声要几下？"),task("ROPE","绳"))
        self.assertEqual([r["status"] for r in briefs.pending(self.db,pid)],["DRAFT"])   # the template example is gone
        pending = customer.questions(self.db,bid)
        self.assertEqual(pending["items"],2)
        self.assertEqual(list(pending["questions"]),["BELL"])
        self.assertEqual(pending["missing"],[])
        self.assertEqual(customer.batches(self.db)[0]["text"],"等待开始")
        customer.launch(self.db,bid,{"BELL":"两下"})
        paused = self.db.execute("SELECT paused FROM projects WHERE id=?",(pid,)).fetchone()[0]
        self.assertEqual(paused,0)
        bell = self.db.execute("SELECT metadata FROM work_items WHERE external_id='BELL'").fetchone()[0]
        self.assertEqual(json.loads(bell)["prestart_answers"][0]["answer"],"两下")
        # Asked once for the batch, so the other task gets the answer too (Example: three tasks stopped for a
        # scope confirmation only the first one could see).
        rope = json.loads(self.db.execute("SELECT metadata FROM work_items WHERE external_id='ROPE'").fetchone()[0])
        self.assertEqual(rope["batch_answers"],[{"task":"BELL","question":"铃声要几下？","answer":"两下"}])
        self.assertNotIn("batch_answers",json.loads(bell))
        from game_loop_studio.runner import handoff_brief
        self.assertIn("答：两下",handoff_brief({"stage":"make","metadata":rope}))
        batch = customer.batches(self.db)[0]
        self.assertEqual((batch["pid"],batch["total"],batch["text"]),(pid,2,"制作中"))

    def test_missing_required_input_is_named_before_starting(self):
        pid,bid = self.planned(task("BELL","铃"))
        flow = project_flow(self.db,pid)
        flow["inputs"] = [*flow.get("inputs",[]),{"id":"spec","label":"规格表","kinds":[".md"],"required":True}]
        from unittest import mock
        with mock.patch.object(customer,"project_flow",return_value=flow), \
             self.assertRaisesRegex(ValueError,"规格表"):
            customer.launch(self.db,bid)

    def test_feedback_reworks_the_item_and_every_later_batch_follows_it(self):
        pid,bid = self.planned(task("BELL","铃"))
        customer.launch(self.db,bid)
        item = self.db.execute("SELECT * FROM work_items WHERE external_id='BELL'").fetchone()
        self.db.execute("UPDATE work_items SET stage='done',status='DONE' WHERE id=?",(item["id"],))
        self.assertEqual(customer.batches(self.db)[0]["text"],"已完成")
        customer.feedback(self.db,item["id"],"  尾音太长  ")
        again = self.db.execute("SELECT * FROM work_items WHERE id=?",(item["id"],)).fetchone()
        self.assertEqual(again["stage"],customer.maker_stage(project_flow(self.db,pid)))
        self.assertIn(again["status"],("QUEUED","WAITING_DEPS"))
        self.assertIn("尾音太长",again["feedback"])
        reason = self.db.execute("SELECT reason,action FROM decisions WHERE item=? ORDER BY id DESC",(item["id"],)).fetchone()
        self.assertEqual(tuple(reason),(customer.FEEDBACK_REASON,"return"))
        block = studio.prompt_block(studio.load(self.db))
        self.assertIn("尾音太长",block)
        self.assertIn("这一批也照做",block)
        self.db.execute("UPDATE work_items SET stage='done',status='DONE' WHERE id=?",(item["id"],))
        customer.feedback(self.db,item["id"],"尾音太长")             # the same comment is remembered once
        self.assertEqual(len(studio.load(self.db)[customer.FEEDBACK_KEY]),1)
        from game_loop_studio import metrics
        self.assertEqual(metrics.quality(self.db,pid)["items"],0)      # back in production, not counted as finished
        self.db.execute("UPDATE work_items SET stage='done',status='DONE' WHERE id=?",(item["id"],))
        with self.assertRaisesRegex(ValueError,"意见"):
            customer.feedback(self.db,item["id"],"  ")

    def test_results_show_files_and_export(self):
        pid,bid = self.planned(task("BELL","铃"))
        customer.launch(self.db,bid)
        item = self.db.execute("SELECT * FROM work_items WHERE external_id='BELL'").fetchone()
        delivery = Path(json.loads(item["metadata"])["delivery"])
        wav(delivery/"sfx_bell.wav")
        self.db.execute("UPDATE work_items SET stage='done',status='DONE',summary='完成' WHERE id=?",(item["id"],))
        shown = customer.results(self.db,self.home,pid)
        self.assertEqual(shown["items"][0]["status"],"已完成")
        self.assertTrue(shown["items"][0]["files"][0].endswith("sfx_bell.wav"))
        exported = customer.export(self.db,pid,self.outside/"export")
        self.assertTrue(any((self.outside/"export").rglob("sfx_bell.wav")),exported)


class PartialDeliveryTest(CustomerCase):
    def test_recovery_uses_the_same_scope_as_results_and_handoff(self):
        from game_loop_studio import handoff,item_control,projects,store
        pid,bid = self.planned(task("BELL","铃"),task("ROPE","绳"))
        customer.launch(self.db,bid)
        bell,rope = [r[0] for r in self.db.execute("SELECT id FROM work_items WHERE project=? ORDER BY id",(pid,))]
        item_control.control(self.db,rope,"remove",notes="重复")
        store.open_decision(self.db,bell,"STAGE_BLOCKED","缺原稿","BLOCKED")
        handoff.publish_pending(self.db,self.home)
        shown = customer.results(self.db,self.home,pid)
        self.assertEqual((shown["text"],shown["total"],shown["held"]),("没能完成",1,1))
        self.assertEqual([i["id"] for i in shown["items"]],[bell])
        self.assertEqual(projects.group_state(self.db,pid)["items"],1)
        self.assertIn("缺原稿",Path(shown["report"]).read_text("utf-8"))
        self.assertIsNone(handoff.on_progress(self.db,self.home,pid))
        self.db.execute("UPDATE work_items SET status='DONE',updated=updated+1 WHERE id=?",(bell,))
        handoff.publish_pending(self.db,self.home)
        self.assertIn("全部完成",Path(shown["report"]).read_text("utf-8"))
        self.assertIsNone(handoff.on_progress(self.db,self.home,pid))

    def test_one_stuck_item_does_not_hold_back_the_batch(self):
        from game_loop_studio import handoff
        from game_loop_studio.store import open_decision
        pid,bid = self.planned(task("BELL","铃"),task("ROPE","绳"))
        customer.launch(self.db,bid)
        bell,rope = [r[0] for r in self.db.execute("SELECT id FROM work_items WHERE project=? ORDER BY id",(pid,))]
        self.db.execute("UPDATE work_items SET stage='done',status='DONE' WHERE id=?",(bell,))
        self.assertIsNone(handoff.on_progress(self.db,self.home,pid))       # the rope is still moving
        open_decision(self.db,rope,"STAGE_BLOCKED","参考音频损坏，无法判断绳索材质","BLOCKED")
        target = handoff.on_progress(self.db,self.home,pid)
        self.assertIsNotNone(target)
        text = (target/"handoff.md").read_text("utf-8")
        self.assertIn("这一件没有完成，原因：参考音频损坏",text)
        self.assertIsNone(handoff.on_progress(self.db,self.home,pid))       # once per state
        shown = customer.results(self.db,self.home,pid)
        self.assertEqual((shown["text"],shown["held"]),("部分完成",1))
        self.assertTrue(shown["report"])


class RerouteTest(CustomerCase):
    def test_a_check_program_that_keeps_breaking_hands_over_to_the_review(self):
        from game_loop_studio import handoff,scheduler
        pid,bid = self.planned(task("BELL","铃"))
        customer.launch(self.db,bid)
        iid = self.db.execute("SELECT id FROM work_items WHERE project=?",(pid,)).fetchone()[0]
        self.db.execute("UPDATE work_items SET stage='audio_check',status='QUEUED' WHERE id=?",(iid,))
        self.db.execute("UPDATE workers SET role='PRIMARY' WHERE backend='script'")
        for _ in range(2):
            job = scheduler.claim(self.db,item_id=iid)
            self.assertIsNotNone(job)
            self.assertEqual(job["stage"]["id"],"audio_check")
            scheduler.finish(self.db,job,"FAILED",{"summary":"audio_check.py 崩溃：ZeroDivisionError"},"log")
        item = self.db.execute("SELECT * FROM work_items WHERE id=?",(iid,)).fetchone()
        self.assertEqual((item["stage"],item["status"]),("mix_review","QUEUED"))
        self.assertIn("按验收标准逐条复核",item["feedback"])
        meta = json.loads(item["metadata"])
        self.assertEqual(meta["bypassed_checks"][0]["stage"],"audio_check")
        self.assertIsNone(self.db.execute("SELECT 1 FROM decisions WHERE item=? AND resolved IS NULL",(iid,)).fetchone())
        self.db.execute("UPDATE work_items SET stage='done',status='DONE' WHERE id=?",(iid,))
        text = (handoff.write(self.db,self.home,pid)/"handoff.md").read_text("utf-8")
        self.assertIn("本机校验程序出错没有运行",text)


class ConsistencyTest(CustomerCase):
    def measure(self, pid, values):
        version = self.db.execute("SELECT max(id) FROM workflow_versions WHERE project=?",(pid,)).fetchone()[0]
        items = self.db.execute("SELECT id FROM work_items WHERE project=? ORDER BY id",(pid,)).fetchall()
        for (iid,),rms in zip(items,values):
            self.db.execute("""INSERT INTO stage_runs(item,version,stage,attempt,status,verdict,result,started,finished)
                VALUES(?,?,'audio_check',1,'COMPLETED','PASS',?,0,0)""",
                (iid,version,json.dumps({"metrics":{"files":1,"rms_db":rms,"peak_db":-3.0}})))
            self.db.execute("UPDATE work_items SET stage='mix_review',status='QUEUED' WHERE id=?",(iid,))
        return [i[0] for i in items]

    def test_the_outlier_of_a_batch_goes_back_once_with_its_numbers(self):
        from game_loop_studio import consistency
        pid,bid = self.planned(*(task(f"S{n}",f"声音{n}") for n in range(5)))
        customer.launch(self.db,bid)
        self.assertEqual(consistency.check(self.db,pid),[])              # nobody measured yet: nothing to compare
        ids = self.measure(pid,[-18.0,-18.5,-17.6,-18.2,-7.0])
        self.assertEqual(consistency.check(self.db,pid),["S4"])
        loud = self.db.execute("SELECT stage,feedback FROM work_items WHERE id=?",(ids[4],)).fetchone()
        self.assertEqual(loud["stage"],"asset_produce")
        self.assertIn("平均响度",loud["feedback"])
        self.assertIn("偏高",loud["feedback"])
        quiet = self.db.execute("SELECT stage FROM work_items WHERE id=?",(ids[0],)).fetchone()
        self.assertEqual(quiet["stage"],"mix_review")
        self.measure(pid,[-18.0,-18.5,-17.6,-18.2,-6.0])                 # still loud after its one rework
        self.assertEqual(consistency.check(self.db,pid),[])

    def test_a_tidy_batch_is_left_alone(self):
        from game_loop_studio import consistency
        pid,bid = self.planned(*(task(f"S{n}",f"声音{n}") for n in range(5)))
        customer.launch(self.db,bid)
        self.measure(pid,[-18.0,-18.01,-18.02,-18.0,-19.5])               # 1.5 dB off a very tight batch: under the gap
        self.assertEqual(consistency.check(self.db,pid),[])

    def test_declaration_is_checked(self):
        from game_loop_studio import consistency
        stages = [{"id":"audio_check"}]
        with self.assertRaisesRegex(ValueError,"不存在的阶段"):
            consistency.validate({"stages":stages,"consistency":{"after":"x","metrics":{"a":{}}}})
        with self.assertRaisesRegex(ValueError,"metrics"):
            consistency.validate({"stages":stages,"consistency":{"after":"audio_check"}})
        consistency.validate({"stages":stages,"consistency":{"after":"audio_check","metrics":{"a":{"gap":1}}}})


class CustomerPagesTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from PySide6.QtWidgets import QApplication
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        (ROOT/".test-runs").mkdir(exist_ok=True)
        tmp = tempfile.TemporaryDirectory(dir=ROOT/".test-runs")
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)/"studio"
        schema.init(self.home).close()

    def test_customer_opens_on_the_request_page_and_sees_batches(self):
        from game_loop_studio.daemon import put
        from game_loop_studio.ui import Window
        w = Window(self.home)
        self.addCleanup(w.close)
        names = [w.tabs.tabText(i) for i in range(w.tabs.count())]
        self.assertEqual(names[:2],["任务板","需你决定"])                 # earlier pages keep their index
        self.assertIn("输入需求",names)
        self.assertIn("结果与意见",names)
        put(w.db,"expert_mode",0)
        w.nav.show_expert(False)
        self.assertEqual(w.tabs.tabText(w.tabs.currentIndex()),"输入需求")
        self.assertTrue(w.request_panel.template.count()>0)
        self.assertTrue(w.request_panel.slots)                             # the audio template asks for references
        pid,bid = customer.start(w.db,self.home,"audio_production","港口音效","港口场景需要铃声")
        w.open_results()
        w.results_panel.refresh()
        self.assertEqual(w.results_panel.batches.count(),1)
        self.assertIn("还没开始",w.results_panel.batches.item(0).text())


if __name__ == "__main__":
    unittest.main()

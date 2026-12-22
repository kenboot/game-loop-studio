"""Problems a sample order left open: a note for later stages, stopping a run, reviews that write, real recordings."""
import json
import sys
import tempfile
import time
import unittest
from pathlib import Path

from game_loop_studio import item_control,item_import,packs,projects,provenance,runner,scheduler,schema,store

ROOT = Path(__file__).resolve().parents[1]


class Case(unittest.TestCase):
    def setUp(self):
        (ROOT/".test-runs").mkdir(exist_ok=True)
        tmp = tempfile.TemporaryDirectory(dir=ROOT/".test-runs")
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.home = self.tmp/"studio"
        self.db = schema.init(self.home)
        self.addCleanup(self.db.close)
        packs.demo(self.db,self.home)
        self.pid,_ = projects.create_group(self.db,self.home,"纸上花园","音频制作",("template","audio_production"))
        item_import.import_items(self.db,self.pid,[{"id":"BR-2","title":"其余各组","acceptance":["按工单交付"]}])
        with store.transaction(self.db):
            self.db.execute("UPDATE workers SET role='PRIMARY',cooldown=0 WHERE backend IN ('agy','codex')")
            self.db.execute("""UPDATE workers SET tags='["produce","review"]' WHERE backend IN ('agy','codex')""")
        self.item = self.db.execute("SELECT id FROM work_items WHERE project=?",(self.pid,)).fetchone()[0]

    def claim(self, backend="agy"):
        return scheduler.claim(self.db,item_id=self.item,worker_backend=backend)

    def open_decisions(self):
        return self.db.execute("SELECT reason FROM decisions WHERE item=? AND resolved IS NULL",(self.item,)).fetchall()


class NoteTest(Case):
    def test_a_note_reaches_every_later_run_and_asks_nothing(self):
        item_control.control(self.db,self.item,"note",target="麻雀 02、03 带不带叫声？",notes="02、03 两个变体都保持纯扑翅。")
        self.assertEqual(self.open_decisions(),[])
        job = self.claim()
        self.assertIn("02、03 两个变体都保持纯扑翅。",runner.handoff_brief({**job["item"],"stage":"produce"}))
        from game_loop_studio import metrics
        counts = metrics.interventions(self.db,self.pid)
        self.assertEqual((counts["business"],counts["needless"]),(0,0))     # not "the workbench asked you"
        with self.assertRaises(ValueError):
            item_control.control(self.db,self.item,"note",notes="  ")


class CancelTest(Case):
    def test_a_person_can_stop_a_run_and_the_item_goes_back_to_the_queue(self):
        job = self.claim()
        message = item_control.control(self.db,self.item,"cancel",notes="先按补充说明改")
        self.assertIn("中止",message)
        flag = self.home/"runs"/str(job["run"])/runner.CANCEL_FILE
        self.assertEqual(json.loads(flag.read_text("utf-8"))["notes"],"先按补充说明改")
        scheduler.finish(self.db,job,"CANCELLED",{"summary":"已按人工要求中止本轮：先按补充说明改"},"")
        self.assertEqual(self.db.execute("SELECT status FROM work_items WHERE id=?",(self.item,)).fetchone()[0],"QUEUED")
        self.assertEqual(self.open_decisions(),[])
        self.assertFalse(self.db.execute("SELECT 1 FROM rerun_requests WHERE item=?",(self.item,)).fetchone())  # no failover
        again = self.claim()
        self.assertIn("先按补充说明改",runner.handoff_brief({**again["item"],"stage":"produce"}))

    def test_only_a_running_item_can_be_stopped(self):
        with self.assertRaises(ValueError):
            item_control.control(self.db,self.item,"cancel")

    def test_the_runner_stops_the_process_within_seconds(self):
        folder = self.tmp/"run"
        folder.mkdir()
        (folder/runner.CANCEL_FILE).write_text(json.dumps({"notes":"停"}),"utf-8")
        script = self.tmp/"slow.py"
        script.write_text("import time\ntime.sleep(60)\n","utf-8")
        track = type("Track",(),{"update":lambda self,*a,**k:None})()
        started = time.monotonic()
        with self.assertRaises(runner.Cancelled) as caught:
            runner.run_process([sys.executable,str(script)],None,folder,self.tmp,None,{"backend":"script","name":"脚本"},
                               track,time.monotonic()+120,120)
        self.assertEqual(str(caught.exception),"停")
        self.assertLess(time.monotonic()-started,20)

    def test_a_cancelled_run_is_not_an_interruption(self):
        job = self.claim()
        scheduler.finish(self.db,job,"CANCELLED",{"summary":"已按人工要求中止本轮"},"")
        for _ in range(2):
            self.claim()
            scheduler.recover(self.db)             # two real interruptions after a person's stop: still no decision
        self.assertEqual(self.open_decisions(),[])


class ReviewWriteTest(unittest.TestCase):
    def test_changes_to_the_delivery_are_listed(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root/"a.wav").write_bytes(b"1")
            (root/"b.md").write_text("x","utf-8")
            before = runner.folder_state(root)
            self.assertEqual(runner.folder_changes(root,before),[])
            (root/"clip.wav").write_bytes(b"2")
            (root/"b.md").write_text("changed","utf-8")
            (root/"a.wav").unlink()
            self.assertEqual(runner.folder_changes(root,before),["新增 clip.wav","改动 b.md","删除 a.wav"])

    def test_every_reviewer_is_told(self):
        self.assertIn(runner.REVIEW_WRITE_RULE,runner.review_contract({"stage_name":"复核"}))


class ProvenanceTest(unittest.TestCase):
    def order(self, root, text="必须用真实录音素材，不接受程序合成。"):
        return {"delivery":str(root),"instruction":text}

    def test_recordings_and_their_rights_must_be_in_the_delivery(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root/"oneshots").mkdir()
            (root/"oneshots/sfx_gull_takeoff_01.wav").write_bytes(b"x")
            self.assertIn("没有原始录音",provenance.problems(self.order(root))[0])
            (root/"sources").mkdir()
            (root/"sources/freesound_689998_kinoton_wings.mp3").write_bytes(b"x")
            (root/"sources/aporee_53515_insects.wav").write_bytes(b"x")
            self.assertIn("没有授权说明",provenance.problems(self.order(root))[0])
            (root/"rights.md").write_text("Kinoton #689998 CC0 1.0","utf-8")
            [problem] = provenance.problems(self.order(root))
            self.assertIn("sources/aporee_53515_insects.wav",problem)
            self.assertNotIn("689998",problem)        # a catalogue number is enough to name a recording
            (root/"rights.md").write_text("Kinoton #689998 CC0 1.0\nRadio Aporee #53515 Public Domain","utf-8")
            self.assertEqual(provenance.problems(self.order(root)),[])
            self.assertEqual(provenance.problems(self.order(root,"贴图 512×384")),[])   # not asked: nothing checked

    def test_the_rule_is_in_the_handoff_only_when_asked(self):
        self.assertIn(provenance.RULE,runner.handoff_brief({"stage":"produce","metadata":{"instruction":"必须用真实录音"}}))
        self.assertNotIn(provenance.RULE,runner.handoff_brief({"stage":"produce","metadata":{"instruction":"手绘贴图"}}))


if __name__=="__main__":
    unittest.main()


class StageTimeoutTest(unittest.TestCase):
    """Example: a whole batch of 21 sounds timed out three times at 1800 s; each round had made progress."""

    def test_producing_stages_get_an_hour(self):
        from game_loop_studio.assignments import stage_timeout
        flow = {"defaults":{"timeout_sec":1800}}
        build = {"id":"build","kind":"agent","required_capabilities":["produce"]}
        review = {"id":"build_review","kind":"agent","required_capabilities":["review"]}
        check = {"id":"build_check","kind":"script"}
        self.assertEqual(stage_timeout(build,flow),3600)
        self.assertEqual(stage_timeout(review,flow),1800)
        self.assertEqual(stage_timeout(check,flow),1800)
        self.assertEqual(stage_timeout({**build,"timeout_sec":900},flow),900)        # the stage's own value wins
        self.assertEqual(stage_timeout(build,{"defaults":{"timeout_sec":7200}}),7200)  # never shorter than the default
        self.assertEqual(stage_timeout(build,{"defaults":{"produce_timeout_sec":5400}}),5400)

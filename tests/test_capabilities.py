"""A worker that cannot do what a stage needs (listen to audio, view images) is not a broken environment."""
import json
import tempfile
import time
import unittest
from pathlib import Path

from game_loop_studio import capabilities,item_control,item_import,packs,projects,scheduler,schema,store
from game_loop_studio.flows import project_flow
from game_loop_studio.workflow import stages

ROOT = Path(__file__).resolve().parents[1]
CODEX_AUDIO = ("环境故障：两条 WAV 的试听片段已生成，试听工具返回 “audio content omitted because you do not support "
               "audio input”，当前会话无法完成听感复核。")


class DetectTest(unittest.TestCase):
    def test_names_the_missing_ability(self):
        self.assertEqual(capabilities.detect(CODEX_AUDIO),"listen_audio")
        self.assertEqual(capabilities.detect("能力不足：无法查看图像，看不到贴图"),"view_image")
        self.assertEqual(capabilities.detect("能力不足：不能运行 Unreal 编辑器。"),"other:不能运行 Unreal 编辑器")
        # a sample order returned a capability warning
        self.assertEqual(capabilities.detect("能力不足：当前会话无法直接试听音频，无法完成原始录音选段、成品听感确认。"),
                         "listen_audio")
        for summary in ("环境故障：PowerShell 被执行策略拦截","工单缺少授权主体信息"):
            self.assertEqual(capabilities.detect(summary),"",summary)

    def test_a_stage_needs_it_only_for_that_kind_of_work(self):
        review = {"kind":"agent","name":"复核素材本体"}
        audio = {"id":1,"project":1,"title":"音效","metadata":{"outputs":["oneshots/sfx_gull_takeoff_01.wav"],
                 "instruction":"逐条试听并核对"}}
        texture = {"id":2,"project":1,"title":"贴图","metadata":{"outputs":["fx_sheet.png"]}}
        self.assertEqual(capabilities.needs({**review,"name":"试听复核"},audio),{"listen_audio"})
        self.assertEqual(capabilities.needs(review,audio),{"listen_audio"})   # the order itself asks to listen
        quiet = {**audio,"metadata":{"outputs":["oneshots/sfx_gull_takeoff_01.wav"]}}
        self.assertEqual(capabilities.needs(review,quiet),set())          # neither the stage nor the order asks
        self.assertEqual(capabilities.needs({**review,"name":"试听复核"},quiet),{"listen_audio"})
        self.assertEqual(capabilities.needs({**review,"name":"试听复核"},texture),set())
        self.assertEqual(capabilities.needs({"kind":"script","name":"试听复核"},audio),set())


class GapCase(unittest.TestCase):
    def setUp(self):
        (ROOT/".test-runs").mkdir(exist_ok=True)
        tmp = tempfile.TemporaryDirectory(dir=ROOT/".test-runs")
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)/"studio"
        self.db = schema.init(self.home)
        self.addCleanup(self.db.close)
        packs.demo(self.db,self.home)
        self.pid,_ = projects.create_group(self.db,self.home,"纸上花园","音频制作",("template","audio_production"))
        item_import.import_items(self.db,self.pid,[{"id":"BR-1","title":"麻雀起飞","acceptance":["按工单交付"],
                                                   "outputs":["oneshots/sfx_gull_takeoff_01.wav"]}])
        with store.transaction(self.db):
            self.db.execute("UPDATE workers SET role='PRIMARY',cooldown=0 WHERE backend IN ('agy','codex')")
            self.db.execute("""UPDATE workers SET tags='["produce","review"]' WHERE backend IN ('agy','codex')""")
        self.item = self.db.execute("SELECT id FROM work_items WHERE project=?",(self.pid,)).fetchone()[0]
        self.codex = self.db.execute("SELECT * FROM workers WHERE backend='codex'").fetchone()
        self.agy = self.db.execute("SELECT * FROM workers WHERE backend='agy'").fetchone()

    def answer_gap(self):
        job = scheduler.claim(self.db,item_id=self.item,worker_backend="codex")
        self.assertIsNotNone(job)
        scheduler.finish(self.db,job,"COMPLETED",{"verdict":"BLOCKED","summary":CODEX_AUDIO,"feedback":""},"")
        return job

    def open_decisions(self):
        return self.db.execute("SELECT reason,question FROM decisions WHERE item=? AND resolved IS NULL",(self.item,)).fetchall()


class GapAnswerTest(GapCase):
    def test_the_item_moves_on_and_the_worker_is_not_rested(self):
        job = self.answer_gap()
        worker = self.db.execute("SELECT cooldown,error FROM workers WHERE id=?",(self.codex["id"],)).fetchone()
        self.assertEqual((worker["cooldown"],worker["error"]),(0,""))      # a sample order cooled Codex 10 minutes for everyone
        self.assertEqual(self.open_decisions(),[])
        rerun = self.db.execute("SELECT worker,origin FROM rerun_requests WHERE item=?",(self.item,)).fetchone()
        self.assertEqual((rerun["worker"],rerun["origin"]),(self.agy["id"],"auto_capability"))
        gap = self.db.execute("SELECT capability,stage_name,project FROM worker_limits WHERE worker=?",(self.codex["id"],)).fetchone()
        self.assertEqual((gap["capability"],gap["stage_name"],gap["project"]),("listen_audio",job["stage"]["name"],self.pid))
        self.assertIn("不能收听音频",capabilities.describe(self.db,self.codex["id"])[0])

    def test_with_nobody_else_a_person_decides(self):
        with store.transaction(self.db):
            self.db.execute("UPDATE workers SET role='DISABLED' WHERE id=?",(self.agy["id"],))
        self.answer_gap()
        [(reason,question)] = self.open_decisions()
        self.assertEqual(reason,"STAGE_BLOCKED")
        self.assertIn("不能收听音频",question)

    def test_gaps_reported_before_the_record_existed_are_learned_once(self):
        self.answer_gap()
        with store.transaction(self.db):
            self.db.execute("DELETE FROM worker_limits")          # as on a database from before this change
            self.assertEqual(capabilities.learn_from_history(self.db),1)
        self.assertEqual(capabilities.limits(self.db)[self.codex["id"]][0]["capability"],"listen_audio")
        with store.transaction(self.db):
            capabilities.forget(self.db,self.codex["id"])
            self.assertEqual(capabilities.learn_from_history(self.db),0)   # a person cleared it: it stays cleared
        self.assertEqual(capabilities.limits(self.db),{})

    def test_an_unknown_gap_whose_words_name_a_kind_is_reclassified(self):
        with store.transaction(self.db):
            self.db.execute("""INSERT INTO worker_limits(worker,capability,stage_name,detail,project,item,created)
                VALUES(?,?,?,?,?,?,?)""",(self.codex["id"],"other:当前会话无法直接试听音频","制作核心素材","能力不足：……",
                                         self.pid,self.item,time.time()))
            self.assertEqual(capabilities.reclassify(self.db),1)
        rows = self.db.execute("SELECT capability,stage_name FROM worker_limits").fetchall()
        self.assertEqual([tuple(r) for r in rows],[("listen_audio","制作核心素材")])

    def test_after_timeouts_the_gap_goes_back_to_the_worker_who_can(self):
        """Example: Antigravity timed out twice, the stage went to Codex, Codex could not listen — and a person had
        to send it back to Antigravity. The worker that timed out can still do the work."""
        for _ in range(2):
            job = scheduler.claim(self.db,item_id=self.item,worker_backend="agy")
            scheduler.finish(self.db,job,"TIMEOUT",{"summary":"执行超过 1800 秒，已停止进程"},"")
        rerun = self.db.execute("SELECT worker,origin FROM rerun_requests WHERE item=?",(self.item,)).fetchone()
        self.assertEqual((rerun["worker"],rerun["origin"]),(self.codex["id"],"auto_failover"))
        job = scheduler.claim(self.db,item_id=self.item)
        self.assertEqual(job["worker"]["id"],self.codex["id"])
        scheduler.finish(self.db,job,"COMPLETED",{"verdict":"BLOCKED","summary":CODEX_AUDIO,"feedback":""},"")
        self.assertEqual(self.open_decisions(),[])
        rerun = self.db.execute("SELECT worker,origin FROM rerun_requests WHERE item=?",(self.item,)).fetchone()
        self.assertEqual((rerun["worker"],rerun["origin"]),(self.agy["id"],"auto_capability"))

    def test_a_note_does_not_restart_the_failure_count(self):
        """Example: a 补充说明 given between two timeouts made the second look like the first, so Antigravity
        timed out a third time before anyone else was tried."""
        job = scheduler.claim(self.db,item_id=self.item,worker_backend="agy")
        item_control.control(self.db,self.item,"note",notes="02、03 两个变体都保持纯扑翅。")
        scheduler.finish(self.db,job,"TIMEOUT",{"summary":"执行超过 1800 秒，已停止进程"},"")
        job = scheduler.claim(self.db,item_id=self.item,worker_backend="agy")
        scheduler.finish(self.db,job,"TIMEOUT",{"summary":"执行超过 1800 秒，已停止进程"},"")
        rerun = self.db.execute("SELECT worker,origin FROM rerun_requests WHERE item=?",(self.item,)).fetchone()
        self.assertIsNotNone(rerun)
        self.assertEqual(rerun["origin"],"auto_failover")

    def test_every_agent_is_told_how_to_report_it(self):
        from game_loop_studio.runner import handoff_brief
        self.assertIn(capabilities.PREFIX,handoff_brief({"stage":"produce"}))


class CarryOverTest(GapCase):
    """What a worker said it cannot do in one group keeps it off such stages in every other group."""

    def pick(self, pid, stage_name, outputs):
        item_id = self.db.execute("SELECT id FROM work_items WHERE project=?",(pid,)).fetchone()[0]
        with store.transaction(self.db):
            self.db.execute("UPDATE work_items SET metadata=json_set(metadata,'$.outputs',json(?)) WHERE id=?",
                            (json.dumps(outputs),item_id))
        row = dict(self.db.execute("SELECT * FROM work_items WHERE id=?",(item_id,)).fetchone())
        row["metadata"] = json.loads(row["metadata"])
        flow = project_flow(self.db,pid)
        stage = {**next(s for s in stages(flow).values() if s["kind"]=="agent"),"name":stage_name}
        roster = [w for w in scheduler.worker_roster(self.db) if w["backend"] in ("codex","agy")]
        roster.sort(key=lambda w:w["backend"]!="codex")           # Codex would be first
        worker,_,reason = scheduler.find_worker(row,stage,flow,roster,set(),time.time(),limits=capabilities.limits(self.db))
        return worker,reason

    def test_another_group_routes_around_the_gap(self):
        self.answer_gap()
        other,_ = projects.create_group(self.db,self.home,"另一组","音频制作",("template","audio_production"))
        item_import.import_items(self.db,other,[{"id":"X-1","title":"虫鸣","acceptance":["按工单交付"]}])
        worker,_ = self.pick(other,"试听复核",["loops/sfx_night_insects_loop.wav"])
        self.assertEqual(worker["id"],self.agy["id"])
        worker,_ = self.pick(other,"试听复核",["fx_sheet.png"])       # not audio: Codex is fine
        self.assertEqual(worker["id"],self.codex["id"])

    def test_with_nobody_else_it_still_runs_and_clearing_forgets_it(self):
        self.answer_gap()
        with store.transaction(self.db):
            self.db.execute("UPDATE workers SET role='DISABLED' WHERE id=?",(self.agy["id"],))
        worker,_ = self.pick(self.pid,"试听复核",["a.wav"])
        self.assertEqual(worker["id"],self.codex["id"])
        with store.transaction(self.db):
            self.db.execute("UPDATE workers SET role='PRIMARY' WHERE id=?",(self.agy["id"],))
            capabilities.forget(self.db,self.codex["id"],"listen_audio")
        worker,_ = self.pick(self.pid,"试听复核",["a.wav"])
        self.assertEqual(worker["id"],self.codex["id"])


if __name__=="__main__":
    unittest.main()

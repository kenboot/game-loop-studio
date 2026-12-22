"""Lessons from CARD-X: a flow does not choose workers, and a long prompt never stops a worker from starting.

- Who works a stage is the task group's choice (stage preferences / review lists), never a whitelist in the flow:
  preferences order the candidates, any capable worker remains a fallback, and 「指定工人重跑」 can override.
- Every tool receives its prompt the same way; when a command line would be too long, the tool is pointed at prompt.md.
- A worker whose program cannot be started has not failed: the item goes back to the queue for someone else."""
import json
import os
import tempfile
import time
import unittest
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM","offscreen")

from game_loop_studio import flows,inputs,item_control,item_import,projects,runner,scheduler,schema,stage_assignment,store

ROOT = Path(__file__).resolve().parents[1]
LEGACY = """schema_version: 1
id: art_flow
name: 纸上花园 · ICON-A
entry: final_make
capabilities: {produce: 制作, review: 复核}
stages:
  - id: final_make
    name: 定稿制作
    kind: agent
    required_capabilities: [produce]
    prompt_file: produce.md
    worker_routes: {agy: {}, kimi: {ruling: 定稿返修}}
    transitions: {PASS: final_inspect}
  - id: final_inspect
    name: 材质实机签收
    kind: agent
    required_capabilities: [review]
    prompt_file: review.md
    worker_routes: {codex: {}, agy: {}}
    review_order: [codex, agy]
    transitions: {PASS: done, REWORK: final_make}
  - id: done
    name: 已完成
    kind: terminal
"""


class Base(unittest.TestCase):
    def setUp(self):
        (ROOT/".test-runs").mkdir(exist_ok=True)
        tmp = tempfile.TemporaryDirectory(dir=ROOT/".test-runs")
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)/"studio"
        self.db = schema.init(self.home)
        self.addCleanup(self.db.close)
        pack = self.home/"packs"/"art_flow"
        pack.mkdir(parents=True)
        for name in ("produce.md","review.md"):
            (pack/name).write_text("按工单制作。","utf-8")
        self.path = pack/"workflow.yaml"
        self.path.write_text(LEGACY,"utf-8")
        self.pid = flows.activate(self.db,self.path)
        projects.rename_group(self.db,self.pid,"ICON-A 改名后")
        with store.transaction(self.db):
            self.db.execute("UPDATE workers SET role='PRIMARY' WHERE backend IN ('codex','agy','kimi')")
            self.db.execute("""UPDATE workers SET tags='["produce","review"]' WHERE backend='codex'""")
            self.db.execute("""UPDATE workers SET tags='["produce"]' WHERE backend='kimi'""")
        item_import.import_items(self.db,self.pid,[{"id":"CARD-X","title":"盆栽花盆","acceptance":["按工单交付"],"metadata":{"ruling":"按侧影返修"}},
                                             {"id":"CARD-Y","title":"喷壶","acceptance":["按工单交付"],"metadata":{"ruling":"定稿返修"}}])

    def worker(self, backend):
        return next(w for w in scheduler.worker_roster(self.db) if w["backend"]==backend)

    def item(self, key):
        return self.db.execute("SELECT * FROM work_items WHERE external_id=?",(key,)).fetchone()

    def pick(self, key, requested=None):
        flow = flows.project_flow(self.db,self.pid)
        stage = next(s for s in flow["stages"] if s["id"]=="final_make")
        return scheduler.find_worker(self.item(key),stage,flow,scheduler.worker_roster(self.db),set(),time.time(),
                                     requested=requested)


class FlowsDoNotChooseWorkersTest(Base):
    def test_legacy_routes_move_to_the_group_and_leave_the_flow(self):
        text = self.path.read_text("utf-8")
        self.assertNotIn("worker_routes",text)
        self.assertNotIn("review_order",text)
        self.assertIn("required_capabilities: [produce]",text)           # the author's layout is kept
        prefs = stage_assignment.preferences(self.db,self.pid)
        self.assertEqual(prefs["final_make"],[{"worker":"agy","when":{},"rank":0},                     # equals, like before
                                               {"worker":"kimi","when":{"ruling":"定稿返修"},"rank":0}])
        self.assertNotIn("final_inspect",prefs)
        self.assertEqual(json.loads(self.db.execute("SELECT workers FROM review_assignments WHERE stage='final_inspect'").fetchone()[0]),
                         ["codex","agy"])
        self.assertEqual(self.db.execute("SELECT name FROM projects WHERE id=?",(self.pid,)).fetchone()[0],"纸上花园 · ICON-A 改名后")

    def test_preference_comes_first_but_never_excludes(self):
        worker,_,_ = self.pick("CARD-X")
        self.assertEqual(worker["backend"],"agy")                          # preferred
        with store.transaction(self.db):
            self.db.execute("UPDATE workers SET cooldown=? WHERE backend='agy'",(time.time()+3600,))
        worker,_,_ = self.pick("CARD-X")
        self.assertEqual(worker["backend"],"codex")                        # CARD-X no longer stuck: any capable worker
        flow = flows.project_flow(self.db,self.pid)
        stage = next(s for s in flow["stages"] if s["id"]=="final_make")
        self.assertEqual(scheduler.failover_worker(self.db,self.item("CARD-X"),stage,"auto_failover")["backend"],"agy")

    def test_named_only_workers_follow_the_group_conditions(self):
        with store.transaction(self.db):
            self.db.execute("UPDATE workers SET cooldown=? WHERE backend IN ('agy','codex')",(time.time()+3600,))
        worker,_,reason = self.pick("CARD-X")
        self.assertIsNone(worker)
        self.assertIn("Kimi Code 只接阶段分工里指定给它的阶段",reason)
        worker,_,_ = self.pick("CARD-Y")                                    # ruling matches the condition
        self.assertEqual(worker["backend"],"kimi")
        worker,_,_ = self.pick("CARD-X",requested=self.worker("kimi")["id"])  # 指定工人重跑 overrides
        self.assertEqual(worker["backend"],"kimi")

    def test_item_pin_admits_an_opt_in_worker_without_changing_the_stage_assignment(self):
        item = self.item("CARD-X")
        worker = self.worker("kimi")
        item_control.control(self.db,item["id"],"pin",worker=worker["id"])
        flow = flows.project_flow(self.db,self.pid)
        queue = scheduler.project_queue(self.db,self.pid,flow,[self.item("CARD-X"),self.item("CARD-Y")])
        self.assertEqual(queue[item["id"]][2:],("Kimi Code",""))
        job = scheduler.claim(self.db,item_id=item["id"])
        self.assertEqual(job["worker"]["id"],worker["id"])
        self.assertEqual(stage_assignment.preferences(self.db,self.pid)["final_make"][1]["when"],
                         {"ruling":"定稿返修"})

    def test_pending_production_retry_uses_current_routing_and_waits_for_inputs(self):
        item = self.item("CARD-Y")
        item_control.control(self.db,item["id"],"pin",worker=self.worker("codex")["id"])
        self.db.execute("UPDATE workers SET role='DISABLED' WHERE backend='agy'")
        for _ in range(2):
            job = scheduler.claim(self.db,item_id=item["id"])
            self.assertEqual(job["worker"]["backend"],"codex")
            scheduler.finish(self.db,job,"FAILED",{"summary":"执行失败"},"")
        self.assertEqual(tuple(self.db.execute("SELECT worker,origin FROM rerun_requests").fetchone()),
                         (self.worker("kimi")["id"],"auto_failover"))

        for pref in stage_assignment.listing(self.db,self.pid):
            if pref["worker"]=="kimi":
                stage_assignment.remove(self.db,pref["id"])
        self.db.execute("UPDATE workers SET role='PRIMARY' WHERE backend='agy'")
        flow = flows.project_flow(self.db,self.pid)
        queue = scheduler.project_queue(self.db,self.pid,flow,[self.item("CARD-Y")])
        self.assertEqual(queue[item["id"]][2:],("Antigravity",""))

        required = self.home/"new-reference.txt"
        metadata = {**json.loads(item["metadata"]),inputs.AWAITED:[str(required)]}
        self.db.execute("UPDATE work_items SET metadata=? WHERE id=?",(json.dumps(metadata),item["id"]))
        queue = scheduler.project_queue(self.db,self.pid,flow,[self.item("CARD-Y")])
        self.assertIn("等待输入",queue[item["id"]][3])
        self.assertIsNone(scheduler.claim(self.db,item_id=item["id"]))
        required.write_text("fixture","utf-8")
        job = scheduler.claim(self.db,item_id=item["id"])
        self.assertEqual(job["worker"]["backend"],"agy")
        self.assertEqual(self.item("CARD-Y")["pinned"],self.worker("codex")["id"])

    def test_later_item_pin_supersedes_queued_auto_switch_in_preview_and_dispatch(self):
        item = self.item("CARD-X")
        codex,agy = self.worker("codex"),self.worker("agy")
        flow = flows.project_flow(self.db,self.pid)
        stage = flow["stages"][0]
        item_control.control(self.db,item["id"],"pin",worker=codex["id"])
        store.event(self.db,"DISPATCH","上一轮已领取",self.pid,item["id"])
        scheduler.auto_route(self.db,item,stage,agy,"REWORK_LIMIT","auto_switch","返修超限，自动换人")
        self.db.execute("UPDATE workers SET cooldown=? WHERE id=?",(time.time()+3600,agy["id"]))

        def preview():
            return scheduler.project_queue(self.db,self.pid,flow,[self.item("CARD-X")])[item["id"]]

        self.assertIn("Antigravity",preview()[3])     # a pin already used in the previous run permits failover
        item_control.control(self.db,item["id"],"pin",worker=codex["id"])
        self.assertEqual(preview()[2:],("Codex",""))
        self.assertIsNotNone(self.db.execute("SELECT 1 FROM rerun_requests WHERE item=?",(item["id"],)).fetchone())
        self.db.execute("UPDATE workers SET cooldown=? WHERE id=?",(time.time()+3600,codex["id"]))
        self.assertIn("Codex",preview()[3])
        self.assertNotIn("Antigravity",preview()[3])
        self.assertIsNone(scheduler.claim(self.db,item_id=item["id"]))
        self.db.execute("UPDATE workers SET cooldown=0 WHERE id=?",(codex["id"],))
        job = scheduler.claim(self.db,item_id=item["id"])
        self.assertEqual(job["worker"]["id"],codex["id"])
        self.assertFalse(self.db.execute("SELECT 1 FROM rerun_requests WHERE item=?",(item["id"],)).fetchone())
        self.assertNotIn("自动换人",self.db.execute("SELECT assignment FROM stage_runs WHERE id=?",(job["run"],)).fetchone()[0])

    def test_later_pin_preserves_explicit_one_off_and_independent_review_assignment(self):
        cases = [("CARD-X","final_make","rerun"),("CARD-Y","final_inspect","auto_failover")]
        flow = flows.project_flow(self.db,self.pid)
        agy = self.worker("agy")
        for key,stage,origin in cases:
            with self.subTest(stage=stage):
                item = self.item(key)
                self.db.execute("UPDATE work_items SET stage=? WHERE id=?",(stage,item["id"]))
                self.db.execute("INSERT INTO rerun_requests(item,stage,worker,origin) VALUES(?,?,?,?)",
                                (item["id"],stage,agy["id"],origin))
                item_control.control(self.db,item["id"],"pin",worker=self.worker("kimi")["id"])
                queue = scheduler.project_queue(self.db,self.pid,flow,[self.item(key)])
                job = scheduler.claim(self.db,item_id=item["id"])
                self.assertEqual(queue[item["id"]][2:],(job["worker"]["name"],""))
                if origin=="rerun":
                    self.assertEqual(job["worker"]["id"],agy["id"])
                else:
                    self.assertEqual(job["worker"]["backend"],"codex")   # the review list still applies
                    assignment = self.db.execute("SELECT assignment FROM stage_runs WHERE id=?",(job["run"],)).fetchone()[0]
                    self.assertIn(scheduler.RERUN_LABELS[origin],assignment)

    def test_group_can_change_who_comes_first(self):
        rows = stage_assignment.listing(self.db,self.pid)
        for row in rows:
            stage_assignment.remove(self.db,row["id"])
        stage_assignment.add(self.db,self.pid,"final_make",self.worker("codex")["id"])
        worker,_,_ = self.pick("CARD-X")
        self.assertEqual(worker["backend"],"codex")
        self.assertEqual(stage_assignment.strip_source("a: 1\nstages:\n- id: x\n  worker_routes:\n    agy: {}\n").count("worker_routes"),0)


class PromptDeliveryTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name)

    def test_short_prompts_are_left_alone(self):
        command = ["agy.exe","--output-format","stream-json","-p","做一件小事"]
        sent,stdin,pointed = runner.deliver(command,None,self.folder,"agy",prompt="做一件小事")
        self.assertEqual((sent,stdin,pointed),(command,None,False))
        self.assertEqual((self.folder/"prompt.md").read_text("utf-8"),"做一件小事")

    def test_long_argument_prompts_point_to_a_file(self):
        prompt = "返修历史与附件路径。"*6000
        for backend,command in (("agy",["agy.exe","--log-file","x.log","-p",prompt]),("kimi",["kimi.exe","--output-format","stream-json",prompt])):
            sent,stdin,pointed = runner.deliver(command,None,self.folder,backend,prompt=prompt)
            self.assertTrue(pointed)
            self.assertLess(runner.launch_length(sent),runner.LAUNCH_LIMIT)
            self.assertIn(str((self.folder/"prompt.md").resolve()),sent[-1])     # the prompt slot holds the pointer
            self.assertEqual(sent[sent.index("--add-dir")+1],str(self.folder.resolve()))
            if backend=="agy":
                self.assertEqual(sent[-2],"-p")
            self.assertEqual((self.folder/"prompt.md").read_text("utf-8"),prompt)

    def test_stdin_tools_keep_stdin(self):
        prompt = "很长的说明"*20000
        sent,stdin,pointed = runner.deliver(["codex.exe","exec","-"],prompt,self.folder,"codex")
        self.assertEqual((stdin,pointed),(prompt,False))

    def test_bulky_context_stays_in_input_json(self):
        context = {"id":1,"external_id":"CARD-X","title":"盆栽花盆","stage":"final_make","run_dir":str(self.folder),
                   "rework_trail":[{"feedback":"冠下珊瑚色被深缝切断。"*300}]*8}
        block = runner.context_block(context)
        self.assertLess(len(block),2000)
        self.assertIn("input.json",block)
        self.assertIn("8 轮返修",block)
        self.assertIn("CARD-X",runner.context_block({"id":1,"external_id":"CARD-X","run_dir":str(self.folder)}))


class LaunchFailureTest(Base):
    def test_a_program_that_cannot_start_hands_the_item_on(self):
        item = self.item("CARD-X")
        agy = self.worker("agy")
        version = self.db.execute("SELECT active_version FROM projects WHERE id=?",(self.pid,)).fetchone()[0]
        flow = flows.project_flow(self.db,self.pid)
        stage = next(s for s in flow["stages"] if s["id"]=="final_make")
        for _ in range(3):                                           # repeated start failures never become a decision
            with store.transaction(self.db):
                run = self.db.execute("""INSERT INTO stage_runs(item,version,stage,worker,attempt,status,started)
                                         VALUES(?,?,'final_make',?,1,'RUNNING',?)""",(item["id"],version,agy["id"],time.time())).lastrowid
                self.db.execute("UPDATE work_items SET status='RUNNING' WHERE id=?",(item["id"],))
            job = {"item":dict(item),"worker":dict(agy),"stage":stage,"run":run}
            scheduler.finish(self.db,job,"LAUNCH_ERROR",{"summary":"工作台没能启动 Antigravity：[WinError 206] 文件名或扩展名太长"},"log")
        self.assertEqual(self.item("CARD-X")["status"],"QUEUED")
        self.assertIsNone(self.db.execute("SELECT 1 FROM decisions WHERE item=? AND resolved IS NULL",(item["id"],)).fetchone())
        rested = self.worker("agy")
        self.assertGreater(rested["cooldown"],time.time())
        self.assertIn("WinError 206",rested["error"])
        worker,_,_ = self.pick("CARD-X")
        self.assertEqual(worker["backend"],"codex")


if __name__ == "__main__":
    unittest.main()

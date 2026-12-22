import copy
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import yaml

from game_loop_studio import faults,flows,item_control,item_import,packs,reporting,schema,store
from game_loop_studio.runner import execute
from game_loop_studio.scheduler import claim,finish,project_queue,recover
from game_loop_studio.workflow import validate
from game_loop_studio.workspaces import WorkspaceBlocked,finalize,git,prepare


class StudioTest(unittest.TestCase):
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

    def rows(self,sql,params=()):
        return [tuple(r) for r in self.db.execute(sql,params)]

    def done(self,job,v="PASS"):
        finish(self.db,job,"COMPLETED",{"verdict":v,"summary":"回件","feedback":"意见"},"output.log")

    def drain(self):
        subprocess.run([sys.executable,"-m","game_loop_studio","--data-dir",str(self.home),"daemon","--drain"],
                       check=True,timeout=45)

    def test_demo_daemon_through_manual_approval_and_report(self):
        self.drain()
        self.assertEqual(self.rows("SELECT status FROM work_items ORDER BY id"),[("DONE",),("DONE",),("NEED_HUMAN",)])
        self.assertEqual(self.rows("SELECT verdict FROM stage_runs WHERE item=2 ORDER BY id"),[("PASS",),("REWORK",),("PASS",),("PASS",)])
        self.assertEqual(self.rows("SELECT count(*) FROM resource_locks"),[(0,)])
        self.assertEqual(packs.demo(self.db,self.home),self.pid)
        self.assertEqual(self.rows("SELECT count(*) FROM work_items"),[(3,)])
        item_control.control(self.db,3,"approve")
        self.assertEqual(self.rows("SELECT count(*) FROM work_items WHERE status='DONE'"),[(3,)])
        path = reporting.make_digest(self.db,self.home,self.pid)
        self.assertIn("DONE · 3",path.read_text("utf-8"))
        self.assertIn("DEMO-02 · 背包图标",path.read_text("utf-8"))
        self.assertIn("核对交付清单 · 本地脚本 · REWORK",path.read_text("utf-8"))
        reopened = store.connect(self.home)
        try:
            self.assertEqual(reopened.execute("SELECT count(*) FROM decisions WHERE resolved IS NULL").fetchone()[0],0)
        finally:
            reopened.close()

    def test_concurrent_claim_respects_tool_lock_and_pinning(self):
        self.db.execute("UPDATE workers SET locks=? WHERE backend='script'",('["tool:single"]',))
        def claimant(_):
            db = store.connect(self.home)
            try:
                return claim(db)
            finally:
                db.close()
        with ThreadPoolExecutor(3) as pool:
            jobs = list(pool.map(claimant,range(3)))
        job, = [j for j in jobs if j]
        self.assertEqual(self.rows("SELECT count(*) FROM resource_locks"),[(2,)])
        self.done(job)
        self.assertIsNotNone(claim(self.db))

    def test_queue_order_matches_dispatch_and_preserves_filtered_rank(self):
        def queue():
            return project_queue(self.db,self.pid,flows.project_flow(self.db,self.pid),
                                 self.db.execute("SELECT * FROM work_items").fetchall())
        store.set_paused(self.db,self.pid,True)
        self.assertEqual([queue()[i][0] for i in (1,2,3)],[1,2,None])
        store.set_item_priority(self.db,2,10)
        self.assertEqual([queue()[i][0] for i in (1,2,3)],[2,1,None])
        self.assertIsNone(claim(self.db))
        self.assertFalse(self.rows("SELECT * FROM stage_runs"))
        # Pinned to a script worker that is switched off: nobody runs it, and its rank stays. (A pin to a model worker
        # would not hold it here: this flow has only script stages, which the local script runs whoever is pinned.)
        off = self.db.execute("""INSERT INTO workers(name,backend,role,priority,capacity,tags)
                                 VALUES('停用脚本','script','DISABLED',1,1,'["verify"]')""").lastrowid
        item_control.control(self.db,2,"pin",worker=off)
        self.assertFalse(queue()[2][2])
        self.assertTrue(queue()[1][2])
        store.set_paused(self.db,self.pid,False)
        self.assertEqual(claim(self.db)["item"]["id"],1)
        self.assertEqual(self.rows("SELECT dispatch_mode FROM stage_runs"),[("auto",)])
        item_control.control(self.db,2,"pin",worker=None)
        store.set_paused(self.db,self.pid,True)
        single=claim(self.db,item_id=2)
        self.assertEqual(single["item"]["id"],2)
        self.assertEqual(self.rows("SELECT dispatch_mode FROM stage_runs WHERE item=2"),[("single",)])

    def test_preview_respects_shared_lock_and_local_cap_reset(self):
        from datetime import date
        workers=self.db.execute("SELECT * FROM workers WHERE backend='script'").fetchone()
        self.db.execute("UPDATE workers SET locks=?,capacity=3 WHERE id=?",('["tool:blender"]',workers["id"]))
        job=claim(self.db)
        def waiting():
            return project_queue(self.db,self.pid,flows.project_flow(self.db,self.pid),
                self.db.execute("SELECT * FROM work_items").fetchall())[2]
        self.assertIn("释放",waiting()[3])
        self.assertIsNone(claim(self.db))
        self.done(job)
        self.db.execute("UPDATE workers SET daily_cap=1,used=1,usage_day=? WHERE id=?",
                        (date.today().isoformat(),workers["id"]))
        self.assertIn("每日上限",waiting()[3])
        self.db.execute("UPDATE workers SET usage_day='1990-01-01' WHERE id=?",(workers["id"],))
        self.assertEqual(waiting()[2],workers["name"])
        self.assertEqual(self.rows("SELECT usage_day FROM workers WHERE id=?",(workers["id"],)),[("1990-01-01",)])

    def test_rate_limit_backup_cap_and_pinned_worker(self):
        self.db.execute("UPDATE workers SET quota_group='shared',cooldown_scope='GROUP' WHERE id=1")
        self.db.execute("""INSERT INTO workers(name,backend,role,priority,capacity,tags,daily_cap,quota_group)
                        VALUES('备用','script','BACKUP',1,1,'["verify"]',1,'independent')""")
        self.db.execute("""INSERT INTO workers(name,backend,role,priority,capacity,tags,quota_group)
                        VALUES('共享','script','PRIMARY',200,1,'["verify"]','shared')""")
        job = claim(self.db)
        finish(self.db,job,"RATE_LIMITED",{"summary":"429"},"log")
        self.assertEqual(self.rows("SELECT count(*) FROM workers WHERE cooldown>0"),[(2,)])
        self.assertEqual(self.rows("SELECT reworks FROM work_items WHERE id=1"),[("{}",)])
        item_control.control(self.db,1,"pin",worker=1)
        next_job = claim(self.db)
        self.assertEqual(next_job["worker"]["name"],"备用")
        self.assertEqual(next_job["item"]["id"],2)
        self.done(next_job)
        self.assertIsNone(claim(self.db))

    def test_errors_recover_and_duplicate_results(self):
        for _ in range(2):
            job = claim(self.db)
            finish(self.db,job,"FAILED",{"summary":"CLI exited"},"log")
        self.assertEqual(self.rows("SELECT reason FROM decisions WHERE item=1"),[("EXEC_ERROR",)])
        self.done(job)
        self.assertEqual(self.rows("SELECT status FROM work_items WHERE id=1"),[("NEED_HUMAN",)])
        active = claim(self.db)
        recover(self.db)
        self.assertEqual(self.rows("SELECT status FROM stage_runs WHERE id=?",(active["run"],)),[("CANCELLED",)])
        # Interruptions requeue by themselves; only one that keeps repeating on the same stage is escalated.
        for _ in range(faults.INTERNAL_LIMIT-1):
            again = claim(self.db)
            self.assertEqual(again["item"]["id"],active["item"]["id"])
            self.assertIn("自动重新排队",again["item"]["feedback"])
            self.assertEqual(self.rows("SELECT reason FROM decisions WHERE item=? AND resolved IS NULL",(active["item"]["id"],)),[])
            recover(self.db)
        self.assertEqual(self.rows("SELECT reason FROM decisions WHERE item=? AND resolved IS NULL",(active["item"]["id"],)),
                         [("EXEC_ERROR",)])
        self.assertIsNone(claim(self.db))

    def test_rework_cap_and_human_reset(self):
        self.done(claim(self.db))
        for count in range(3):
            job = claim(self.db)
            self.assertEqual(job["stage"]["id"],"check")
            self.done(job,"REWORK")
            if count<2:
                self.done(claim(self.db))
        self.assertEqual(self.rows("SELECT reason FROM decisions WHERE item=1"),[("REWORK_LIMIT",)])
        item_control.control(self.db,1,"return","prepare","按新尺寸返修")
        self.assertEqual(self.rows("SELECT reworks,status,feedback FROM work_items WHERE id=1"),[("{}","QUEUED","按新尺寸返修")])

    def test_dependency_cycle_rolls_back(self):
        with self.assertRaisesRegex(ValueError,"循环"):
            item_import.import_items(self.db,self.pid,[{"id":"X","title":"x","depends_on":[["X","DONE"]]}])
        self.assertFalse(self.rows("SELECT id FROM work_items WHERE external_id='X'"))

    def test_single_item_keeps_project_paused_and_updates_history(self):
        store.set_paused(self.db,self.pid,True)
        self.assertIsNone(claim(self.db))
        job = claim(self.db,item_id=2)
        self.assertEqual(job["item"]["id"],2)
        status,reply,log = execute(self.home,job)
        finish(self.db,job,status,reply,log)
        self.assertEqual(self.rows("SELECT state,called,finished IS NOT NULL FROM executions"),[("COMPLETED",1,1)])
        self.assertEqual(self.rows("SELECT paused FROM projects"),[(1,)])
        self.assertIsNone(claim(self.db))

    def test_legacy_google_pins_move_to_antigravity(self):
        self.db.execute("DELETE FROM settings WHERE key='retired_gemini_cli'")
        old = self.db.execute("""INSERT INTO workers(name,backend,role,priority,capacity,tags)
                             VALUES('Gemini','gemini','PRIMARY',100,1,'[]')""").lastrowid
        item_control.control(self.db,2,"pin",worker=old)
        self.db.execute("INSERT INTO health_checks VALUES('订阅','Gemini','认证失效','',0)")
        schema.init(self.home).close()
        self.assertEqual(self.rows("SELECT backend FROM workers JOIN work_items ON workers.id=pinned WHERE work_items.id=2"),[("agy",)])
        self.assertEqual(self.rows("SELECT role FROM workers WHERE id=?",(old,)),[("DISABLED",)])
        self.assertFalse(self.rows("SELECT * FROM health_checks WHERE target='Gemini'"))

    def test_usage_preserves_provider_counters_and_unknowns(self):
        from game_loop_studio.usage import usage_fields
        from game_loop_studio.health import group_light
        from game_loop_studio.quotas import agy_quota_text
        path = self.home/"sample.log"
        path.write_text('{"type":"turn.completed","usage":{"input_tokens":10,"cached_input_tokens":3,"output_tokens":4}}')
        self.assertEqual(usage_fields("codex",path),dict(input_tokens=10,cached_tokens=3,output_tokens=4,total_tokens=14))
        path.write_text('{"usage":{"input_tokens":0,"total_tokens":9}}')
        self.assertEqual(usage_fields("agy",path),dict(input_tokens=0,total_tokens=9))
        from game_loop_studio.runner import live_activity
        path.write_text('{"event":"init"}\n{"event":"step_update","step_update":{"step_type":"view_file","step_index":1}}\n')
        self.assertIn("步骤 2",live_activity("agy",path))
        with path.open("a") as stream:
            stream.write('{"event":"result","result":{"usage":{"input_tokens":6,"output_tokens":3,"total_tokens":9}}}\n')
        self.assertEqual(usage_fields("agy",path),dict(input_tokens=6,output_tokens=3,total_tokens=9))
        self.assertIn("0%",agy_quota_text("Gemini Models\tWeekly Limit Remaining\t0%\t2026-11-25T00:02:34Z"))
        with self.assertRaises(ValueError):
            agy_quota_text("")
        self.assertEqual(group_light(["正常","认证失效"]),"red")
        self.assertEqual(group_light(["未检测","冷却中"]),"amber")

    def test_snapshot_reload_handles_removed_stage(self):
        p = Path(self.rows("SELECT path FROM projects")[0][0])
        source = p.read_text("utf-8")
        flow = yaml.safe_load(source)
        flow["entry"] = "check"
        flow["stages"] = flow["stages"][1:]
        flow["stages"][0]["transitions"]["REWORK"] = "check"
        updated = yaml.safe_dump(flow,allow_unicode=True)
        p.write_text(updated,"utf-8")
        self.assertEqual(flows.project_flow(self.db,self.pid)["entry"],"prepare")
        flows.activate(self.db,p)
        self.assertEqual(self.rows("SELECT count(*) FROM decisions WHERE reason='WORKFLOW_MIGRATION'"),[(3,)])
        item_control.control(self.db,1,"return","check","迁移至校验")
        self.assertEqual(claim(self.db)["stage"]["id"],"check")

    def test_validates_graph_and_script_paths(self):
        source = self.rows("SELECT source FROM workflow_versions")[0][0]
        root = self.home/"packs/local_demo"
        with self.assertRaisesRegex(ValueError,"目标阶段"):
            validate(source.replace("PASS: check","PASS: absent"),root)
        with self.assertRaisesRegex(ValueError,"越界"):
            validate(source.replace("scripts/demo.py","../outside.py"),root)
        with self.assertRaisesRegex(ValueError,"重复"):
            validate(source+"\nname: second",root)

    def test_report_global_override_and_disable(self):
        store.set_interval(self.db,None,1)
        self.assertAlmostEqual(self.rows("SELECT next_digest FROM projects")[0][0]-time.time(),60,delta=3)
        store.set_interval(self.db,self.pid,0)
        store.set_interval(self.db,None,30)
        self.assertEqual(self.rows("SELECT next_digest FROM projects"),[(None,)])
        store.set_interval(self.db,self.pid,None)
        self.assertAlmostEqual(self.rows("SELECT next_digest FROM projects")[0][0]-time.time(),1800,delta=3)

    def test_dirty_project_is_read_only_and_no_worktree_is_created(self):
        original = self.home.parent/"game"
        original.mkdir()
        git(original,"init","-q")
        git(original,"config","user.name","Studio Test")
        git(original,"config","user.email","studio@example.invalid")
        doc = original/"notes.md"
        before = '# Art\n\n<a id="scope"></a>\n\n## Scope\n\nExisting\n\n## Next\n\n'
        doc.write_text(before,"utf-8")
        git(original,"add","notes.md")
        git(original,"commit","-qm","baseline")
        doc.write_text(before+"Uncommitted user edit\n","utf-8")
        flow = {"id":"test","workspaces":{"game":{"path":str(original),"git_write":True}},
                "context_files":[{"id":"scope","workspace":"game","mode":"append_note","anchor":"#scope","rel_path":"notes.md"}]}
        stage = {"id":"review","workdir":"game","git_commit":True,"context_writes":["scope"]}
        head = git(original,"rev-parse","HEAD")
        with self.assertRaises(WorkspaceBlocked):
            prepare(self.home,flow,stage,self.home)
        with self.assertRaises(WorkspaceBlocked):
            finalize({"stage":stage,"flow":flow},original,{"game":original},{"verdict":"PASS"})
        self.assertEqual(git(original,"rev-parse","HEAD"),head)
        self.assertEqual(doc.read_text("utf-8"),before+"Uncommitted user edit\n")
        self.assertFalse((original.parent/".gls-worktrees").exists())
        flow["workspaces"]["game"]["worktree_mode"] = "in_place_if_clean"
        with self.assertRaises(WorkspaceBlocked):
            prepare(self.home,flow,stage,self.home)


if __name__ == "__main__":
    unittest.main()

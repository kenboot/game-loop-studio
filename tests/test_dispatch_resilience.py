import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import closing, redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from unittest.mock import Mock, patch

from game_loop_studio import daemon, delivery_gate, flows, inputs, item_control, kimi, packs, runner, scheduler, schema, store
from game_loop_studio.usage import Execution
from game_loop_studio.__main__ import main


class ResilienceTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name)/"studio"
        self.db = schema.init(self.home)
        self.addCleanup(self.db.close)
        self.pid = packs.demo(self.db,self.home)
        store.set_paused(self.db,self.pid,False)

    def test_idle_dispatch_does_not_need_the_database_writer_lock(self):
        store.set_paused(self.db,self.pid,True)
        self.db.execute("PRAGMA busy_timeout=0")
        with closing(store.connect(self.home)) as writer, store.transaction(writer):
            self.assertIsNone(scheduler.claim(self.db))
        job = scheduler.claim(self.db,item_id=1)
        self.assertEqual(job["item"]["id"],1)

    def test_invalid_candidate_cannot_block_a_different_item_or_spend_quota(self):
        self.db.execute("UPDATE work_items SET reworks='not json' WHERE id=1")
        job = scheduler.claim(self.db)
        self.assertEqual(job["item"]["id"],2)
        self.assertEqual(self.db.execute("SELECT count(*) FROM stage_runs WHERE item=1").fetchone()[0],0)
        self.assertEqual(self.db.execute("SELECT sum(used) FROM workers").fetchone()[0],1)
        self.assertEqual(self.db.execute("SELECT reason FROM decisions WHERE item=1").fetchone()[0],"EXEC_ERROR")

    def test_removed_stage_and_old_skip_cycle_have_a_visible_stop(self):
        self.db.execute("UPDATE work_items SET stage='removed' WHERE id=1")
        flow = flows.project_flow(self.db,self.pid)
        stage = next(s for s in flow["stages"] if s["id"]=="prepare")
        stage.update(skip_if="item.metadata.color == 'blue'",transitions={"PASS":"prepare"})
        self.db.execute("UPDATE workflow_versions SET source=? WHERE id=(SELECT active_version FROM projects WHERE id=?)",
                        (json.dumps(flow),self.pid))
        self.db.execute("""UPDATE work_items SET metadata=json_set(metadata,'$.color','blue') WHERE id=2""")
        self.assertIsNone(scheduler.claim(self.db))
        reasons = dict(self.db.execute("SELECT item,reason FROM decisions"))
        self.assertEqual(reasons[1],"WORKFLOW_MIGRATION")
        self.assertEqual(reasons[2],"EXEC_ERROR")
        self.assertFalse(self.db.execute("SELECT 1 FROM passed_stages WHERE item=2").fetchone())

    def test_delivery_gate_cycle_is_bounded_in_both_directions(self):
        stage = {"id":"inspect","kind":"script","transitions":{"PASS":"inspect"}}
        flow = {"entry":"inspect","stages":[stage]}
        item = {"delivery":str(self.home)}
        for call in (lambda:delivery_gate.before_gate(flow,stage,item),lambda:delivery_gate.external_delivery(flow,item)):
            with patch.object(delivery_gate,"skip",side_effect=[True,True,True]),self.assertRaisesRegex(ValueError,"循环"):
                call()

    def test_a_bad_peer_cannot_block_claim_or_a_good_items_receipt(self):
        self.db.execute("UPDATE work_items SET metadata='broken' WHERE id=1")
        self.db.execute("UPDATE work_items SET metadata=json_set(metadata,'$.delivery',?) WHERE id=2",(str(self.home),))
        job = scheduler.claim(self.db)
        self.assertEqual(job["item"]["id"],2)
        self.assertEqual(self.db.execute("SELECT reason FROM decisions WHERE item=1").fetchone()[0],"EXEC_ERROR")
        self.db.execute("UPDATE work_items SET status='DONE' WHERE id=1")
        from game_loop_studio import delivery_access, dependencies
        self.assertIn("DEMO-01",dependencies.dependency_wait(self.db,3))
        self.assertEqual(delivery_access.check_accepted(self.db,self.pid,self.home,job["item"],time.time()),[])
        scheduler.finish(self.db,job,"COMPLETED",{"verdict":"PASS","summary":"完成"},"")
        self.assertEqual(self.db.execute("SELECT status FROM stage_runs WHERE id=?",(job["run"],)).fetchone()[0],"COMPLETED")

    def test_write_probe_preserves_existing_files_and_concurrent_checks(self):
        from concurrent.futures import ThreadPoolExecutor
        sentinel = self.home/f".gls-write-check-{os.getpid()}"
        sentinel.write_text("已存在","utf-8")
        with ThreadPoolExecutor(8) as pool:
            checks = list(pool.map(lambda _:inputs.delivery_unwritable(str(self.home),fresh=True),range(16)))
        self.assertEqual(checks,[""]*16)
        self.assertEqual(sentinel.read_text("utf-8"),"已存在")
        self.assertEqual(list(self.home.glob(".gls-write-check-*")),[sentinel])

    def test_retry_busy_receipt_and_startup_recovery_without_rerunning_worker(self):
        self.db.execute("UPDATE work_items SET status='FROZEN' WHERE id!=1")
        completed = []
        def work(home,job):
            completed.append(job["run"])
            return "COMPLETED",{"verdict":"PASS","summary":"完成"},"test"
        recover,finish = scheduler.recover,scheduler.finish
        initialize,put = daemon.init,daemon.put
        startup = []
        def init_once(home):
            if not startup:
                startup.append("init")
                raise sqlite3.OperationalError("database is locked")
            return initialize(home)
        def put_once(db,key,value):
            if key=="daemon_seen" and len(startup)==1:
                startup.append("register")
                raise sqlite3.OperationalError("database is locked")
            return put(db,key,value)
        tried_recover, receipts = [],[]
        def recover_once(db):
            tried_recover.append(True)
            if len(tried_recover)==1:
                raise sqlite3.OperationalError("database is locked")
            return recover(db)
        def finish_once(db,job,*args):
            receipts.append(job["run"])
            if len(receipts)==1:
                raise sqlite3.OperationalError("database is locked")
            return finish(db,job,*args)
        with patch.object(daemon,"init",init_once),patch.object(daemon,"put",put_once),patch.object(daemon,"recover",recover_once), \
                patch.object(daemon,"execute",work),patch.object(daemon,"finish",finish_once):
            daemon.serve(self.home,drain=True)
        self.assertEqual(startup,["init","register"])
        self.assertEqual(self.db.execute("SELECT count(*) FROM events WHERE kind='DAEMON' AND message='调度已启动'").fetchone()[0],1)
        self.assertEqual(len(tried_recover),2)
        self.assertEqual(receipts[:2],[completed[0],completed[0]])
        self.assertEqual(completed,list(dict.fromkeys(receipts)))
        self.assertEqual(self.db.execute("SELECT status FROM work_items WHERE id=1").fetchone()[0],"DONE")
        self.assertFalse(self.db.execute("SELECT 1 FROM resource_locks").fetchone())
        self.assertFalse(self.db.execute("SELECT 1 FROM stage_runs WHERE status!='COMPLETED'").fetchone())

    def test_busy_telemetry_is_committed_once_with_the_receipt(self):
        job = scheduler.claim(self.db)
        track = Execution(self.home,job,self.home)
        with closing(store.connect(self.home)) as writer,store.transaction(writer):
            track.update("正在调用",called=1,prompt_bytes=321)
            track.update("已回件",state="COMPLETED",finished=time.time(),total_tokens=43)
        job["pending_usage"] = dict(track.pending)
        result = {"verdict":"PASS","summary":"完成"}
        scheduler.finish(self.db,job,"COMPLETED",result,"")
        scheduler.finish(self.db,job,"COMPLETED",result,"")
        row = self.db.execute("SELECT state,called,prompt_bytes,total_tokens,finished FROM executions WHERE run=?",(job["run"],)).fetchone()
        self.assertEqual(tuple(row)[:4],("COMPLETED",1,321,43))
        self.assertIsNotNone(row["finished"])

    def test_single_item_command_recovers_an_orphan_and_retries_only_the_receipt(self):
        orphan = scheduler.claim(self.db)
        finish = scheduler.finish
        receipts = []
        def busy_once(db,job,*args):
            receipts.append(job["run"])
            if len(receipts)==1:
                raise sqlite3.OperationalError("database is locked")
            return finish(db,job,*args)
        err = StringIO()
        with patch.object(scheduler,"finish",busy_once),patch.object(runner,"execute",return_value=(
                "COMPLETED",{"verdict":"PASS","summary":"完成"},"test")) as work,redirect_stdout(StringIO()),redirect_stderr(err):
            result = main(["--data-dir",str(self.home),"run-item",str(orphan["item"]["id"])])
        self.assertEqual(result,0,err.getvalue())
        work.assert_called_once()
        self.assertEqual(receipts,[receipts[0],receipts[0]])
        self.assertNotEqual(receipts[0],orphan["run"])
        self.assertEqual(self.db.execute("SELECT status FROM stage_runs WHERE id=?",(orphan["run"],)).fetchone()[0],"CANCELLED")

    def test_restart_after_recorded_model_completion_keeps_the_item_from_automatic_redispatch(self):
        job = scheduler.claim(self.db)
        worker = dict(self.db.execute("SELECT * FROM workers WHERE backend='kimi'").fetchone())
        self.db.execute("UPDATE stage_runs SET worker=? WHERE id=?",(worker["id"],job["run"]))
        code = """import json,os,sys,time
from game_loop_studio.usage import Execution
home,run,worker=sys.argv[1:]
track=Execution(home,{"run":int(run),"worker":json.loads(worker)},home)
track.update("模型已返回",state="COMPLETED",called=1,finished=time.time())
os._exit(19)
"""
        child = subprocess.run([sys.executable,"-c",code,str(self.home),str(job["run"]),json.dumps(worker)],
                               capture_output=True,timeout=20)
        self.assertEqual(child.returncode,19,child.stderr)
        scheduler.recover(self.db)
        scheduler.recover(self.db)
        self.assertIsNone(scheduler.claim(self.db,item_id=job["item"]["id"]))
        decisions = self.db.execute("SELECT question FROM decisions WHERE item=? AND resolved IS NULL",(job["item"]["id"],)).fetchall()
        self.assertEqual(len(decisions),1)
        self.assertIn(f"runs/{job['run']}",decisions[0][0])
        self.assertFalse(self.db.execute("SELECT 1 FROM resource_locks WHERE run=?",(job["run"],)).fetchone())

    def test_recovery_does_not_leave_other_runs_locked_on_malformed_item_metadata(self):
        first,second = scheduler.claim(self.db),scheduler.claim(self.db)
        self.db.execute("UPDATE work_items SET metadata='broken' WHERE id=?",(first["item"]["id"],))
        scheduler.recover(self.db)
        states = dict(self.db.execute("SELECT id,status FROM work_items"))
        self.assertEqual(states[first["item"]["id"]],"NEED_HUMAN")
        self.assertEqual(states[second["item"]["id"]],"QUEUED")
        self.assertFalse(self.db.execute("SELECT 1 FROM resource_locks").fetchone())

    def test_cancel_before_start_and_while_generating_review_material(self):
        early = scheduler.claim(self.db)
        item_control.control(self.db,early["item"]["id"],"cancel",notes="先停")
        state,result,_ = runner.execute(self.home,early)
        self.assertEqual(state,"CANCELLED")
        self.assertIn("先停",result["summary"])
        scheduler.finish(self.db,early,state,result,"")
        job = scheduler.claim(self.db)
        path = Path(job["item"]["path"]).parent/"interrupt_prep.py"
        path.write_text("import sys,time\nfrom pathlib import Path\n"
                        "folder=Path(sys.argv[sys.argv.index('--input')+1]).parent\n"
                        "(folder/'cancel.json').write_text('{}')\ntime.sleep(60)\n","utf-8")
        job["stage"] = {**job["stage"],"prepare_script":path.name}
        start = time.monotonic()
        self.assertEqual(runner.execute(self.home,job)[0],"CANCELLED")
        self.assertLess(time.monotonic()-start,20)
        self.assertFalse((self.home/"runs"/str(job["run"])/"output.log").exists())

    def test_kimi_cancellation_never_starts_a_continuation(self):
        folder = self.home/"fake-kimi"
        folder.mkdir()
        script = folder/"worker.py"
        script.write_text("from pathlib import Path\nimport time\nPath('cancel.json').write_text('{}')\ntime.sleep(60)","utf-8")
        track = Mock()
        with self.assertRaises(runner.Cancelled):
            kimi.run([sys.executable,str(script),"task"],folder,None,dict(os.environ),time.monotonic()+30,track)
        self.assertEqual(track.update.call_count,1)

    def test_progress_exception_reaps_an_already_launched_child(self):
        folder = self.home/"child"
        folder.mkdir()
        child = []
        launch = runner.subprocess.Popen
        def start(*args,**kwargs):
            proc = launch(*args,**kwargs)
            child.append(proc)
            return proc
        with patch.object(runner.subprocess,"Popen",side_effect=start),self.assertRaisesRegex(RuntimeError,"tracker"):
            runner.run_process([sys.executable,"-c","import time;time.sleep(60)"],None,folder,folder,None,
                               {"backend":"script"},Mock(update=Mock(side_effect=RuntimeError("tracker"))),
                               time.monotonic()+120,120)
        self.assertIsNotNone(child[0].poll())


class ContextTest(unittest.TestCase):
    def test_contract_evidence_and_human_answers_survive_compaction(self):
        ctx = {"id":3,"run_dir":"C:/work/runs/3","stage":"make","metadata":{"instruction":"制作地砖","acceptance":["蓝边细线"]},
               "stage_results":{"sketch":{"stage_name":"草图","worker":"A","verdict":"PASS","summary":"构图通过",
                                          "attachments":["sketch.png"],"metrics":{"score":19}}},
               "human_notes":{"question":"采用哪一版","notes":"采用第二版"},"group_rules":["保留画幅"],"studio_profile":{"style":"木刻"}}
        text = runner.handoff_brief(ctx)+runner.context_block(ctx)
        for fact in ("制作地砖","蓝边细线","构图通过","sketch.png","采用哪一版","采用第二版","保留画幅","木刻"):
            self.assertEqual(text.count(fact),1,fact)
        self.assertIn("19",text)
        ctx["previous_result"] = {**ctx["stage_results"]["sketch"],"metrics":{"score":61}}
        self.assertIn('"score":61',runner.context_block(ctx))
        ctx["human_notes"]["question"] = "Q"*1200
        ctx["prior_answers"] = [dict(id=2,**ctx["human_notes"])]
        handoff = runner.handoff_brief(ctx)
        self.assertIn("human_notes.question",handoff)
        self.assertEqual(handoff.count("采用第二版"),1)
        self.assertNotIn("Q"*241,handoff)
        ctx["old_evidence"] = "x"*15000
        block = runner.context_block(ctx)
        self.assertIn("制作地砖",block)
        self.assertIn("input.json",block)
        self.assertLess(len(block),2000)

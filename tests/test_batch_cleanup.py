"""移出本批、运行中冻结、完成后主动出交付报告。"""
import hashlib
import json
import time
import unittest
from pathlib import Path
from types import SimpleNamespace

from game_loop_studio import handoff, item_control, scheduler, store

from tests.test_delivery_access import GroupFixture


class RemoveTest(GroupFixture):
    def setUp(self):
        super().setUp()
        deliveries = [str(self.supplier/"demo_audio/DEMO-01"),str(self.supplier/"models/DEMO-02"),str(self.supplier/"models/DEMO-03")]
        self.pid,self.items = self.group(self.supplier,deliveries)

    def status(self, item):
        row = self.db.execute("SELECT status,metadata FROM work_items WHERE id=?",(item,)).fetchone()
        return row["status"],json.loads(row["metadata"]).get("removed")

    def finish_all_but(self, *keep):
        with store.transaction(self.db):
            for item in self.items:
                if item not in keep:
                    self.db.execute("UPDATE work_items SET status='DONE',stage='done' WHERE id=?",(item,))

    def test_removed_item_leaves_the_batch_and_the_final_report_goes_out(self):
        self.finish_all_but(self.items[2])
        self.assertIsNone(handoff.on_progress(self.db,self.home,self.pid))      # one still open: no final report
        with self.assertRaisesRegex(ValueError,"移出原因"):
            item_control.control(self.db,self.items[2],"remove")
        item_control.control(self.db,self.items[2],"remove",notes="与 BR-1 重复")
        status,removed = self.status(self.items[2])
        self.assertEqual((status,removed["reason"]),("FROZEN","与 BR-1 重复"))
        state = handoff.report_state(self.db,self.pid)
        self.assertEqual((state["total"],state["done"]),(2,2))
        report = (handoff.project_folder(self.db,self.home,self.pid)/"handoff.md").read_text("utf-8")
        self.assertIn("全部完成",report)
        self.assertIn("已移出本批",report)
        self.assertIn("与 BR-1 重复",report)
        self.assertTrue(self.db.execute("SELECT 1 FROM events WHERE kind='HANDOFF' AND message LIKE '已生成交付报告%'").fetchone())

    def test_a_pinned_item_still_gets_its_script_check(self):
        # Example: TASK13-01 pinned to Antigravity sat in 素材基础核验 until someone unpinned it.
        from game_loop_studio.ui import Window
        item = self.items[0]
        agy = self.db.execute("SELECT id FROM workers WHERE backend='agy'").fetchone()[0]
        item_control.control(self.db,item,"pin",worker=agy)
        stage = next(s for s in scheduler.project_flow(self.db,self.pid)["stages"] if s["kind"]=="script")
        self.assertIn("本地脚本",Window.candidates(SimpleNamespace(db=self.db),stage,agy))
        with store.transaction(self.db):
            self.db.execute("UPDATE work_items SET stage=?,status='QUEUED' WHERE id=?",
                            (stage["id"],item))
        job = scheduler.claim(self.db,item_id=item,worker_backend="script")
        self.assertIsNotNone(job)
        self.assertEqual(job["worker"]["backend"],"script")

    def test_a_running_item_is_removed_once_its_answer_is_in(self):
        job = scheduler.claim(self.db,item_id=self.items[0],worker_backend="codex")
        message = item_control.control(self.db,self.items[0],"remove",notes="重复")
        self.assertIn("本轮回件后移出本批",message)
        self.assertEqual(self.status(self.items[0]),("RUNNING",None))
        scheduler.finish(self.db,job,"COMPLETED",{"verdict":"NEED_HUMAN","summary":"请项目方定调"},"")
        status,removed = self.status(self.items[0])
        self.assertEqual(status,"FROZEN")
        self.assertEqual(removed["reason"],"重复")
        self.assertIsNone(self.db.execute("SELECT 1 FROM decisions WHERE item=? AND resolved IS NULL",(self.items[0],)).fetchone())
        self.assertIsNone(scheduler.claim(self.db,item_id=self.items[0],worker_backend="codex"))

    def test_a_running_item_can_be_frozen_after_its_run(self):
        job = scheduler.claim(self.db,item_id=self.items[1],worker_backend="agy")
        item_control.control(self.db,self.items[1],"freeze")
        scheduler.finish(self.db,job,"COMPLETED",{"verdict":"PASS","summary":"已交付"},"")
        self.assertEqual(self.status(self.items[1]),("FROZEN",None))

    def test_recovery_honours_removal_requested_during_an_interrupted_run(self):
        from game_loop_studio.item_import import import_items
        job = scheduler.claim(self.db,item_id=self.items[0],worker_backend="codex")
        item_control.control(self.db,self.items[0],"remove",notes="重复")
        row = {"id":job["item"]["external_id"],"title":"已同步的新标题","metadata":{"after_run":None}}
        import_items(self.db,self.pid,[row])
        scheduler.recover(self.db)
        self.assertEqual(self.status(self.items[0])[1]["reason"],"重复")
        import_items(self.db,self.pid,[row])
        self.assertEqual(self.status(self.items[0])[1]["reason"],"重复")
        self.assertIsNone(self.db.execute("SELECT 1 FROM resource_locks WHERE run=?",(job["run"],)).fetchone())
        self.assertIsNone(scheduler.claim(self.db,item_id=self.items[0]))

    def test_removal_is_refused_while_others_wait_on_it(self):
        with store.transaction(self.db):
            self.db.execute("INSERT INTO dependencies(item,prerequisite,milestone) VALUES(?,?,'DONE')",
                            (self.items[1],self.items[0]))
        with self.assertRaisesRegex(ValueError,"依赖它"):
            item_control.control(self.db,self.items[0],"remove",notes="重复")

    def test_retry_brings_a_removed_item_back(self):
        item_control.control(self.db,self.items[0],"remove",notes="误判")
        item_control.control(self.db,self.items[0],"retry")
        self.assertEqual(self.status(self.items[0]),("QUEUED",None))


class SignoffAndSharedFolderTest(GroupFixture):
    def setUp(self):
        super().setUp()
        self.folder = self.supplier/"demo_audio/DEMO-01"
        self.pid,self.items = self.group(self.supplier,[str(self.folder),str(self.folder)])
        outputs = [["sfx_a.wav","project-review/audio-direction.md","morning_report.md"],["batch/sfx_b.wav"]]
        with store.transaction(self.db):
            for item,out in zip(self.items,outputs):
                self.db.execute("UPDATE work_items SET metadata=json_set(metadata,'$.outputs',json(?)) WHERE id=?",
                                (json.dumps(out),item))

    def test_a_signoff_in_the_workbench_writes_the_listed_record(self):
        (self.folder/"sfx_a.wav").write_bytes(b"RIFF-sample")
        (self.folder/"morning_report.md").write_text("晨报","utf-8")
        job = scheduler.claim(self.db,item_id=self.items[0],worker_backend="codex")
        scheduler.finish(self.db,job,"COMPLETED",{"verdict":"NEED_HUMAN","summary":"请项目方试听定调",
                         "attachments":[str(self.folder/"sfx_a.wav"),str(self.folder/"morning_report.md")]},"")
        decision = self.db.execute("SELECT id FROM decisions WHERE item=? AND resolved IS NULL",(self.items[0],)).fetchone()[0]
        item_control.control(self.db,self.items[0],"accept",notes="签收 v2.0",decision_id=decision)
        record = self.folder/"project-review/audio-direction.md"
        text = record.read_text("utf-8")
        self.assertIn("签收 v2.0",text)
        self.assertIn("sfx_a.wav",text)
        self.assertIn(hashlib.sha256(b"RIFF-sample").hexdigest(),text)
        self.assertNotIn("morning_report.md",text)          # only the signed products, not the worker's notes
        self.assertFalse((self.folder/"morning_report.md").read_text("utf-8")!="晨报")

    def test_an_existing_record_is_never_overwritten(self):
        record = self.folder/"project-review/audio-direction.md"
        record.parent.mkdir(parents=True)
        record.write_text("项目方亲笔","utf-8")
        row = self.db.execute("SELECT * FROM work_items WHERE id=?",(self.items[0],)).fetchone()
        self.assertEqual(item_control.signoff_records(self.db,row,"签收","ok",[],time.time()),[])
        self.assertEqual(record.read_text("utf-8"),"项目方亲笔")

    def test_an_order_naming_only_the_review_folder_still_gets_its_record(self):
        # Example: "项目方在回交目录 project-review/ 确认方向后，由 TASK13-02 做其余各组" named no file, so the
        # person's 「同意」 left no record and the next item had nothing to read.
        with self.db:
            self.db.execute("""UPDATE work_items SET metadata=json_set(metadata,'$.outputs',json('["sfx_a.wav"]'),
                '$.instruction','先交一条定调，项目方在回交目录 project-review/ 确认方向后再做其余','$.source_task','DEMO-1')
                WHERE id=?""",(self.items[0],))
        (self.folder/"sfx_a.wav").write_bytes(b"RIFF-sample")
        row = self.db.execute("SELECT * FROM work_items WHERE id=?",(self.items[0],)).fetchone()
        written = item_control.signoff_records(self.db,row,"签收","同意",[str(self.folder/"sfx_a.wav")],time.time())
        record = self.folder/"project-review/DEMO-1-signoff.md"
        self.assertEqual(written,[str(record.resolve())])
        self.assertIn("同意",record.read_text("utf-8"))
        self.assertIn(hashlib.sha256(b"RIFF-sample").hexdigest(),record.read_text("utf-8"))
        # A record the project side already wrote there stops it.
        record.unlink()
        (self.folder/"project-review/mine.md").write_text("项目方亲笔","utf-8")
        self.assertEqual(item_control.signoff_records(self.db,row,"签收","同意",[],time.time()),[])

    def test_workers_are_told_about_the_other_items_in_their_folder(self):
        job = scheduler.claim(self.db,item_id=self.items[1],worker_backend="codex")
        shared = job["item"]["shared_delivery"]
        self.assertEqual([s["id"] for s in shared],["BR-1"])
        self.assertIn("project-review/audio-direction.md",shared[0]["outputs"])
        from game_loop_studio.runner import handoff_brief
        text = handoff_brief({**job["item"],"stage":"produce"})
        self.assertIn("不是本项白名单之外的多余文件",text)
        self.assertIn("BR-1",text)


class AcceptedFilesTest(GroupFixture):
    """TASK11-01 done, then TASK11-02 in the same folder archives its first samples into oneshots/ and edits a note."""
    def setUp(self):
        super().setUp()
        self.folder = self.supplier/"demo_audio/DEMO-01"
        self.pid,self.items = self.group(self.supplier,[str(self.folder),str(self.folder)])
        (self.folder/"sfx_a.wav").write_bytes(b"signed sample")
        (self.folder/"notes.md").write_text("v1","utf-8")
        with store.transaction(self.db):
            self.db.execute("UPDATE work_items SET metadata=json_set(metadata,'$.outputs',json(?)),status='DONE',stage='done' WHERE id=?",
                            (json.dumps(["sfx_a.wav","notes.md"]),self.items[0]))
            self.db.execute("INSERT INTO dependencies(item,prerequisite,milestone) VALUES(?,?,'DONE')",(self.items[1],self.items[0]))
            from game_loop_studio import delivery_access
            self.accepted = delivery_access.remember_accepted(self.db,self.items[0])

    def metadata(self, item):
        return json.loads(self.db.execute("SELECT metadata FROM work_items WHERE id=?",(item,)).fetchone()[0])

    def test_acceptance_is_remembered_and_changes_are_recorded(self):
        self.assertEqual(sorted(self.accepted),["notes.md","sfx_a.wav"])
        job = scheduler.claim(self.db,item_id=self.items[1],worker_backend="codex")
        (self.folder/"oneshots").mkdir()
        (self.folder/"sfx_a.wav").rename(self.folder/"oneshots/sfx_a.wav")
        (self.folder/"notes.md").write_text("v2 rewritten by the batch item","utf-8")
        scheduler.finish(self.db,job,"COMPLETED",{"verdict":"PASS","summary":"批量交付"},"")
        done = self.metadata(self.items[0])
        self.assertIn("oneshots/sfx_a.wav",done["outputs"])
        kinds = {c["file"]:c["kind"] for c in done["changed_after_acceptance"]}
        self.assertEqual(kinds,{"sfx_a.wav":"moved","notes.md":"changed"})
        report = handoff.markdown(handoff.build(self.db,self.home,self.pid))
        self.assertIn("验收后 `notes.md` 被改动",report)

    def test_a_shared_note_may_be_extended_but_not_rewritten(self):
        # Example: TASK13-02 asked a person whether it could add its sources to TASK13-01's rights.md, which its own
        # criteria require. Extending is the rule; only losing accepted lines is recorded as a change.
        (self.folder/"notes.md").write_text("v1\n\nTASK13-02 的音源：A、B\n","utf-8")
        job = scheduler.claim(self.db,item_id=self.items[1],worker_backend="codex")
        scheduler.finish(self.db,job,"COMPLETED",{"verdict":"PASS","summary":"续写了说明"},"")
        done = self.metadata(self.items[0])
        self.assertNotIn("changed_after_acceptance",done)
        self.assertTrue(self.db.execute("SELECT 1 FROM events WHERE kind='ACCEPTED_EXTENDED'").fetchone())
        (self.folder/"notes.md").write_text("全部重写","utf-8")
        with store.transaction(self.db):
            self.db.execute("UPDATE work_items SET stage=?,status='QUEUED' WHERE id=?",(job["stage"]["id"],self.items[1]))
        job = scheduler.claim(self.db,item_id=self.items[1],worker_backend="codex")
        scheduler.finish(self.db,job,"COMPLETED",{"verdict":"PASS","summary":"重写了说明"},"")
        self.assertEqual([c["kind"] for c in self.metadata(self.items[0])["changed_after_acceptance"]],["changed"])
        from game_loop_studio.runner import SHARED_RULE
        self.assertIn("续写",SHARED_RULE)

    def test_a_dependent_follows_files_moved_by_hand(self):
        from game_loop_studio import dependencies
        (self.folder/"oneshots").mkdir()
        (self.folder/"sfx_a.wav").rename(self.folder/"oneshots/sfx_a.wav")
        dependencies._moves_checked.clear()
        self.assertEqual(dependencies.dependency_wait(self.db,self.items[1]),"")
        self.assertIn("oneshots/sfx_a.wav",self.metadata(self.items[0])["outputs"])
        (self.folder/"oneshots/sfx_a.wav").rename(self.folder/"final.wav")
        self.assertEqual(dependencies.dependency_wait(self.db,self.items[1]),"")
        self.assertIn("final.wav",self.metadata(self.items[0])["outputs"])

    def test_preview_on_read_only_database_does_not_claim_the_move_check(self):
        from game_loop_studio import flows
        (self.folder/"sfx_a.wav").rename(self.folder/"moved.wav")
        self.db.execute("PRAGMA query_only=ON")
        try:
            items = self.db.execute("SELECT * FROM work_items WHERE project=?",(self.pid,)).fetchall()
            queue = scheduler.project_queue(self.db,self.pid,flows.project_flow(self.db,self.pid),items)
            self.assertIn("sfx_a.wav",queue[self.items[1]][3])
        finally:
            self.db.execute("PRAGMA query_only=OFF")
        self.assertIn("sfx_a.wav",self.metadata(self.items[0])["outputs"])
        self.assertIsNotNone(scheduler.claim(self.db,item_id=self.items[1],worker_backend="codex"))
        self.assertIn("moved.wav",self.metadata(self.items[0])["outputs"])

    def test_opening_the_queue_does_not_create_the_delivery_folder(self):
        from game_loop_studio import flows
        folder = self.folder/"new-batch"/"output"
        self.db.execute("UPDATE work_items SET metadata=json_set(metadata,'$.delivery',?) WHERE id=?",
                        (str(folder),self.items[1]))
        flow = flows.project_flow(self.db,self.pid)
        items = self.db.execute("SELECT * FROM work_items WHERE project=?",(self.pid,)).fetchall()
        queue = scheduler.project_queue(self.db,self.pid,flow,items)
        self.assertTrue(queue[self.items[1]][2],queue)
        self.assertFalse(folder.parent.exists())
        self.assertIsNotNone(scheduler.claim(self.db,item_id=self.items[1],worker_backend="codex"))
        self.assertTrue(folder.is_dir())

    def test_scalar_and_wildcard_outputs_are_signed_and_moved_notes_can_be_extended(self):
        from game_loop_studio import delivery_access
        item = self.items[0]
        def declare(value):
            self.db.execute("UPDATE work_items SET metadata=json_set(metadata,'$.outputs',json(?)) WHERE id=?",(json.dumps(value),item))
            return delivery_access.remember_accepted(self.db,item)
        self.assertEqual(set(declare("*.wav")),{"sfx_a.wav"})
        self.assertEqual(set(declare("notes.md")),{"notes.md"})
        dest = self.folder/"new.md"
        (self.folder/"notes.md").rename(dest)
        author = {"id":self.items[1],"external_id":"next"}
        delivery_access.check_accepted(self.db,self.pid,self.folder,author,time.time())
        self.assertEqual(self.metadata(item)["outputs"],"new.md")
        dest.write_text("v1\nv2","utf-8")
        delivery_access.check_accepted(self.db,self.pid,self.folder,author,time.time())
        self.assertIn("new.md",self.metadata(item)["accepted_files"])
        self.assertEqual([c["kind"] for c in self.metadata(item)["changed_after_acceptance"]],["moved"])

    def test_file_with_identical_bytes_is_not_claimed_as_another_files_move(self):
        from game_loop_studio import delivery_access
        item = self.items[0]
        (self.folder/"twin.wav").write_bytes((self.folder/"sfx_a.wav").read_bytes())
        self.db.execute("UPDATE work_items SET metadata=json_set(metadata,'$.outputs',json(?)) WHERE id=?",
                        (json.dumps(["sfx_a.wav","twin.wav"]),item))
        delivery_access.remember_accepted(self.db,item)
        (self.folder/"sfx_a.wav").unlink()
        delivery_access.check_accepted(self.db,self.pid,self.folder,{"id":self.items[1],"external_id":"next"},time.time())
        self.assertEqual(self.metadata(item)["changed_after_acceptance"][-1]["kind"],"deleted")
        self.assertEqual(self.metadata(item)["outputs"],["sfx_a.wav","twin.wav"])

    def test_ambiguous_move_keeps_the_fingerprint_until_the_destination_is_unique(self):
        from game_loop_studio import delivery_access
        item = self.items[0]
        original = self.folder/"sfx_a.wav"
        other = self.folder/"another.wav"
        other.write_bytes(original.read_bytes())
        original.rename(self.folder/"new.wav")
        author = {"id":self.items[1],"external_id":"next"}
        delivery_access.check_accepted(self.db,self.pid,self.folder,author,time.time())
        self.assertIn("sfx_a.wav",self.metadata(item)["accepted_files"])
        other.unlink()
        delivery_access.check_accepted(self.db,self.pid,self.folder,author,time.time())
        self.assertIn("new.wav",self.metadata(item)["outputs"])


class DuplicateBriefTest(GroupFixture):
    def brief(self, tasks):
        from game_loop_studio import briefs
        bid = briefs.create(self.db,self.pid,json.dumps({"tasks":tasks},ensure_ascii=False))
        return json.loads(self.db.execute("SELECT issues FROM briefs WHERE id=?",(bid,)).fetchone()[0])

    def setUp(self):
        super().setUp()
        self.folder = str(self.supplier/"demo_audio/DEMO-01")
        self.pid,_ = self.group(self.supplier,[self.folder])
        with store.transaction(self.db):
            self.db.execute("UPDATE work_items SET metadata=json_set(metadata,'$.outputs',json(?)) WHERE project=?",
                            (json.dumps(["sfx_slide_01.wav","morning_report.md"]),self.pid))

    def task(self, tid, outputs, folder=None):
        return {"id":tid,"title":"补充音效首样","acceptance":["按工单交付"],
                "metadata":{"delivery":folder or self.folder,"outputs":outputs}}

    def test_a_second_import_of_the_same_task_is_stopped(self):
        issues = self.brief([self.task("TASK12-01",["sfx_slide_01.wav","project-review/audio-signoff.md"])])
        errors = [i for i in issues if i["level"]=="error"]
        self.assertEqual(len(errors),1,issues)
        self.assertEqual(errors[0]["task"],"TASK12-01")
        self.assertIn("BR-1",errors[0]["message"])
        self.assertIn("sfx_slide_01.wav",errors[0]["message"])

    def test_same_id_updates_and_other_folders_pass(self):
        for tasks in ([self.task("BR-1",["sfx_slide_01.wav"])],
                      [self.task("TASK12-02",["sfx_slide_01.wav"],str(self.supplier/"demo_audio/DEMO-02"))],
                      [self.task("TASK12-03",["other.wav"])]):
            self.assertEqual([i for i in self.brief(tasks) if "很可能是同一件事" in i["message"]],[],tasks)

    def test_removed_items_do_not_count(self):
        item = self.db.execute("SELECT id FROM work_items WHERE project=?",(self.pid,)).fetchone()[0]
        item_control.control(self.db,item,"remove",notes="作废")
        issues = self.brief([self.task("TASK12-01",["sfx_slide_01.wav"])])
        self.assertEqual([i for i in issues if "很可能是同一件事" in i["message"]],[])


class SmallFixesTest(unittest.TestCase):
    def test_a_finished_group_does_not_read_as_dispatching(self):
        from game_loop_studio.ui import dispatch_status
        self.assertIn("派单中",dispatch_status(False,True,0)[0])
        label,_,mode = dispatch_status(False,True,0,idle=True)
        self.assertNotIn("派单中",label)
        self.assertIn("没有在调用模型",mode)

    def test_opening_again_after_an_update_asks_for_a_restart(self):
        import tempfile
        from game_loop_studio.tray import Instance
        with tempfile.TemporaryDirectory() as home:
            first,second = Instance(home),Instance(home)
            self.assertTrue(first.claim())
            self.assertFalse(second.claim())
            second.wake_other(restart=True)
            self.assertTrue(first.woken())
            self.assertTrue(first.restart_asked())
            second.wake_other()
            self.assertFalse(first.restart_asked())
            first.release()
            third = Instance(home)
            self.assertTrue(third.claim())
            third.release()

    def test_codex_never_sees_proxy_variables(self):
        import os
        from unittest import mock
        from game_loop_studio import runner
        with mock.patch.dict(os.environ,{"HTTP_PROXY":"http://127.0.0.1:7890","HTTPS_PROXY":"http://127.0.0.1:7890"}):
            self.assertFalse([k for k in runner.worker_environment("codex") if "PROXY" in k.upper()])
            self.assertIn("HTTP_PROXY",{k.upper() for k in runner.worker_environment("kimi")})

    def test_cancelled_sandbox_setup_is_named(self):
        from game_loop_studio import faults
        text = ("环境故障：PowerShell 无法启动。报错原文：Failed to create unified exec process: "
                "orchestrator_helper_launch_canceled: ShellExecuteExW failed to launch setup helper: 1223")
        self.assertEqual(faults.answer_environment_fault(text),faults.SANDBOX_SETUP)

    def test_code_stamp_tracks_the_program_files(self):
        from game_loop_studio.launcher import code_stamp
        self.assertIsInstance(code_stamp(),int)


class RestartAfterUpdateTest(unittest.TestCase):
    """「重启以加载新版本」 stops the dispatcher after its runs; the window must start it again. A Row-vs-tuple
    comparison kept it down for good (Example: the group sat offline from 11:26 until started by hand)."""

    @classmethod
    def setUpClass(cls):
        import os
        os.environ.setdefault("QT_QPA_PLATFORM","offscreen")
        from PySide6.QtWidgets import QApplication
        cls.app = QApplication.instance() or QApplication([])

    def test_window_starts_the_new_dispatcher_once_the_old_one_left(self):
        import tempfile
        from unittest import mock
        from game_loop_studio import packs,schema
        from game_loop_studio.daemon import put
        from game_loop_studio.ui import Window
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)/"studio"
            db = schema.init(home)
            pid = packs.demo(db,home)
            db.execute("UPDATE projects SET paused=0 WHERE id=?",(pid,))
            put(db,"daemon_stop","1")
            put(db,"restart_dispatcher","1")
            put(db,"daemon_seen",0)
            db.close()
            started = []
            with mock.patch.object(Window,"start_dispatcher",lambda self,project,**kw:started.append(project)):
                w = Window(home)
                try:
                    w.timer.stop()
                    w.watch_code()
                    self.assertEqual(started,[None])
                    flag = w.db.execute("SELECT value FROM settings WHERE key='restart_dispatcher'").fetchone()[0]
                    self.assertEqual(flag,"0")
                finally:
                    w.force_close = True
                    w.close()

    def test_restarting_window_ends_tick_and_leaves_current_dispatcher_running(self):
        import tempfile
        from types import SimpleNamespace
        from unittest import mock
        from game_loop_studio import schema,store
        from game_loop_studio.launcher import code_stamp
        from game_loop_studio.ui import Window

        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)/"studio"
            w = Window(home)
            w.timer.stop()
            w.instance = SimpleNamespace(woken=lambda:True,restart_asked=lambda:True,release=lambda:None)
            w.error = self.fail
            with schema.init(home) as setup:
                store.put(setup,"daemon_seen",time.time())
                store.put(setup,"daemon_stop","0")
                store.put(setup,"daemon_code",str(code_stamp()))
                with mock.patch("PySide6.QtCore.QProcess.startDetached",return_value=(True,123)):
                    w.tick()
                self.assertTrue(w.restarting)
                self.assertEqual(store.get_setting(setup,"daemon_stop"),"0")
                self.assertNotEqual(store.get_setting(setup,"restart_dispatcher"),"1")
            setup.close()


if __name__ == "__main__":
    unittest.main()

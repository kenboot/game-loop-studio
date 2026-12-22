import json
import os
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from threading import Event
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM","offscreen")

from game_loop_studio import accounts,briefs,item_import,packs,projects,scheduler,schema,store


class OwnershipTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.db = schema.init(self.home)
        self.addCleanup(self.db.close)
        self.wid = self.db.execute("SELECT id FROM workers WHERE backend='codex'").fetchone()[0]
        self.db.execute("UPDATE workers SET role='PRIMARY',capacity=3 WHERE id=?",(self.wid,))

    def test_planner_deleted_then_new_group_plans_before_old_reply(self):
        packs.demo(self.db,self.home)
        pid,_ = projects.create_group(self.db,self.home,"演练","封面")
        bid = briefs.create(self.db,pid,"绘制港口封面")
        started,release = Event(),Event()
        def execute(home,job):
            title = "旁白录制"
            if job["item"]["external_id"]==f"BRIEF-{bid}":
                title = "港口封面"
                started.set()
                self.assertTrue(release.wait(20))
            return "COMPLETED",{"verdict":"PASS","summary":title,"notes_for_context":json.dumps([{"title":title}])},"log"
        with patch("game_loop_studio.runner.execute",side_effect=execute), ThreadPoolExecutor(max_workers=1) as pool:
            old = pool.submit(briefs.plan_with_agent,self.home,bid,self.wid)
            try:
                self.assertTrue(started.wait(10))
                self.assertEqual(projects.group_footprint(self.db,pid)["planning"],1)
                with self.assertRaisesRegex(ValueError,"正在规划"):
                    projects.delete_group(self.db,self.home,pid)
                backup = projects.delete_group(self.db,self.home,pid,cancel_planning=True)
                self.assertTrue(backup.is_file())
                new_pid,_ = projects.create_group(self.db,self.home,"演练","声音")
                new = briefs.create(self.db,new_pid,"录制女声旁白")
                self.assertNotEqual(bid,new)
                self.assertTrue(briefs.plan_with_agent(self.home,new,self.wid)[0])
                before = dict(briefs.load(self.db,new))
            finally:
                release.set()
            self.assertFalse(old.result()[0])
        self.assertEqual(dict(briefs.load(self.db,new)),before)
        self.assertNotIn("港口",before["raw"])
        self.assertEqual(before["request"],"录制女声旁白")
        self.assertEqual([r[0] for r in self.db.execute("SELECT state FROM executions ORDER BY id")],["CANCELLED","COMPLETED"])

    def test_late_planner_cannot_close_a_new_attempt_on_the_same_brief(self):
        pid = packs.demo(self.db,self.home)
        bid = briefs.create(self.db,pid,"原始草稿")
        def supersede(home,job):
            with closing(store.connect(home)) as db:
                db.execute("UPDATE briefs SET planning_execution=10000 WHERE id=?",(bid,))
            return "COMPLETED",{"verdict":"PASS","notes_for_context":'[{"title":"旧回件"}]'},"log"
        with patch("game_loop_studio.runner.execute",side_effect=supersede):
            self.assertFalse(briefs.plan_with_agent(self.home,bid,self.wid)[0])
        row = briefs.load(self.db,bid)
        self.assertEqual((row["status"],row["raw"],row["planning_execution"]),("PLANNING","原始草稿",10000))

    def test_legacy_planning_ids_and_current_limits_survive_upgrade(self):
        pid = packs.demo(self.db,self.home)
        bid = briefs.create(self.db,pid,"原草稿")
        self.db.execute("UPDATE briefs SET status='PLANNING' WHERE id=?",(bid,))
        self.db.execute("ALTER TABLE briefs DROP COLUMN planning_execution")
        for col in ("claimed_account","claimed_label","claimed_pool"):
            self.db.execute("ALTER TABLE stage_runs DROP COLUMN "+col)
        self.db.execute("DROP TABLE account_blocks")
        self.db.execute("DELETE FROM settings WHERE key IN ('last_brief_id','account_blocks_v1')")
        self.db.execute("UPDATE workers SET auth_error=1 WHERE id=?",(self.wid,))
        (self.home/"planning"/"42").mkdir(parents=True)
        with closing(schema.init(self.home)) as upgraded:
            self.assertEqual(briefs.load(upgraded,bid)["status"],"DRAFT")
            self.assertGreater(briefs.create(upgraded,pid,"新草稿"),42)
            aid = accounts.create(upgraded,self.home,"codex","oauth","新账号")
            accounts.assign(upgraded,self.wid,aid)
            accounts.assign(upgraded,self.wid,None)
            self.assertEqual(upgraded.execute("SELECT auth_error FROM workers WHERE id=?",(self.wid,)).fetchone()[0],1)

    def test_late_quota_and_auth_stay_with_the_claimed_account_and_pool(self):
        pid,_ = projects.create_group(self.db,self.home,"演练","音效",("template","audio_production"))
        item_import.import_items(self.db,pid,[{"id":f"S{n}","title":"试听","acceptance":["按工单交付"],"stage":"mix_review"} for n in range(3)])
        items = [r[0] for r in self.db.execute("SELECT id FROM work_items WHERE project=? ORDER BY id",(pid,))]
        first = accounts.create(self.db,self.home,"codex","oauth","账号A")
        second = accounts.create(self.db,self.home,"codex","oauth","账号B")
        self.db.execute("UPDATE workers SET quota_group='配音',cooldown_scope='GROUP' WHERE id=?",(self.wid,))
        accounts.assign(self.db,self.wid,first)
        peer = self.db.execute("""INSERT INTO workers(name,backend,role,priority,capacity,tags,quota_group)
                               VALUES('同池工人','codex','DISABLED',100,1,'[]','配音')""").lastrowid
        accounts.assign(self.db,peer,first)
        jobs = [scheduler.claim(self.db,item_id=i,worker_backend="codex") for i in items]
        scheduler.finish(self.db,jobs[0],"RATE_LIMITED",{"summary":"resets in 20m"},"")
        accounts.assign(self.db,self.wid,second)
        now = time.time()
        scheduler.finish(self.db,jobs[1],"RATE_LIMITED",{"summary":"resets in 5h"},"",now)
        scheduler.finish(self.db,jobs[2],"AUTH_ERROR",{"summary":"401 unauthorized"},"",now)
        states = {r["id"]:(r["cooldown"],r["auth_error"]) for r in self.db.execute("SELECT * FROM workers")}
        self.assertEqual(states[self.wid],(0,0))
        self.assertEqual(states[peer],(now+5*3600,1))
        rerun = scheduler.claim(self.db,item_id=items[0],worker_backend="codex")
        self.assertEqual(rerun["worker"]["account"],second)
        original = self.db.execute("SELECT claimed_account,claimed_label,claimed_pool FROM stage_runs WHERE id=?",(jobs[1]["run"],)).fetchone()
        self.assertEqual(tuple(original),(first,"账号A（账号登录）","group:配音"))
        self.assertIn("账号A",self.db.execute("SELECT message FROM events WHERE kind='RATE_LIMITED' ORDER BY id DESC LIMIT 1").fetchone()[0])
        accounts.assign(self.db,self.wid,first)
        self.assertIsNone(scheduler.claim(self.db,item_id=items[1],worker_backend="codex"))

    def test_confirmation_only_includes_same_question_and_available_evidence(self):
        from PySide6.QtWidgets import QApplication
        from game_loop_studio.ui import Window
        app = QApplication.instance() or QApplication([])
        window = Window(self.home)
        self.addCleanup(lambda:(setattr(window,"force_close",True),window.close()))
        pid,_ = projects.create_group(self.db,self.home,"演练","混音",("template","audio_production"))
        item_import.import_items(self.db,pid,[{"id":f"S{n}","title":"提示音","acceptance":["按工单交付"],"stage":"mix_review"} for n in range(1,6)])
        items = [r[0] for r in self.db.execute("SELECT id FROM work_items WHERE project=? ORDER BY id",(pid,))]
        for n,item in enumerate(items,1):
            question = "是否采用 −14 LUFS？" if n!=2 else "缺少 WAV，请补交"
            wav = self.home/f"S{n}.wav"
            if n not in (2,4):
                wav.write_bytes(b"audio fixture")
            job = scheduler.claim(self.db,item_id=item,worker_backend="codex")
            scheduler.finish(self.db,job,"COMPLETED",{"verdict":"NEED_HUMAN","summary":question,
                "feedback":question,"attachments":[str(wav)]},"")
        window.project_list(pid)
        window.tabs.setCurrentIndex(1)
        window.select_row(window.queue,items[0])
        def review(parent,title,label,context,**kwargs):
            self.assertIn("缺少 WAV",context)
            self.assertIn("S4.wav（找不到）",context)
            self.assertIn("保持待决定，单独处理",context)
            self.assertIn("勾选后采用本次判断",context)
            self.assertIn("另外 2 项",kwargs["options"][1][0])
            (self.home/"S5.wav").unlink()  # Material disappears after the preview.
            return "采用 −14 LUFS",True,[False,True]
        with patch("game_loop_studio.ui.note_dialog",side_effect=review), patch("game_loop_studio.ui.QMessageBox.warning") as warning:
            window.item_action("accept",True)
            self.assertIn("S5",warning.call_args.args[2])
        pending = [r[0] for r in self.db.execute("""SELECT i.external_id FROM work_items i JOIN decisions d
                   ON d.item=i.id WHERE i.project=? AND d.resolved IS NULL ORDER BY i.id""",(pid,))]
        self.assertEqual(pending,["S2","S4","S5"])
        self.assertEqual([r[0] for r in self.db.execute("SELECT external_id FROM work_items WHERE project=? AND stage='listen_signoff' ORDER BY id",(pid,))],["S1","S3"])

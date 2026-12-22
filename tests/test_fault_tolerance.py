"""Faults that are not the work's go back to the queue by themselves instead of becoming decisions, and the dispatcher
keeps running whatever breaks inside it."""
import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM","offscreen")

from game_loop_studio import daemon,faults,flows,item_control,item_import,packs,probe,projects,scheduler,schema,store

ROOT = Path(__file__).resolve().parents[1]


class ClassifyTest(unittest.TestCase):
    def test_one_extra_rework_round_needs_a_maker_or_review_evidence(self):
        from game_loop_studio.run_outcome import Rework, rework_action
        context = dict(used_extra=False,alternative=None,maker={"kind":"agent"},
                       stage={"kind":"agent","required_capabilities":["review"]},
                       result={"review_evidence":["实测文件"],"feedback":"修正尾音"},previous_verdict="PASS")
        for count,target,changes,expected in [
            (1,None,{},Rework.MISSING_ROUTE),(2,"make",{},Rework.RETURN),
            (3,"make",{"alternative":{"id":2}},Rework.SWITCH_MAKER),
            (3,"make",{},Rework.DIRECTED_REVISION),(3,"make",{"previous_verdict":None},Rework.ASK),
            (3,"make",{"used_extra":True,"alternative":{"id":2}},Rework.ASK),
        ]:
            with self.subTest(count=count,changes=changes):
                self.assertIs(rework_action(count,2,target,**(context|changes)),expected)

    def test_receipts_choose_an_action_without_changing_state(self):
        from game_loop_studio.run_outcome import Action, classify
        internal = {"worker":1,"status":"FAILED","summary":faults.INTERNAL_PREFIX+"写入失败"}
        failed = {"worker":1,"status":"FAILED","summary":"工人退出"}
        denied = {"worker":1,"status":"TOOL_DENIED","summary":"工具受限"}
        cases = [
            ("RATE_LIMITED",{"summary":"429","verdict":"PASS"},[],Action.BLOCK_ACCOUNT,None),
            ("COMPLETED",{"summary":"需要调整","verdict":"REWORK"},[],Action.REWORK,"REWORK"),
            ("COMPLETED",{"summary":"环境故障：does not support audio input","verdict":"BLOCKED"},[],
             Action.CAPABILITY_GAP,"BLOCKED"),
            ("FAILED",{"summary":"empty conversation id"},[failed],Action.REST_LAUNCH,None),
            ("FAILED",internal,[internal,internal],Action.ESCALATE_INTERNAL,None),
            ("FAILED",internal,[failed,internal],Action.RETRY_INTERNAL,None),
            ("TIMEOUT",{"summary":"超时"},[internal],Action.RETRY_WORK,None),
            ("TIMEOUT",{"summary":"超时"},[failed],Action.FAIL_OVER,None),
            ("TOOL_DENIED",denied,[],Action.RETRY_TOOL,None),
            ("TOOL_DENIED",denied,[denied],Action.REST_TOOL,None),
        ]
        for status,result,prior,action,verdict in cases:
            with self.subTest(status=status,action=action):
                outcome = classify(status,result,"agent",worker=1,previous=prior)
                self.assertEqual((outcome.action,outcome.verdict),(action,verdict))

    def test_environment_signatures_from_real_runs(self):
        for text in ('{"event":"result","result":{"status":"ERROR","error":"failed to start conversation: backend returned an empty conversation id"}}',
                     "WARNING: failed to clean up stale arg0 temp dirs: 拒绝访问。 (os error 5)",
                     "[WinError 206] 文件名或扩展名太长。",
                     "Antigravity 已结束会话，未返回交付结果。请查看本轮工具日志和权限提示。"):
            self.assertTrue(faults.environment_fault(text),text)

    def test_work_failures_stay_work_failures(self):
        for text in ("执行超过 1800 秒，已停止进程","交付数据未通过独立复测","",None,
                     faults.INTERNAL_PREFIX+"os error 5"):
            self.assertFalse(faults.environment_fault(text),text)

    def test_worker_error_prefixes(self):
        self.assertTrue(faults.is_environment_error("环境故障：服务未能建立会话"))
        self.assertTrue(faults.is_environment_error("Codex 命令进程未启动：registered Core launch requires an installed app"))
        self.assertFalse(faults.is_environment_error("RESOURCE_EXHAUSTED (code 429)"))
        self.assertFalse(faults.is_environment_error(None))

    def test_crash_log_reports_a_repeating_error_once(self):
        with tempfile.TemporaryDirectory() as home:
            log = faults.CrashLog(home)
            self.assertTrue(log.write("派单",RuntimeError("boom")).is_file())
            self.assertIsNone(log.write("派单",RuntimeError("boom")))
            self.assertIsNotNone(log.write("派单",RuntimeError("other")))


class GroupCase(unittest.TestCase):
    def setUp(self):
        (ROOT/".test-runs").mkdir(exist_ok=True)
        tmp = tempfile.TemporaryDirectory(dir=ROOT/".test-runs")
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)/"studio"
        self.db = schema.init(self.home)
        self.addCleanup(self.db.close)
        packs.demo(self.db,self.home)
        self.pid,_ = projects.create_group(self.db,self.home,"纸上花园","音频制作",("template","audio_production"))
        item_import.import_items(self.db,self.pid,[{"id":"TASK3-02","title":"制作私船帆风循环","acceptance":["按工单交付"]}])
        with store.transaction(self.db):
            self.db.execute("UPDATE workers SET role='PRIMARY',cooldown=0 WHERE backend IN ('agy','codex')")
            self.db.execute("""UPDATE workers SET tags='["produce","review"]' WHERE backend IN ('agy','codex')""")
        self.item = self.db.execute("SELECT id FROM work_items WHERE project=?",(self.pid,)).fetchone()[0]

    def claim(self, backend, now=None):
        return scheduler.claim(self.db,item_id=self.item,worker_backend=backend,now=now)

    def open_decisions(self):
        return self.db.execute("SELECT reason FROM decisions WHERE item=? AND resolved IS NULL",(self.item,)).fetchall()


class EnvironmentFaultTest(GroupCase):
    EMPTY = '{"result":{"status":"ERROR","error":"failed to start conversation: backend returned an empty conversation id"}}'

    def test_late_duplicate_cannot_affect_the_current_attempt(self):
        first = self.claim("agy")
        scheduler.finish(self.db,first,"FAILED",{"summary":faults.INTERNAL_PREFIX+"写入失败","verdict":"PASS"},"")
        saved = self.db.execute("SELECT verdict,result FROM stage_runs WHERE id=?",(first["run"],)).fetchone()
        self.assertIsNone(saved["verdict"])
        self.assertNotIn("verdict",json.loads(saved["result"]))
        second = self.claim("agy")
        def snapshot():
            return [list(map(tuple,self.db.execute("SELECT * FROM "+table))) for table in
                    ("stage_runs","work_items","resource_locks","decisions","workers","events")]
        active = snapshot()
        scheduler.finish(self.db,first,"COMPLETED",{},"bad late receipt")
        scheduler.finish(self.db,first,"RATE_LIMITED",{"summary":"429"},"late quota")
        self.assertEqual(snapshot(),active)
        scheduler.finish(self.db,second,"TIMEOUT",{"summary":"实际任务超时"},"")
        self.assertEqual(self.db.execute("SELECT count(*) FROM decisions WHERE item=?",(self.item,)).fetchone()[0],0)

    def test_broken_session_requeues_instead_of_asking_a_person(self):
        now = time.time()
        for backend in ("agy","codex"):        # two in a row, every capable worker tried
            job = self.claim(backend,now)
            self.assertIsNotNone(job,backend)
            scheduler.finish(self.db,job,"FAILED",{"summary":self.EMPTY},"",now=now)
            run = self.db.execute("SELECT status,summary FROM stage_runs WHERE id=?",(job["run"],)).fetchone()
            self.assertEqual(run["status"],"LAUNCH_ERROR")
            self.assertTrue(run["summary"].startswith("服务未能建立会话"))
        self.assertEqual(self.open_decisions(),[])
        self.assertEqual(self.db.execute("SELECT status FROM work_items WHERE id=?",(self.item,)).fetchone()[0],"QUEUED")
        for w in self.db.execute("SELECT cooldown,error FROM workers WHERE backend IN ('agy','codex')"):
            self.assertGreater(w["cooldown"],now)
            self.assertTrue(faults.is_environment_error(w["error"]),w["error"])

    def test_a_real_answer_clears_the_environment_fault(self):
        now = time.time()
        job = self.claim("agy",now)
        scheduler.finish(self.db,job,"FAILED",{"summary":self.EMPTY},"",now=now)
        later = now+scheduler.LAUNCH_REST+1
        trial = self.claim("agy",later)
        scheduler.finish(self.db,trial,"COMPLETED",{"verdict":"PASS","summary":"已交付"},"",now=later)
        self.assertEqual(self.db.execute("SELECT error FROM workers WHERE backend='agy'").fetchone()[0],"")

    def test_passing_tool_test_ends_the_rest(self):
        job = self.claim("agy")
        scheduler.finish(self.db,job,"FAILED",{"summary":self.EMPTY},"")
        worker = self.db.execute("SELECT id,error FROM workers WHERE backend='agy'").fetchone()
        with store.transaction(self.db):
            self.assertFalse(probe.restore(self.db,worker["id"],"另一条错误"))
            self.assertTrue(probe.restore(self.db,worker["id"],worker["error"]))
        row = self.db.execute("SELECT cooldown,error FROM workers WHERE id=?",(worker["id"],)).fetchone()
        self.assertEqual((row["cooldown"],row["error"]),(0,""))


class InternalFaultTest(GroupCase):
    def test_repeating_internal_error_becomes_a_decision_only_at_the_limit(self):
        for attempt in range(1,faults.INTERNAL_LIMIT+1):
            job = self.claim("agy")
            self.assertIsNotNone(job,attempt)
            scheduler.finish(self.db,job,"FAILED",{"summary":faults.INTERNAL_PREFIX+"KeyError('x')"},"")
            if attempt<faults.INTERNAL_LIMIT:
                self.assertEqual(self.open_decisions(),[],attempt)
        self.assertEqual([r[0] for r in self.open_decisions()],["EXEC_ERROR"])

    def test_interruption_after_a_failure_is_requeued(self):
        first = self.claim("agy")
        scheduler.finish(self.db,first,"FAILED",{"summary":"工人没做完"},"")
        self.claim("codex")                         # left RUNNING: the dispatcher died
        scheduler.recover(self.db)
        self.assertEqual(self.open_decisions(),[])
        self.assertEqual(self.db.execute("SELECT status FROM work_items WHERE id=?",(self.item,)).fetchone()[0],"QUEUED")

    def test_repeated_interruptions_reach_a_person(self):
        for _ in range(faults.INTERNAL_LIMIT):
            self.assertIsNotNone(self.claim("agy"))
            scheduler.recover(self.db)
        self.assertEqual([r[0] for r in self.open_decisions()],["EXEC_ERROR"])


class EnvironmentAnswerTest(GroupCase):
    """A worker that answered, but only to say its environment stopped it, is not asking a person anything."""

    def test_recognises_real_answers(self):
        for summary,feedback in (("环境故障：PowerShell 被执行策略拦截",""),
                                 ("执行策略拦截了 PowerShell 和 cmd 读取 input.json。请主美按本轮人工处理意见裁定。",""),
                                 ("两次尝试读取，均在 PowerShell 启动前被运行策略拒绝。",""),
                                 ("命令行在启动 PowerShell 和 cmd 时均失败，报错为“registered Core launch requires an installed app”",""),
                                 ("Godot 实机截图未生成","请检查桌面图形会话和本次 Godot 日志。")):
            self.assertTrue(faults.answer_environment_fault(summary,feedback),summary)
        self.assertEqual(faults.answer_environment_fault("环境故障：Blender 异常退出 3221225506"),"Blender 异常退出 3221225506")
        for summary in ("请项目方确认权利主体全称与联系邮箱","交付目录不存在，请提供上一版成品目录"):
            self.assertFalse(faults.answer_environment_fault(summary),summary)

    def test_every_agent_is_told_how_to_report_it(self):
        from game_loop_studio.runner import handoff_brief
        self.assertIn(faults.ANSWER_PREFIX,handoff_brief({"stage":"produce"}))

    def test_agent_answer_goes_to_another_worker_and_reaches_a_person_only_when_it_persists(self):
        answer = {"verdict":"BLOCKED","summary":"环境故障：PowerShell 被执行策略拦截","feedback":""}
        now = time.time()
        for attempt in range(1,faults.ANSWER_LIMIT+1):
            with store.transaction(self.db):
                self.db.execute("UPDATE workers SET cooldown=0")
            job = self.claim("agy" if attempt%2 else "codex",now)
            self.assertIsNotNone(job,attempt)
            scheduler.finish(self.db,job,"COMPLETED",answer,"",now=now)
            if attempt<faults.ANSWER_LIMIT:
                self.assertEqual(self.open_decisions(),[],attempt)
                worker = self.db.execute("SELECT cooldown,error FROM workers WHERE id=?",(job["worker"]["id"],)).fetchone()
                self.assertGreater(worker["cooldown"],now)
                self.assertTrue(faults.is_environment_error(worker["error"]))
        self.assertEqual([r[0] for r in self.open_decisions()],["STAGE_BLOCKED"])
        question = self.db.execute("SELECT question FROM decisions WHERE item=?",(self.item,)).fetchone()[0]
        self.assertIn("运行环境",question)

    def test_ordinary_blocked_answer_still_asks(self):
        job = self.claim("agy")
        scheduler.finish(self.db,job,"COMPLETED",{"verdict":"BLOCKED","summary":"工单缺少授权主体信息","feedback":""},"")
        self.assertEqual([r[0] for r in self.open_decisions()],["STAGE_BLOCKED"])


class ScriptEnvironmentTest(unittest.TestCase):
    def setUp(self):
        (ROOT/".test-runs").mkdir(exist_ok=True)
        tmp = tempfile.TemporaryDirectory(dir=ROOT/".test-runs")
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)/"studio"
        self.db = schema.init(self.home)
        self.addCleanup(self.db.close)
        self.pid = packs.demo(self.db,self.home)
        store.set_paused(self.db,self.pid,False)
        self.item = self.db.execute("SELECT id FROM work_items WHERE external_id='DEMO-01'").fetchone()[0]

    def test_local_tool_failure_waits_and_retries_by_itself(self):
        now = time.time()
        job = scheduler.claim(self.db,item_id=self.item,now=now)
        self.assertEqual(job["stage"]["kind"],"script")
        scheduler.finish(self.db,job,"COMPLETED",{"verdict":"BLOCKED","summary":"环境故障：Blender 异常退出","feedback":"3221225506"},"",now=now)
        self.assertFalse(self.db.execute("SELECT 1 FROM decisions WHERE item=?",(self.item,)).fetchone())
        claimed = []
        while (other:=scheduler.claim(self.db,now=now+1)):
            claimed.append(other["item"]["id"])
        self.assertNotIn(self.item,claimed)                  # held back from automatic dispatch
        flow = flows.project_flow(self.db,self.pid)
        items = self.db.execute("SELECT * FROM work_items WHERE project=?",(self.pid,)).fetchall()
        self.assertIn("自动重试",scheduler.project_queue(self.db,self.pid,flow,items,now=now+1)[self.item][3])
        retry = scheduler.claim(self.db,now=now+scheduler.ENVIRONMENT_RETRY+1)
        self.assertEqual(retry["item"]["id"],self.item)
        scheduler.finish(self.db,retry,"COMPLETED",{"verdict":"PASS","summary":"已生成"},"",now=now+scheduler.ENVIRONMENT_RETRY+2)
        self.assertFalse(self.db.execute("SELECT 1 FROM item_holds WHERE item=?",(self.item,)).fetchone())

    def test_running_it_directly_ignores_the_wait(self):
        now = time.time()
        job = scheduler.claim(self.db,item_id=self.item,now=now)
        scheduler.finish(self.db,job,"COMPLETED",{"verdict":"BLOCKED","summary":"环境故障：没有图形会话","feedback":""},"",now=now)
        self.assertIsNotNone(scheduler.claim(self.db,item_id=self.item,now=now+1))


class ReadinessTest(GroupCase):
    """A stage starts only when what it needs is in place; each wait clears by itself and none is a decision."""

    def setUp(self):
        super().setUp()
        self.folder = self.home.parent/"files"
        self.folder.mkdir()

    def stage(self, sid):
        return flows.project_flow(self.db,self.pid)["stages"][[s["id"] for s in flows.project_flow(self.db,self.pid)["stages"]].index(sid)]

    def test_required_work_order_fields(self):
        from game_loop_studio import inputs
        stage = {**self.stage("asset_produce"),"requires":["delivery","audio.duration"]}
        reason = inputs.waiting({"metadata":{"audio":{}}},stage,flows.project_flow(self.db,self.pid))
        self.assertTrue(reason.startswith(inputs.REQUIRED_PREFIX),reason)
        self.assertIn("metadata.delivery",reason)
        self.assertIn("metadata.audio.duration",reason)
        ready = {"delivery":str(self.folder/"out"),"audio":{"duration":3}}
        self.assertEqual(inputs.waiting({"metadata":ready},stage,flows.project_flow(self.db,self.pid)),"")
        from game_loop_studio.workflow import validate
        with self.assertRaisesRegex(ValueError,"requires"):
            validate("schema_version: 1\nid: x\nname: x\nentry: a\nstages:\n  - {id: a, name: A, kind: agent, prompt_file: p.md, "
                     "requires: [\"bad key\"], transitions: {PASS: done}}\n  - {id: done, name: D, kind: terminal}\n",self.folder)

    def test_unwritable_delivery_folder_waits(self):
        from game_loop_studio import inputs
        blocker = self.folder/"a-file"
        blocker.write_text("x")
        reason = inputs.waiting({"metadata":{"delivery":str(blocker/"TASK3-02")}},self.stage("asset_produce"),
                                flows.project_flow(self.db,self.pid))
        self.assertTrue(reason.startswith(inputs.UNWRITABLE_PREFIX),reason)

    def test_worker_reporting_missing_input_waits_for_it(self):
        from game_loop_studio import inputs
        package = self.folder/"SAMPLE"
        job = self.claim("agy")
        question = f"输入包缺失，无法开展制作：期望路径 {package.as_posix()}/ 目录不存在，请项目方补充随包输入。"
        scheduler.finish(self.db,job,"COMPLETED",{"verdict":"NEED_HUMAN","summary":"输入包缺失","feedback":question},"")
        self.assertEqual(self.open_decisions(),[])
        meta = json.loads(self.db.execute("SELECT metadata FROM work_items WHERE id=?",(self.item,)).fetchone()[0])
        self.assertEqual([Path(p) for p in meta[inputs.AWAITED]],[package])
        with store.transaction(self.db):
            self.db.execute("UPDATE workers SET cooldown=0")
        self.assertIsNone(self.claim(None))
        package.mkdir()
        self.assertIsNotNone(self.claim(None))

    def test_question_about_existing_or_own_paths_still_asks(self):
        from game_loop_studio import inputs
        here = self.folder.as_posix()
        meta = {"delivery":(self.folder/"TASK3-02").as_posix()}
        self.assertEqual(inputs.missing_in_text(f"已找到 {here}/ 但内容不全",meta),[])
        # Example: a folder quoted in Markdown backticks was read as ".../`", never existed, and the item waited forever.
        self.assertEqual(inputs.missing_in_text(f"缺件位置为 `{here}/`。另见 `{here}/` 中",meta),[])
        self.assertEqual(inputs.missing_in_text(f"需要 `{here}/gull_takeoff_src.wav` 才能开工",meta),[f"{here}/gull_takeoff_src.wav"])
        self.assertEqual(inputs.missing_in_text(f"交付目录 {here}/TASK3-02/out.wav 还没有",meta),[])
        self.assertEqual(inputs.missing_in_text(f"运行目录 {self.home.as_posix()}/runs/598 不存在",meta,ignore=(self.home,)),[])
        job = self.claim("agy")
        scheduler.finish(self.db,job,"COMPLETED",{"verdict":"NEED_HUMAN","summary":"请确认授权主体全称","feedback":""},"")
        self.assertEqual([r[0] for r in self.open_decisions()],["WORKER_QUESTION"])


class DeliveryContractTest(GroupCase):
    """A producing item others depend on is only finished when it left files."""

    def setUp(self):
        super().setUp()
        self.delivery = self.home.parent/"TASK3-01"
        item_import.import_items(self.db,self.pid,[
            {"id":"TASK3-01","title":"首样定调","acceptance":["交付"],"metadata":{"delivery":str(self.delivery)}},
            {"id":"TASK3-03","title":"批量制作","acceptance":["交付"],"depends_on":[["TASK3-01","DONE"]]},
            {"id":"TASK3-04","title":"批量制作二","acceptance":["交付"],"depends_on":[["TASK3-01","DONE"]]}])
        ids = dict(self.db.execute("SELECT external_id,id FROM work_items WHERE project=?",(self.pid,)))
        self.upstream,self.downstream = ids["TASK3-01"],[ids["TASK3-03"],ids["TASK3-04"]]

    def test_fileless_upstream_holds_downstream_as_one_action(self):
        from game_loop_studio import diagnosis
        from game_loop_studio.dependencies import NO_FILES,dependency_wait
        with store.transaction(self.db):
            self.db.execute("UPDATE work_items SET status='DONE',stage='done' WHERE id=?",(self.upstream,))
        for item in self.downstream:      # finished outside the workbench (imported as done): nothing to judge
            self.assertNotIn(NO_FILES,dependency_wait(self.db,item))
        with store.transaction(self.db):  # signed off here, with nothing delivered
            self.db.execute("""INSERT INTO decisions(item,reason,question,created,resolved,action)
                               VALUES(?,'STAGE_NEED_HUMAN','请签收',?,?,'approve')""",(self.upstream,time.time(),time.time()))
        for item in self.downstream:
            self.assertIn(NO_FILES,dependency_wait(self.db,item))
        flow = flows.project_flow(self.db,self.pid)
        items = self.db.execute("SELECT * FROM work_items WHERE project=?",(self.pid,)).fetchall()
        queue = scheduler.project_queue(self.db,self.pid,flow,items)
        actions = [a for a in diagnosis.project_actions(self.db,self.pid,{s["id"]:s for s in flow["stages"]},items,queue)
                   if NO_FILES in a.title]
        self.assertEqual(len(actions),1)
        self.assertEqual(actions[0].target,self.upstream)
        self.assertIn("2 项",actions[0].title)
        self.delivery.mkdir()
        (self.delivery/"tone.png").write_bytes(b"png")
        for item in self.downstream:
            self.assertNotIn(NO_FILES,dependency_wait(self.db,item))

    def test_sign_off_without_files_is_refused_when_others_wait(self):
        with store.transaction(self.db):
            self.db.execute("UPDATE work_items SET stage='listen_signoff' WHERE id=?",(self.upstream,))
        store.open_decision(self.db,self.upstream,"STAGE_NEED_HUMAN","请签收")
        with self.assertRaisesRegex(ValueError,"下游 2 项"):
            item_control.control(self.db,self.upstream,"approve")
        self.delivery.mkdir()
        (self.delivery/"tone.png").write_bytes(b"png")
        item_control.control(self.db,self.upstream,"approve")
        self.assertEqual(self.db.execute("SELECT status FROM work_items WHERE id=?",(self.upstream,)).fetchone()[0],"DONE")


class DispatcherSurvivesTest(unittest.TestCase):
    def setUp(self):
        (ROOT/".test-runs").mkdir(exist_ok=True)
        tmp = tempfile.TemporaryDirectory(dir=ROOT/".test-runs")
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)/"studio"
        db = schema.init(self.home)
        self.pid = packs.demo(db,self.home)
        store.set_paused(db,self.pid,False)
        db.close()

    def test_failing_bookkeeping_does_not_stop_dispatch(self):
        with mock.patch.object(daemon,"finish",side_effect=RuntimeError("回件记录损坏")):
            daemon.serve(self.home,drain=True)
        db = store.connect(self.home)
        self.addCleanup(db.close)
        self.assertEqual(db.execute("SELECT count(*) FROM work_items WHERE status='RUNNING'").fetchone()[0],0)
        self.assertFalse(db.execute("SELECT 1 FROM resource_locks").fetchone())
        stuck = db.execute("SELECT count(*) FROM decisions WHERE reason='EXEC_ERROR' AND resolved IS NULL").fetchone()[0]
        self.assertGreater(stuck,0)           # each item retried, then handed over with the crash report
        self.assertTrue(any((self.home/"crash").iterdir()))
        self.assertTrue(db.execute("SELECT 1 FROM events WHERE kind='INTERNAL'").fetchone())
        self.assertEqual(db.execute("SELECT message FROM events ORDER BY id DESC LIMIT 1").fetchone()[0],"调度已停止")

    def test_failing_report_is_retried_later_instead_of_every_loop(self):
        db = store.connect(self.home)
        self.addCleanup(db.close)
        db.execute("UPDATE projects SET next_digest=1 WHERE id=?",(self.pid,))
        with mock.patch.object(daemon,"make_digest",side_effect=OSError("磁盘已满")) as digest:
            daemon.serve(self.home,drain=True)
        self.assertEqual(digest.call_count,1)
        self.assertGreater(db.execute("SELECT next_digest FROM projects WHERE id=?",(self.pid,)).fetchone()[0],time.time()+3000)
        self.assertEqual(db.execute("SELECT count(*) FROM work_items WHERE project=? AND status='DONE'",(self.pid,)).fetchone()[0],2)


if __name__ == "__main__":
    unittest.main()

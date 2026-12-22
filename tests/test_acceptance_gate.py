"""P1 and P2 of the 2026-11-24 run audit.

P1 · reviewers judge against acceptance criteria and an agreed evidence scope, so criteria must exist before work
starts (drafted by Loop 助手, confirmed once), and waving the same question through repeatedly suggests a rule.
P2 · workers run without the computer's personal tools; a refused personal tool is the environment, not the worker."""
import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

import yaml

os.environ.setdefault("QT_QPA_PLATFORM","offscreen")

from game_loop_studio import acceptance_gate as gate
from game_loop_studio import briefs,flows,group_policy,item_import,runner,scheduler,schema,store
from game_loop_studio.diagnosis import project_actions
from game_loop_studio.workflow import stages

ROOT = Path(__file__).resolve().parents[1]
FLOW = {"schema_version":1,"id":"review_flow","name":"纸上花园 · ICON-A","entry":"make",
        "capabilities":{"produce":"制作","review":"复核"},
        "stages":[{"id":"make","name":"贴图制作","kind":"agent","required_capabilities":["produce"],"prompt_file":"make.md",
                   "transitions":{"PASS":"check"}},
                  {"id":"check","name":"材质实机签收","kind":"agent","required_capabilities":["review"],"prompt_file":"check.md",
                   "transitions":{"PASS":"done","REWORK":"make"}},
                  {"id":"done","name":"完成","kind":"terminal"}]}


class Base(unittest.TestCase):
    def setUp(self):
        (ROOT/".test-runs").mkdir(exist_ok=True)
        tmp = tempfile.TemporaryDirectory(dir=ROOT/".test-runs")
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)/"studio"
        self.db = schema.init(self.home)
        self.addCleanup(self.db.close)
        pack = self.home/"packs"/"review_flow"
        pack.mkdir(parents=True)
        for name in ("make.md","check.md"):
            (pack/name).write_text("按工单做。","utf-8")
        (pack/"workflow.yaml").write_text(yaml.safe_dump(FLOW,allow_unicode=True),"utf-8")
        self.pid = flows.activate(self.db,pack/"workflow.yaml")
        store.set_paused(self.db,self.pid,False)
        with store.transaction(self.db):
            self.db.execute("""UPDATE workers SET role='PRIMARY',capacity=2,tags='["produce","review"]' WHERE backend='codex'""")
            self.db.execute("UPDATE workers SET role='DISABLED' WHERE backend NOT IN ('codex','script')")
        item_import.import_items(self.db,self.pid,[{"id":"PLANT-A","title":"番茄可采","metadata":{"work_order":"工单.html"}},
                                             {"id":"PLANT-B","title":"番薯可采","metadata":{"acceptance":["四视图与原稿一致"]}}])

    def item(self, key):
        return self.db.execute("SELECT * FROM work_items WHERE external_id=?",(key,)).fetchone()


class GateTest(Base):
    def test_no_criteria_no_dispatch(self):
        flow = flows.project_flow(self.db,self.pid)
        self.assertTrue(gate.required(flow))
        self.assertEqual([r["external_id"] for r in gate.missing(self.db,self.pid)],["PLANT-A"])
        job = scheduler.claim(self.db)
        self.assertEqual(job["item"]["external_id"],"PLANT-B")                 # PLANT-B has criteria, PLANT-A waits
        items = self.db.execute("SELECT * FROM work_items WHERE project=?",(self.pid,)).fetchall()
        queue = scheduler.project_queue(self.db,self.pid,flow,items)
        self.assertEqual(queue[self.item("PLANT-A")["id"]][3],gate.REASON)
        actions = project_actions(self.db,self.pid,stages(flow),items,queue)
        criteria = [a for a in actions if a.kind=="criteria"]
        self.assertEqual(len(criteria),1)
        self.assertIn("1 项缺少验收标准",criteria[0].title)
        self.assertEqual(gate.save(self.db,self.pid,{self.item("PLANT-A")["id"]:["· 叶冠完整","","果实三枚"]}),1)
        self.assertEqual(json.loads(self.item("PLANT-A")["metadata"])["acceptance"],["叶冠完整","果实三枚"])
        self.assertEqual(scheduler.claim(self.db)["item"]["external_id"],"PLANT-A")

    def test_flows_without_review_need_no_criteria(self):
        self.assertFalse(gate.required({"stages":[{"id":"s","kind":"script"},{"id":"h","kind":"human_gate"}]}))

    def test_a_brief_without_criteria_cannot_be_confirmed(self):
        bid = briefs.create(self.db,self.pid,json.dumps({"tasks":[{"id":"TREE-A","title":"树枝","instruction":"做树枝"},
                                                                  {"id":"TREE-B","title":"漂流瓶","acceptance":["瓶塞可见"]}]}),
                            filename="brief.json")
        issues = json.loads(briefs.load(self.db,bid)["issues"])
        errors = [i for i in issues if i["level"]=="error"]
        self.assertEqual([i["task"] for i in errors],["TREE-A"])
        self.assertIn("缺少验收标准",errors[0]["message"])

    def test_draft_request_and_answer(self):
        request = gate.draft_request(gate.missing(self.db,self.pid),"只交付文件","独立加载截图")
        self.assertIn('"work_order": "工单.html"',request)
        self.assertIn("独立加载截图",request)
        answer = '好的：\n```json\n{"items":[{"id":"PLANT-A","acceptance":["叶冠完整"," "]}]}\n```'
        self.assertEqual(gate.parse_draft(answer),{"PLANT-A":["叶冠完整"]})
        with self.assertRaises(ValueError):
            gate.parse_draft("我没法起草")


class ReviewContractTest(Base):
    def test_reviewers_get_criteria_and_evidence_rules(self):
        group_policy.set_evidence(self.db,self.pid,"独立 Godot 加载截图与四视图")
        context = {"stage":"check","stage_name":"材质实机签收","review_stage":True,"metadata":{"acceptance":["四视图与原稿一致"]},
                   "group_evidence":group_policy.prompt_context(self.db,self.pid)["evidence"]}
        brief = runner.handoff_brief(context)
        self.assertIn("复核规则",brief)
        self.assertIn("核对整项",brief)
        interim = runner.handoff_brief({**context,"upcoming_reviews":["材质签收"]})
        self.assertIn("留给材质签收核验",interim)
        self.assertNotIn("全部满足才返回 PASS",interim)
        self.assertIn("只认这些证据：独立 Godot 加载截图与四视图",brief)
        self.assertIn("不是返回 NEED_HUMAN 的理由",brief)
        self.assertNotIn("复核规则",runner.handoff_brief({**context,"review_stage":False}))
        self.assertIn("认可的证据：独立 Godot 加载截图与四视图",group_policy.gate_question(self.db,self.pid,"请签收"))

    def test_scheduled_review_receives_only_the_remaining_review_stages(self):
        flow = json.loads(json.dumps(FLOW))
        review = flow["stages"][1]
        flow["stages"].insert(2,{**review,"id":"final_review","name":"最终签收"})
        review["transitions"] = {**review["transitions"],"PASS":"final_review"}
        path = Path(self.db.execute("SELECT path FROM projects WHERE id=?",(self.pid,)).fetchone()[0])
        flows.activate(self.db,path,yaml.safe_dump(flow,allow_unicode=True),write=True)
        iid = self.item("PLANT-B")["id"]
        with store.transaction(self.db):
            self.db.execute("UPDATE work_items SET stage='check' WHERE id=?",(iid,))
        job = scheduler.claim(self.db,item_id=iid)
        with mock.patch.object(runner,"agent_command",side_effect=runner.LaunchError("fixture")):
            runner.execute(self.home,job)
        prepared = json.loads((self.home/"runs"/str(job["run"])/"input.json").read_text("utf-8"))
        self.assertEqual(prepared["upcoming_reviews"],["最终签收"])
        self.assertIn("留给最终签收核验",runner.handoff_brief(prepared))

    def test_default_evidence_follows_delivery_mode(self):
        self.assertIn("游戏内场景实测不在本组验收范围",group_policy.evidence_scope(self.db,self.pid))


class RuleHintTest(Base):
    def waved(self, notes, question="缺少游戏内实测，需要主美裁定"):
        iid = self.item("PLANT-B")["id"]
        version = self.db.execute("SELECT active_version FROM projects WHERE id=?",(self.pid,)).fetchone()[0]
        with store.transaction(self.db):
            self.db.execute("""INSERT INTO stage_runs(item,version,stage,worker,attempt,status,verdict,started,finished)
                               VALUES(?,?,'check',1,1,'COMPLETED','NEED_HUMAN',?,?)""",(iid,version,time.time(),time.time()))
            self.db.execute("""INSERT INTO decisions(item,reason,question,created,resolved,action,notes)
                               VALUES(?,'WORKER_QUESTION',?,?,?,'accept',?)""",(iid,question,time.time(),time.time(),notes))

    def test_three_plain_ok_suggest_a_rule(self):
        self.waved("OK")
        self.waved("同意")
        self.assertIsNone(group_policy.rule_hint(self.db,self.pid,"check"))
        self.waved("ok")
        hint = group_policy.rule_hint(self.db,self.pid,"check")
        self.assertEqual(hint["count"],3)
        self.assertIn("「材质实机签收」",hint["text"])
        self.assertIn("游戏内实测",hint["text"])
        self.assertIn("主美",hint["text"])
        group_policy.dismiss_hint(self.db,self.pid,"check")
        self.assertIsNone(group_policy.rule_hint(self.db,self.pid,"check"))

    def test_real_reasons_do_not_count(self):
        for _ in range(3):
            self.waved("背面凹腔可接受，按现状通过，后续批次注意连续背板")
        self.assertIsNone(group_policy.rule_hint(self.db,self.pid,"check"))


class CleanToolsTest(Base):
    @mock.patch.object(runner,"cli_command",return_value=["codex.exe"])
    def test_codex_runs_without_personal_config_unless_allowed(self,_cli):
        codex = self.db.execute("SELECT * FROM workers WHERE backend='codex'").fetchone()
        flow = flows.project_flow(self.db,self.pid)
        job = {"worker":dict(codex),"stage":flow["stages"][0]}
        folder = self.home/"runs"/"9"
        folder.mkdir(parents=True)
        base = Path(self.db.execute("SELECT path FROM projects WHERE id=?",(self.pid,)).fetchone()[0]).parent
        context = {"id":1,"external_id":"PLANT-B","title":"番薯","metadata":{},"stage":"make","run_dir":str(folder)}
        command,prompt = runner.agent_command(job,base,folder,context,folder)
        self.assertIn("--ignore-user-config",command)
        self.assertIn("不要调用 MCP",prompt)
        command,prompt = runner.agent_command({**job,"worker":{**dict(codex),"personal_tools":1}},base,folder,context,folder)
        self.assertNotIn("--ignore-user-config",command)
        self.assertNotIn("不要调用 MCP",prompt)

    def test_isolated_codex_keeps_the_windows_sandbox(self):
        """--ignore-user-config also dropped [windows] sandbox, and Codex then refused every command (TASK7-01)."""
        account,default = self.home/"account",self.home/"default"
        for folder,text in ((account,"model = 'x'\n"),
                            (default,"[mcp_servers.memory]\ncommand = 'node'\n[windows]\nsandbox = \"elevated\"\n")):
            folder.mkdir()
            (folder/"config.toml").write_text(text,"utf-8")
        settings = runner.codex_machine_settings([str(account),str(default)])
        self.assertEqual(settings,["-c",'windows.sandbox="elevated"'])
        self.assertEqual(runner.codex_machine_settings([str(self.home/"missing")]),[])
        codex = self.db.execute("SELECT * FROM workers WHERE backend='codex'").fetchone()
        flow = flows.project_flow(self.db,self.pid)
        folder = self.home/"runs"/"10"
        folder.mkdir(parents=True)
        base = Path(self.db.execute("SELECT path FROM projects WHERE id=?",(self.pid,)).fetchone()[0]).parent
        context = {"id":1,"external_id":"PLANT-B","title":"番薯","metadata":{},"stage":"make","run_dir":str(folder)}
        with mock.patch.object(runner,"codex_machine_settings",return_value=settings), \
             mock.patch.object(runner,"cli_command",return_value=["codex.exe"]):
            command,_ = runner.agent_command({"worker":dict(codex),"stage":flow["stages"][0]},base,folder,context,folder)
        flag = command.index("--ignore-user-config")
        self.assertEqual(command[flag+1:flag+3],settings)

    def test_refused_personal_tool_is_the_environment(self):
        folder = self.home/"runs"/"385"
        folder.mkdir(parents=True)
        (folder/"errors.log").write_text("jetski: no output produced — a tool required the \"mcp\" permission that headless "
                                         "mode cannot prompt for, so it was auto-denied.","utf-8")
        (folder/"output.log").write_text('{"tool_info":{"Arguments":{},"ServerName":"memory","ToolName":"read_graph"}}',"utf-8")
        self.assertEqual(runner.tool_denied(folder),["memory"])
        self.assertIsNone(runner.tool_denied(self.home))
        (folder/"errors.log").write_text('tool required the "read_file" permission; auto-denied',"utf-8")
        (folder/"output.log").write_text('{"action":"unrelated"}\n{"result":{"denied_actions":[{"action":"read_file"}]}}',"utf-8")
        self.assertEqual(runner.tool_denied(folder),["read_file"])
        self.assertIn("命令进程未启动",runner.codex_launch_problem("exec_command failed: CreateProcess: registered Core launch requires an installed app"))
        self.assertFalse(runner.codex_launch_problem("ordinary asset validation failure"))
        item = self.item("PLANT-B")
        codex = self.db.execute("SELECT * FROM workers WHERE backend='codex'").fetchone()
        version = self.db.execute("SELECT active_version FROM projects WHERE id=?",(self.pid,)).fetchone()[0]
        stage = flows.project_flow(self.db,self.pid)["stages"][0]
        for attempt in (1,2):
            with store.transaction(self.db):
                run = self.db.execute("""INSERT INTO stage_runs(item,version,stage,worker,attempt,status,started)
                                         VALUES(?,?,'make',?,?,'RUNNING',?)""",(item["id"],version,codex["id"],attempt,time.time())).lastrowid
            scheduler.finish(self.db,{"item":dict(item),"worker":dict(codex),"stage":stage,"run":run},"TOOL_DENIED",
                             {"summary":"Codex 想调用本机的个人工具（memory），无界面运行时被拒绝"},"log")
            rested = self.db.execute("SELECT cooldown FROM workers WHERE id=?",(codex["id"],)).fetchone()[0]
            self.assertEqual(rested>time.time(),attempt==2)                  # first time: just requeue; twice: rest
        self.assertEqual(self.item("PLANT-B")["status"],"QUEUED")
        self.assertIsNone(self.db.execute("SELECT 1 FROM decisions WHERE item=? AND resolved IS NULL",(item["id"],)).fetchone())
        other = self.item("PLANT-A")
        with store.transaction(self.db):
            self.db.execute("UPDATE workers SET cooldown=0 WHERE id=?",(codex["id"],))
            run = self.db.execute("""INSERT INTO stage_runs(item,version,stage,worker,attempt,status,started)
                                     VALUES(?,?,'make',?,1,'RUNNING',?)""",
                                  (other["id"],version,codex["id"],time.time())).lastrowid
        scheduler.finish(self.db,{"item":dict(other),"worker":dict(codex),"stage":stage,"run":run},"TOOL_DENIED",
                         {"summary":"读取交付文件受限","denied_actions":["read_file"]},"log")
        self.assertGreater(self.db.execute("SELECT cooldown FROM workers WHERE id=?",(codex["id"],)).fetchone()[0],time.time())
        self.assertIsNone(self.db.execute("SELECT 1 FROM decisions WHERE item=? AND resolved IS NULL",(other["id"],)).fetchone())


if __name__ == "__main__":
    unittest.main()

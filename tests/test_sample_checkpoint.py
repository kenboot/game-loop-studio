"""A sample first, the project side confirms it, then the rest (a sample order): one task group carries it.

The brief said 「先交 .1 定调……项目方实机确认方向后再做其余各张」. The group had taken over a files flow whose game stages
were parked, so it was read as integrating; the confirmation sentence was then quoted as the project side doing the
integration; and the flow had no sign-off stage, so the sample would have finished without anyone confirming it."""
import json
import os
import tempfile
import unittest
from pathlib import Path

import yaml

os.environ.setdefault("QT_QPA_PLATFORM","offscreen")

from game_loop_studio import boundary,briefs,delivery_gate,flows,item_control,item_import,scheduler,schema,store

ROOT = Path(__file__).resolve().parents[1]
BASIS = "先交 `.1 fx_wood_chip_set.png` 定调（计入成品），写进晨报。项目方实机确认方向后再做其余各张。"


class ReadingTest(unittest.TestCase):
    def test_confirming_a_sample_is_not_integration(self):
        goal = ("先用木屑定调，项目方实机确认后完成余项。接入、染色、数量、飞行轨迹和实机复核由项目方负责。")
        self.assertEqual(boundary.goal_claim("先用木屑定调，项目方实机确认后完成余项。"),"")
        # The clause that really hands integration over is still named.
        self.assertEqual(boundary.goal_claim(goal),"接入、染色、数量、飞行轨迹和实机复核由项目方负责")


class ErrorPlaceTest(unittest.TestCase):
    """An error is shown with where it is: the window used to say only「1 个错误」while every task read ✓."""
    def test_each_error_names_its_place(self):
        from game_loop_studio import brief_ui
        rows = [{"id":"CHIPS-A-1","title":"木屑首样"}]
        issues = [{"level":"error","task":"","message":"任务书的「总体目标」写着「接入由项目方负责」"},
                  {"level":"error","task":"CHIPS-A-1","message":"缺少验收标准"},
                  {"level":"error","task":"T09","message":"在规划结果里不见了"},
                  {"level":"warn","task":"","message":"提醒不进错误清单"}]
        text = brief_ui.error_list(issues,rows)
        self.assertIn("整份任务书</b>：任务书的「总体目标」",text)
        self.assertIn("CHIPS-A-1「木屑首样」</b>：缺少验收标准",text)
        self.assertIn("T09</b>：在规划结果里不见了",text)
        self.assertNotIn("提醒不进错误清单",text)
        self.assertIn("另有 3 个错误",brief_ui.error_list(issues*2,rows))
        self.assertEqual(brief_ui.error_list(issues[3:],rows),"")
        self.assertEqual(brief_ui.FIELDS["brief_goal"],"总体目标（goal）")


FLOW = {"schema_version":1,"id":"chips","name":"纸上花园 · 碎屑","entry":"make","capabilities":{"produce":"制作"},
        "stages":[{"id":"make","name":"制作与回交","kind":"agent","required_capabilities":["produce"],"prompt_file":"make.md",
                   "transitions":{"PASS":"done"}},
                  {"id":"done","name":"已验收","kind":"terminal"}]}


class CheckpointTest(unittest.TestCase):
    def setUp(self):
        (ROOT/".test-runs").mkdir(exist_ok=True)
        tmp = tempfile.TemporaryDirectory(dir=ROOT/".test-runs")
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)/"studio"
        self.db = schema.init(self.home)
        self.addCleanup(self.db.close)
        pack = self.home/"packs"/"chips"
        pack.mkdir(parents=True)
        (pack/"make.md").write_text("按工单做。","utf-8")
        (pack/"workflow.yaml").write_text(yaml.safe_dump(FLOW,allow_unicode=True),"utf-8")
        self.pid = flows.activate(self.db,pack/"workflow.yaml")
        store.set_paused(self.db,self.pid,False)
        with store.transaction(self.db):
            self.db.execute("""UPDATE workers SET role='PRIMARY',capacity=2,tags='["produce"]' WHERE backend='codex'""")
            self.db.execute("UPDATE workers SET role='DISABLED' WHERE backend NOT IN ('codex','script')")

    def sample(self):
        out = self.home/"out"
        out.mkdir(exist_ok=True)
        (out/"fx_wood_chip_set.png").write_bytes(b"png")
        return {"acceptance":["16 种木屑"],"confirm":BASIS,"delivery":str(out),"outputs":["fx_wood_chip_set.png"]}

    def item(self, key):
        return self.db.execute("SELECT * FROM work_items WHERE external_id=?",(key,)).fetchone()

    def test_a_parked_game_repository_is_not_integration(self):
        spaces = {"supplier":{"path":"E:/d","access":"write"},"game":{"path":"E:/g","git_write":True}}
        files = {"workspaces":spaces,"stages":[{"id":"produce","kind":"agent","workdir":"supplier"},
                                                {"id":"done","kind":"terminal"}],
                 "game_variant":{"parked":[{"stage":{"id":"game_produce","kind":"agent","workdir":"game",
                                                     "game_project":"write"},"before":"done"}],"changes":{}}}
        self.assertEqual(boundary.inferred(self.db,self.pid,files),"files")
        working = {**files,"stages":[{"id":"produce","kind":"agent","workdir":"game"},{"id":"done","kind":"terminal"}]}
        self.assertEqual(boundary.inferred(self.db,self.pid,working),"files")


    def test_planned_split_carries_the_confirmation(self):
        tasks = [{"id":"CHIPS-A-1","title":"木屑首样","instruction":"制作 .1","acceptance":["16 种木屑"],
                  "source_task":"T15","split_basis":BASIS},
                 {"id":"CHIPS-A-2","title":"其余四张","instruction":"制作 .2–.5","acceptance":["四张齐全"],
                  "source_task":"T15","split_basis":BASIS,"depends_on":["CHIPS-A-1"]}]
        bid = briefs.create(self.db,self.pid,json.dumps({"tasks":tasks},ensure_ascii=False),filename="brief.json")
        brief = briefs.load(self.db,bid)
        plan = {r["id"]:r["metadata"] for r in json.loads(brief["plan"])}
        self.assertEqual(plan["CHIPS-A-1"]["confirm"],BASIS)
        self.assertNotIn("confirm",plan["CHIPS-A-2"])        # nothing waits on the rest
        notes = [i["message"] for i in json.loads(brief["issues"]) if i["task"]=="CHIPS-A-1"]
        self.assertTrue(any("确认后 CHIPS-A-2 才开工" in m and "没有人工签收阶段" in m for m in notes),notes)
        self.assertFalse([i for i in json.loads(brief["issues"]) if i["level"]=="error"])

    def test_the_rest_waits_for_the_confirmation_of_the_sample(self):
        item_import.import_items(self.db,self.pid,[
            {"id":"S1","title":"木屑首样","metadata":self.sample()},
            {"id":"S2","title":"其余四张","metadata":{"acceptance":["四张齐全"]},"depends_on":[["S1","DONE"]]}])
        s1,s2 = self.item("S1")["id"],self.item("S2")["id"]
        job = scheduler.claim(self.db)
        self.assertEqual(job["item"]["external_id"],"S1")
        scheduler.finish(self.db,job,"COMPLETED",{"verdict":"PASS","summary":"已交 .1"},"")
        self.assertEqual((self.item("S1")["stage"],self.item("S1")["status"]),("done","QUEUED"))
        queue = scheduler.project_queue(self.db,self.pid,flows.project_flow(self.db,self.pid),
                                        self.db.execute("SELECT * FROM work_items").fetchall())
        self.assertEqual(queue[s1][3],"等待项目方"+delivery_gate.CHECKPOINT)
        self.assertIsNone(scheduler.claim(self.db))                    # S1 now asks; S2 keeps waiting
        decision = self.db.execute("SELECT reason,question FROM decisions WHERE item=? AND resolved IS NULL",(s1,)).fetchone()
        self.assertEqual(decision["reason"],"STAGE_NEED_HUMAN")
        self.assertIn("项目方实机确认方向后再做其余各张",decision["question"])
        self.assertEqual(self.item("S1")["status"],"NEED_HUMAN")
        self.assertNotEqual(self.item("S2")["status"],"RUNNING")
        message = item_control.control(self.db,s1,"approve",notes="方向对，木屑再亮一点")
        self.assertIn("流程已完成",message)
        self.assertEqual(self.item("S1")["status"],"DONE")
        job = scheduler.claim(self.db)
        self.assertEqual(job["item"]["id"],s2)
        context = scheduler.handoff(self.db,s2,job["run"],{s["id"]:s for s in FLOW["stages"]})
        self.assertEqual(context["upstream_items"]["S1"]["gate_approval"]["notes"],"方向对，木屑再亮一点")

    def test_a_returned_sample_asks_again(self):
        item_import.import_items(self.db,self.pid,[
            {"id":"S1","title":"木屑首样","metadata":self.sample()}])
        s1 = self.item("S1")["id"]
        scheduler.finish(self.db,scheduler.claim(self.db),"COMPLETED",{"verdict":"PASS","summary":"已交 .1"},"")
        scheduler.claim(self.db)
        item_control.control(self.db,s1,"return",target="make",notes="木屑太暗")
        self.assertEqual(self.item("S1")["stage"],"make")
        scheduler.finish(self.db,scheduler.claim(self.db),"COMPLETED",{"verdict":"PASS","summary":"已改亮"},"")
        self.assertEqual(self.item("S1")["status"],"QUEUED")
        self.assertIsNone(scheduler.claim(self.db))
        self.assertEqual(self.item("S1")["status"],"NEED_HUMAN")


if __name__ == "__main__":
    unittest.main()

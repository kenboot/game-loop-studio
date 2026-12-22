import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM","offscreen")

from game_loop_studio import briefs,packs,schema
from game_loop_studio.plan_check import check_plan

ROOT = Path(__file__).resolve().parents[1]
CHECKPOINT = "先交 gull_takeoff 一条定调，项目方在 project-review/ 确认后再做其余"


class PlanCheckTest(unittest.TestCase):
    """Example: four ready work orders came back as six, renamed, with a sign-off nobody asked for, rewritten
    criteria and an existing file listed as missing. Each test is one of those, plus what stays allowed."""

    def setUp(self):
        (ROOT/".test-runs").mkdir(exist_ok=True)
        self.tmp = tempfile.TemporaryDirectory(dir=ROOT/".test-runs")
        self.addCleanup(self.tmp.cleanup)
        base = Path(self.tmp.name)
        self.inputs = {}
        for name in ("A","B"):
            folder = base/"输入"/name
            folder.mkdir(parents=True)
            (folder/"需求单.md").write_text("# 需求单","utf-8")
            self.inputs[name] = folder
        (self.inputs["B"]/"glb_skin_stretch.py").write_text("print(1)","utf-8")
        self.source = [self.order("A","音效 7 组",f"按 {(self.inputs['A']/'需求单.md').as_posix()} 制作。{CHECKPOINT}",
                                  ["命名 sfx_<资产ID>_<两位变体号>.wav","48 kHz、24 bit"]),
                       self.order("B","麻雀模型与动作",f"按 {(self.inputs['B']/'需求单.md').as_posix()} 制作",
                                  ["三角面 ≤ 1,500","根骨无位移"])]

    def order(self, tid, title, instruction, acceptance):
        return {"id":tid,"title":title,"group":"","priority":100,"depends_on":[],
                "metadata":{"instruction":instruction,"acceptance":acceptance,"input":str(self.inputs[tid]),
                            "delivery":f"F:/回交/{tid}","signoff":"yes"}}

    def planned(self):
        return json.loads(json.dumps(self.source,ensure_ascii=False))

    def errors(self, planned, materials=""):
        return [i["message"] for i in check_plan(self.source,planned,materials) if i["level"]=="error"]

    def test_a_faithful_plan_passes_and_may_add_criteria(self):
        planned = self.planned()
        planned[0]["metadata"]["acceptance"].append("review/compare.wav 覆盖五组对比")
        planned[0]["metadata"]["acceptance"][1] = "全部 WAV 为 48 kHz、24 bit，线性 PCM"
        planned[1]["metadata"]["instruction"] += "，交付 Blender 源、一个 GLB 与贴图"
        self.assertEqual(check_plan(self.source,planned),[])

    def test_renamed_ids_lose_the_source_tasks(self):
        planned = self.planned()
        planned[0]["id"] = "TASK13-01"
        wrong = self.errors(planned)
        self.assertTrue(any("TASK13-01" in m and "规划新增" in m for m in wrong),wrong)
        self.assertTrue(any("原任务 A" in m and "不见了" in m for m in wrong),wrong)
        planned[0]["metadata"]["source_task"] = "A"
        self.assertEqual(self.errors(planned),[])

    def test_split_only_on_a_checkpoint_the_source_sets(self):
        planned = self.planned()
        first,rest = planned[0],json.loads(json.dumps(planned[0]))
        first["id"],rest["id"] = "A-1","A-2"
        for row in (first,rest):
            row["metadata"].update(source_task="A",split_basis=CHECKPOINT)
        rest["depends_on"] = [["A-1","DONE"]]
        planned[0:1] = [first,rest]
        found = check_plan(self.source,planned)
        self.assertFalse([i for i in found if i["level"]=="error"],found)
        self.assertTrue(any(i["level"]=="info" and "拆成 2 项" in i["message"] for i in found))
        model,motion = json.loads(json.dumps(planned[2])),json.loads(json.dumps(planned[2]))
        model["id"],motion["id"] = "B-1","B-2"
        for row in (model,motion):
            row["metadata"].update(source_task="B",split_basis="先签收绑定源文件再制作动作")
        planned[2:3] = [model,motion]
        wrong = self.errors(planned)
        self.assertEqual(len(wrong),1,wrong)
        self.assertIn("没有规定这样分段",wrong[0])

    def test_criteria_metadata_and_inputs_must_survive(self):
        planned = self.planned()
        planned[1]["metadata"]["acceptance"] = ["面数不超过 1500","根骨无位移"]
        planned[1]["metadata"]["delivery"] = "F:/别处"
        planned[0]["metadata"]["instruction"] = CHECKPOINT
        wrong = self.errors(planned)
        self.assertTrue(any("原验收条目被删改" in m and "三角面" in m for m in wrong),wrong)
        self.assertTrue(any("metadata.delivery" in m for m in wrong),wrong)
        self.assertTrue(any("需求单.md 在规划结果里不见了" in m for m in wrong),wrong)

    def test_no_dependency_the_source_does_not_have(self):
        planned = self.planned()
        planned[1]["depends_on"] = [["A","DONE"]]
        wrong = self.errors(planned)
        self.assertTrue(any("原文没有的前后依赖" in m for m in wrong),wrong)

    def test_an_input_already_there_is_not_asked_for(self):
        planned = self.planned()
        planned[1]["metadata"]["instruction"] += "，并由项目方在本输入包提供可读取的 glb_skin_stretch.py"
        wrong = self.errors(planned)
        self.assertTrue(any("glb_skin_stretch.py，但它已经在输入里" in m for m in wrong),wrong)
        planned = self.planned()
        planned[0]["metadata"]["instruction"] += "。开工还须由项目方提供 SOUND-A 字段模板"
        found = check_plan(self.source,planned)
        self.assertEqual([i["level"] for i in found],["warn"])
        self.assertIn("项目方提供 SOUND-A 字段模板",found[0]["message"])

    def test_output_names_come_from_the_source(self):
        planned = self.planned()
        planned[0]["metadata"]["outputs"] = ["oneshots/sfx_gull_takeoff_01.wav"]
        planned[1]["metadata"]["outputs"] = ["source/bird.blend"]
        found = check_plan(self.source,planned)
        self.assertEqual([(i["level"],i["task"]) for i in found],[("warn","B")])
        self.assertIn("bird.blend",found[0]["message"])
        self.assertEqual(check_plan(self.source,planned,"回交：source/bird.blend"),[])

    def test_a_bare_requirement_is_broken_down_freely(self):
        source = [{"id":"R","title":"港口路牌","depends_on":[],"metadata":{"instruction":"东西两个码头各一块路牌"}}]
        planned = [{"id":"E","title":"东码头","depends_on":[],"metadata":{"source_task":"R","acceptance":["可读"]}},
                   {"id":"W","title":"西码头","depends_on":[["E","DONE"]],"metadata":{"acceptance":["可读"]}}]
        self.assertEqual(check_plan(source,planned),[])


class PlanningRejectsUnfaithfulResult(unittest.TestCase):
    def setUp(self):
        (ROOT/".test-runs").mkdir(exist_ok=True)
        self.tmp = tempfile.TemporaryDirectory(dir=ROOT/".test-runs")
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name)/"studio"
        self.db = schema.init(self.home)
        self.addCleanup(self.db.close)
        self.pid = packs.demo(self.db,self.home)

    def test_draft_stays_when_the_planner_rewrites_ready_work_orders(self):
        folder = self.home/"输入包"/"G"
        folder.mkdir(parents=True)
        (folder/"需求单.md").write_text("## 麻雀\n.1 模型，.2 动作\n回交：Blender 源，一个 GLB（含全部动作）","utf-8")
        order = {"id":"G","title":"麻雀模型与动作","instruction":"按同目录需求单制作",
                 "acceptance":["三角面 ≤ 1,500","根骨无位移"],"metadata":{"input":str(folder)}}
        bid = briefs.create(self.db,self.pid,json.dumps([order],ensure_ascii=False))
        before = briefs.load(self.db,bid)["plan"]
        worker = self.db.execute("SELECT id FROM workers WHERE backend='codex'").fetchone()[0]
        self.db.execute("UPDATE workers SET role='PRIMARY' WHERE id=?",(worker,))
        split = {"tasks":[{"id":"TASK1-01","title":"麻雀模型与绑定","acceptance":["面数达标"],"metadata":{"input":str(folder)}},
                          {"id":"TASK1-02","title":"麻雀动作","acceptance":["动作齐全"],"depends_on":["TASK1-01"],
                           "metadata":{"input":str(folder)}}]}
        reply = {"verdict":"PASS","summary":"先模型后动作","notes_for_context":json.dumps(split,ensure_ascii=False)}
        with patch("game_loop_studio.runner.execute",return_value=("COMPLETED",reply,"log")) as run:
            ok,message = briefs.plan_with_agent(self.home,bid,worker)
        self.assertFalse(ok)
        self.assertIn("与原任务书不符，已保留原草稿",message)
        row = briefs.load(self.db,bid)
        self.assertEqual((row["plan"],row["status"]),(before,"DRAFT"))
        self.assertTrue(any("与原任务书不符" in i["message"] for i in json.loads(row["issues"])))
        prompt = (Path(run.call_args[0][1]["probe_dir"])/"plan.md").read_text("utf-8")
        self.assertIn(".1 模型，.2 动作",prompt)                  # the sheet in its input folder was read
        self.assertIn("逐字引用原文",prompt)
        kept = {"tasks":[{"id":"G","title":"麻雀模型与动作","instruction":"按同目录需求单制作，交付 Blender 源与一个 GLB",
                          "acceptance":["三角面 ≤ 1,500","根骨无位移","GLB 含全部动作"],"metadata":{"input":str(folder)}}]}
        reply = {"verdict":"PASS","summary":"保留原工单","notes_for_context":json.dumps(kept,ensure_ascii=False)}
        with patch("game_loop_studio.runner.execute",return_value=("COMPLETED",reply,"log")):
            ok,message = briefs.plan_with_agent(self.home,bid,worker)
        self.assertTrue(ok,message)
        self.assertEqual(json.loads(briefs.load(self.db,bid)["plan"])[0]["metadata"]["acceptance"][-1],"GLB 含全部动作")


if __name__ == "__main__":
    unittest.main()

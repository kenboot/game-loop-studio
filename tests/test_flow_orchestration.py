"""After a brief is imported: which flow fits it, a flow designed for it when none does, and the logic check every flow
passes before it runs — no rework loop without a maker in it, no check that can't send work back, no fake completion."""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM","offscreen")

import yaml

from game_loop_studio import briefs,flow_check,flow_design,flow_match,flows,item_import,projects,schema,store
from game_loop_studio.workflow import validate

ROOT = Path(__file__).resolve().parents[1]
SFX = "# 战斗音效\n- 刀剑碰撞 3 个变体\n- 受击闷响\n- 技能释放音，48kHz WAV\n"
NETWORK = "# 网络同步重构\n- 把房间状态改成帧同步\n- 断线重连\n"
GOOD_SPEC = {"name":"网络同步改造","why":"先改代码，零额度核验后再复核",
    "stages":[
        {"id":"code","name":"改代码","kind":"agent","role":"produce",
         "prompt":"读取工作项 metadata.instruction 与 metadata.acceptance，在 metadata.delivery 指定的工程里完成修改，"
                  "把修改过的文件和自测记录写进运行目录 run_dir，并在 attachments 里登记全部成品的绝对路径。"},
        {"id":"code_check","name":"基础核验","kind":"check","pass":"code_review","rework":"code"},
        {"id":"code_review","name":"对照验收标准复核","kind":"agent","role":"review","rework":"code","max_reworks":3,
         "prompt":"逐条对照 metadata.acceptance 检查 stage_results.code.attachments 里的修改与自测记录，全部满足给 PASS，"
                  "任何一条不满足给 REWORK 并写明是哪一条、在哪个文件、应该怎么改；只判断，不修改任何文件。",
         "pass":"done"},
        {"id":"done","name":"已完成","kind":"terminal"}]}


def flow(*stages, **extra):
    return {"schema_version":1,"id":"t","name":"t","capabilities":{"produce":"","review":"","verify":""},
            "stages":list(stages),**extra}


def agent(sid, role="produce", **routes):
    return {"id":sid,"name":sid,"kind":"agent","required_capabilities":[role],"prompt_file":"p.md","transitions":routes}


def script(sid, **routes):
    return {"id":sid,"name":sid,"kind":"script","required_capabilities":["verify"],"script":"s.py","transitions":routes}


END = {"id":"done","name":"done","kind":"terminal"}


def codes(found, level=None):
    return {i["code"] for i in found if level is None or i["level"]==level}


class FlowCheckTest(unittest.TestCase):
    def test_bundled_templates_have_no_logic_errors(self):
        for path in sorted((ROOT/"workflow_packs").glob("*/workflow.yaml")):
            with self.subTest(pack=path.parent.name):
                found = flow_check.check(validate(path.read_text("utf-8-sig"),path.parent),path.parent)
                self.assertEqual(flow_check.errors(found),[])

    def test_rework_loop_without_a_maker_is_a_dead_loop(self):
        found = flow_check.check(flow(agent("make",PASS="lint"),script("lint",PASS="review",REWORK="make"),
                                      agent("review","review",PASS="done",REWORK="lint"),END))
        self.assertIn("dead_loop",codes(found,"error"))

    def test_script_reworking_itself_never_changes_its_answer(self):
        found = flow_check.check(flow(agent("make",PASS="lint"),script("lint",PASS="done",REWORK="lint"),END))
        self.assertIn("self_rework",codes(found,"error"))

    def test_rework_pointing_downstream_never_comes_back(self):
        found = flow_check.check(flow(agent("make",PASS="review"),agent("review","review",PASS="fix",REWORK="fix"),
                                      agent("fix",PASS="done"),END))
        self.assertIn("rework_forward",codes(found,"error"))

    def test_checks_that_cannot_reject_and_flows_that_check_nothing(self):
        found = flow_check.check(flow(agent("make",PASS="review"),agent("review","review",PASS="done"),END))
        self.assertIn("check_cannot_reject",codes(found,"warn"))
        found = flow_check.check(flow(agent("make",PASS="done"),END))
        self.assertIn("unchecked",codes(found,"warn"))

    def test_efficiency_hints(self):
        gate = lambda sid,nxt:{"id":sid,"name":sid,"kind":"human_gate","question":"看看","transitions":{"PASS":nxt,"REWORK":"make"}}
        found = flow_check.check(flow(agent("make",PASS="review"),agent("review","review",PASS="lint",REWORK="make"),
                                      script("lint",PASS="a",REWORK="make"),gate("a","b"),gate("b","done"),END))
        self.assertTrue({"costly_first","double_gate","many_gates"}<=codes(found,"warn"))
        cost = flow_check.summary(flow(agent("make",PASS="review"),agent("review","review",PASS="done",REWORK="make"),END))
        self.assertEqual((cost["model_runs"],cost["worst_model_runs"]),(2,2+3*2))


class FlowMatchTest(unittest.TestCase):
    def setUp(self):
        (ROOT/".test-runs").mkdir(exist_ok=True)
        tmp = tempfile.TemporaryDirectory(dir=ROOT/".test-runs")
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)/"studio"
        self.db = schema.init(self.home)
        self.addCleanup(self.db.close)
        self.pid,_ = projects.create_group(self.db,self.home,"纸上花园","新的一批")

    def test_blank_group_is_pointed_at_the_template_that_fits(self):
        result = flow_match.suggest(self.db,self.pid,SFX)
        self.assertEqual(result["verdict"],"switch")
        self.assertEqual(result["ranked"][0]["source"],("template","audio_production"))
        self.assertIn("音频制作",flow_match.explain(result))

    def test_nothing_close_means_design_one(self):
        result = flow_match.suggest(self.db,self.pid,NETWORK)
        self.assertEqual(result["verdict"],"design")

    def test_a_fitting_flow_is_left_alone(self):
        pid,_ = projects.create_group(self.db,self.home,"纸上花园","音效",("template","audio_production"))
        self.assertEqual(flow_match.suggest(self.db,pid,SFX)["verdict"],"fits")

    def test_switching_an_empty_group_rechecks_its_draft_brief(self):
        bid = briefs.create(self.db,self.pid,SFX,source="战斗音效")
        label = projects.replace_flow(self.db,self.home,self.pid,("template","audio_production"))
        self.assertEqual(label,"音频制作")
        current = flows.project_flow(self.db,self.pid)
        self.assertEqual(current["stages"][0]["id"],"sound_brief")
        row = self.db.execute("SELECT name,flow_key FROM projects WHERE id=?",(self.pid,)).fetchone()
        self.assertEqual(row["name"],"纸上花园 · 新的一批")
        self.assertEqual(current["id"],row["flow_key"])
        self.assertIn("流程已更换",briefs.load(self.db,bid)["note"])
        self.assertEqual(flow_match.suggest(self.db,self.pid,SFX)["verdict"],"fits")
        item_import.import_items(self.db,self.pid,[{"id":"S1","title":"刀剑","acceptance":["按工单交付"]}])
        projects.replace_flow(self.db,self.home,self.pid,("template","numeric_tuning"))   # queued, never ran: moves along
        first = flows.project_flow(self.db,self.pid)["stages"][0]["id"]
        self.assertEqual(self.db.execute("SELECT stage FROM work_items WHERE project=?",(self.pid,)).fetchone()[0],first)
        self.assertEqual(self.db.execute("SELECT count(*) FROM decisions").fetchone()[0],0)
        with store.transaction(self.db):
            self.db.execute("UPDATE work_items SET status='DONE' WHERE project=?",(self.pid,))
        with self.assertRaisesRegex(ValueError,"已经有工作项开工"):
            projects.replace_flow(self.db,self.home,self.pid,("template","novel_writing"))


class FlowDesignTest(unittest.TestCase):
    def setUp(self):
        (ROOT/".test-runs").mkdir(exist_ok=True)
        tmp = tempfile.TemporaryDirectory(dir=ROOT/".test-runs")
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)/"studio"
        self.db = schema.init(self.home)
        self.addCleanup(self.db.close)
        self.pid,_ = projects.create_group(self.db,self.home,"纸上花园","网络")

    def test_a_good_draft_compiles_and_passes_the_check(self):
        asked = []
        result = flow_design.design(self.home,self.db,self.pid,NETWORK,[],lambda q:asked.append(q) or json.dumps(GOOD_SPEC))
        self.assertEqual((result["attempts"],len(asked)),(1,1))
        self.assertIn("设计原则",asked[0])
        self.assertEqual(flow_check.errors(result["issues"]),[])
        folder = Path(result["folder"])
        self.assertTrue((folder/"scripts/deliverables_check.py").is_file())
        self.assertEqual(json.loads((folder/"scripts/check_sources.json").read_text("utf-8")),{"code_check":"code"})
        projects.replace_flow(self.db,self.home,self.pid,("folder",folder))
        self.assertEqual([s["id"] for s in flows.project_flow(self.db,self.pid)["stages"]],
                         ["code","code_check","code_review","done"])

    def test_a_draft_naming_its_tasks_in_prompts_is_sent_back(self):
        # Example: the designed prompts carried "TASK13-04 only rigs, TASK13-05 animates" after the items were fixed.
        plan = [{"id":"TASK13-04","title":"麻雀","metadata":{}},{"id":"TASK13-05","title":"动作","metadata":{}}]
        bad = json.loads(json.dumps(GOOD_SPEC))
        bad["stages"][0]["prompt"] += "TASK13-04 只做绑定，写出 source/bird.blend；TASK13-05 另存五段动作。"
        answers = [json.dumps(bad),json.dumps(GOOD_SPEC)]
        asked = []
        result = flow_design.design(self.home,self.db,self.pid,NETWORK,plan,lambda q:asked.append(q) or answers.pop(0))
        self.assertEqual(result["attempts"],2)
        self.assertIn("点名了具体工作项 TASK13-04、TASK13-05",asked[1])
        self.assertIn("不点名任何任务编号",asked[0])
        # Recreate stale prompts locally so the test also runs in an empty checkout.
        sample = self.home / "test-prompts"
        sample.mkdir()
        stages = [agent(key, PASS="done") for key in ("build","finish_review")]
        for stage, item in zip(stages, ("DRAW-A","DRAW-B")):
            stage["prompt_file"] = stage["id"] + ".md"
            (sample / stage["prompt_file"]).write_text(f"只处理 {item} 的文件。", encoding="utf-8")
        found = flow_check.check(flow(*stages,END),sample,items=("DRAW-A","DRAW-B"))
        self.assertEqual(sum(i["code"]=="item_specific" for i in found),2)

    def test_a_draft_with_a_dead_loop_is_sent_back_once_then_refused(self):
        bad = json.loads(json.dumps(GOOD_SPEC))
        bad["stages"][2]["rework"] = "code_check"        # review sends work back to a script: nothing gets fixed
        answers = [json.dumps(bad),json.dumps(GOOD_SPEC)]
        asked = []
        result = flow_design.design(self.home,self.db,self.pid,NETWORK,[],lambda q:asked.append(q) or answers.pop(0))
        self.assertEqual(result["attempts"],2)
        self.assertIn("没有通过核验",asked[1])
        self.assertIn("没有能修改交付的制作阶段",asked[1])
        with self.assertRaisesRegex(ValueError,"仍没通过核验"):
            flow_design.design(self.home,self.db,self.pid,NETWORK,[],lambda q:json.dumps(bad))
        self.assertEqual(list((self.home/"designs").iterdir()),[Path(result["folder"])])

    def test_new_group_from_a_designed_flow(self):
        result = flow_design.design(self.home,self.db,self.pid,NETWORK,[],lambda q:json.dumps(GOOD_SPEC))
        pid,_ = projects.create_group(self.db,self.home,"纸上花园","网络二期",("folder",result["folder"]))
        self.assertEqual(flows.project_flow(self.db,pid)["stages"][1]["kind"],"script")


class BriefPreviewTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from PySide6.QtWidgets import QApplication
        cls.app = QApplication.instance() or QApplication([])

    def window(self):
        from PySide6.QtWidgets import QWidget
        (ROOT/".test-runs").mkdir(exist_ok=True)
        tmp = tempfile.TemporaryDirectory(dir=ROOT/".test-runs")
        self.addCleanup(tmp.cleanup)
        w = QWidget()
        w.home = Path(tmp.name)/"studio"
        w.db = schema.init(w.home)
        self.addCleanup(w.db.close)
        w.notices = []
        w.notice = w.notices.append
        return w

    def test_preview_offers_the_fitting_template_and_switches_an_empty_group(self):
        from PySide6.QtWidgets import QMessageBox
        from game_loop_studio import brief_ui
        w = self.window()
        pid,_ = projects.create_group(w.db,w.home,"纸上花园","新的一批")
        bid = briefs.create(w.db,pid,SFX,source="战斗音效")
        dialog = brief_ui.BriefDialog(w,bid)
        self.addCleanup(dialog.close)
        panel = dialog.flow_panel
        self.assertFalse(panel.isHidden())
        self.assertEqual(panel.use_button.text(),"改用「音频制作」")
        with mock.patch.object(QMessageBox,"question",return_value=QMessageBox.StandardButton.Yes):
            panel.use_button.click()
        self.assertEqual(flows.project_flow(w.db,pid)["stages"][0]["id"],"sound_brief")
        self.assertTrue(panel.isHidden())           # the flow fits now: nothing more to suggest
        self.assertIn("音频制作",w.notices[-1])

    def test_group_with_work_gets_a_new_group_instead(self):
        from PySide6.QtWidgets import QInputDialog
        from game_loop_studio import brief_ui
        w = self.window()
        pid,_ = projects.create_group(w.db,w.home,"纸上花园","杂项")
        item_import.import_items(w.db,pid,[{"id":"X1","title":"别的事"}])
        with store.transaction(w.db):
            w.db.execute("UPDATE work_items SET status='DONE' WHERE project=?",(pid,))
        bid = briefs.create(w.db,pid,SFX,source="战斗音效")
        dialog = brief_ui.BriefDialog(w,bid)
        self.addCleanup(dialog.close)
        with mock.patch.object(QInputDialog,"getText",return_value=("战斗音效",True)):
            dialog.flow_panel.use_button.click()
        moved = briefs.load(w.db,bid)["project"]
        self.assertNotEqual(moved,pid)
        self.assertEqual(flows.project_flow(w.db,moved)["stages"][0]["id"],"sound_brief")
        self.assertEqual(flows.project_flow(w.db,pid)["stages"][0]["id"],"produce")

    def test_design_dialog_applies_a_checked_flow(self):
        from PySide6.QtWidgets import QMessageBox
        from game_loop_studio import assistant
        from game_loop_studio.flow_design_ui import DesignDialog
        w = self.window()
        pid,_ = projects.create_group(w.db,w.home,"纸上花园","网络")
        bid = briefs.create(w.db,pid,NETWORK,source="网络同步")
        with mock.patch.object(assistant,"ask",return_value=json.dumps(GOOD_SPEC)):
            dialog = DesignDialog(w,bid)
            self.addCleanup(dialog.close)
            dialog.future.result(timeout=30)
            dialog.poll()
        self.assertTrue(dialog.apply_button.isEnabled())
        self.assertIn("基础核验",dialog.view.toPlainText())
        folder = Path(dialog.result["folder"])
        with mock.patch.object(QMessageBox,"question",return_value=QMessageBox.StandardButton.Yes):
            dialog.apply_button.click()
        self.assertEqual(flows.project_flow(w.db,pid)["stages"][1]["script"],"scripts/deliverables_check.py")
        self.assertFalse(folder.exists())


class BasicCheckTest(unittest.TestCase):
    def run_check(self, attachments, metadata=None):
        tmp = tempfile.TemporaryDirectory(dir=ROOT/".test-runs")
        self.addCleanup(tmp.cleanup)
        folder = Path(tmp.name)
        files = []
        for name,text in attachments.items():
            path = folder/name
            path.write_text(text,"utf-8")
            files.append(str(path))
        (folder/"input.json").write_text(json.dumps({"stage":"code_check","title":"t","metadata":metadata or {},
            "stage_results":{"code":{"attachments":files}},"previous_result":{}}),"utf-8")
        script = folder/"deliverables_check.py"
        script.write_text((ROOT/"src/game_loop_studio/flow_parts/deliverables_check.py").read_text("utf-8"),"utf-8")
        (folder/"check_sources.json").write_text(json.dumps({"code_check":"code"}),"utf-8")
        subprocess.run([sys.executable,"-I",str(script),"--input",str(folder/"input.json"),
                        "--result-out",str(folder/"result.json")],check=True)
        return json.loads((folder/"result.json").read_text("utf-8"))

    def setUp(self):
        (ROOT/".test-runs").mkdir(exist_ok=True)

    def test_real_deliveries_pass(self):
        result = self.run_check({"net.md":"# 帧同步\n已改成锁步，附自测记录。","state.json":"{\"ok\":true}"})
        self.assertEqual(result["verdict"],"PASS")

    def test_required_files_must_be_nonempty_and_in_the_declared_delivery(self):
        with tempfile.TemporaryDirectory() as directory:
            delivery = Path(directory)
            meta = {"outputs":["proof.md"],"delivery":str(delivery)}
            self.assertEqual(self.run_check({"proof.md":"receipt outside delivery"},meta)["verdict"],"REWORK")
            (delivery/"proof.md").touch()
            self.assertEqual(self.run_check({"proof.md":"receipt outside delivery"},meta)["verdict"],"REWORK")
            (delivery/"proof.md").write_text("actual proof","utf-8")
            self.assertEqual(self.run_check({"summary.md":"production receipt"},meta)["verdict"],"PASS")

    def test_fake_completion_is_sent_back(self):
        self.assertEqual(self.run_check({})["verdict"],"REWORK")
        result = self.run_check({"net.md":"# 帧同步\nTODO 补自测","state.json":"{broken","empty.txt":""})
        self.assertEqual(result["verdict"],"REWORK")
        for words in ("TODO","不是有效 JSON","空文件"):
            self.assertIn(words,result["feedback"])
        result = self.run_check({"net.md":"完成"},{"outputs":["*.patch"]})
        self.assertIn("缺少工作项要求的交付",result["feedback"])


if __name__ == "__main__":
    unittest.main()

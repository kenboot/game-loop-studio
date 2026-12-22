"""The delivery boundary, decided once per task group: who puts the work into the game project and who checks it
in the game. Project-side work never enters the flow, no worker is asked for evidence the group cannot produce, and
a contradiction is named at the start instead of surfacing as a stuck item."""
import json
import re
import os
import tempfile
import time
import unittest
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM","offscreen")

from game_loop_studio import (boundary,briefs,flow_design,group_policy,handoff,item_import,projects,schema,store)
from game_loop_studio.workspaces import git,prepare

ROOT = Path(__file__).resolve().parents[1]



def plain(criteria):
    """The hand-written criteria, without the class tags and the lines the template generates from the fields."""
    return [re.sub(r"^【[^】]+】","",c) for c in criteria if not c.startswith(("【规格】","【听感】"))]

class RulesTest(unittest.TestCase):
    def test_criteria_split_by_boundary(self):
        criteria = ["三张贴图均为 2048×2048 RGBA8",
                    "同屏 200 个水花时记录设备与帧时间",
                    "项目方在 signoff 阶段核对实机证据并签收"]
        self.assertEqual(boundary.split_criteria("files",criteria),(criteria[:1],criteria[1:]))
        self.assertEqual(boundary.split_criteria("integrate",criteria),(criteria[:1],criteria[1:]))

    def test_who_does_a_task(self):
        self.assertTrue(boundary.client_task({"execution_owner":"project"}))
        self.assertTrue(boundary.client_task({"instruction":"项目方在制作与回交阶段读取合入记录，录制实机片段"}))
        self.assertFalse(boundary.client_task({"instruction":"由项目方委托的复核工人按同条件对照数据判断"}))
        self.assertFalse(boundary.client_task({"instruction":"绘制三套云层贴图并导出 PSD"}))
        # Production orders say who signs the result off and who supplies a missing input; neither makes them
        # the project side's work (these three were flagged and would have been frozen by --fix).
        for text in ("按需求单制作 10 组音效。字段定义缺失时由项目方补入本输入包后开工。人工签收阶段由项目方复核成品与定调一致。",
                     "若游戏实画需补齐，由项目方在本任务制作交付阶段先采集并补入原 evidence/，制作人员收到后开工。"
                     "人工签收阶段由项目方对照游戏实画复核，在 project-review 的轮廓确认记录中写明通过的版本、确认人和日期。",
                     "导出 GLB 并写 contact.json。人工签收阶段由项目方复核批准轮廓与成品实测证据。"):
            self.assertFalse(boundary.client_task({"instruction":text},"制作并签收椰壳蟹轮廓稿"),text)
        self.assertTrue(boundary.client_task({"instruction":"制作完成后由项目方在游戏内录制实机片段并签收"}))
        self.assertTrue(boundary.client_task({},"项目方在游戏内验收"))
        # A stated executor beats the wording either way; a confirmed `executor` beats an older execution_owner.
        recording = "项目方在构建里触发铃声并录制实机片段"
        self.assertEqual(boundary.ownership({"instruction":recording}),("工单写的是「项目方在构建里触发」",False))
        self.assertEqual(boundary.ownership({"instruction":recording,"executor":"workbench"}),("",True))
        self.assertEqual(boundary.ownership({"executor":"project"})[1],True)
        self.assertEqual(boundary.ownership({"execution_owner":"project","executor":"workbench"}),("",True))
        self.assertIn('"executor"',briefs.PLANNER)
        self.assertNotIn("项目方负责的制作与取证也要安排执行阶段",briefs.PLANNER)
        self.assertEqual(boundary.goal_claim("交付可商用贴图。游戏接入、调参和游戏内验收由项目方执行。3D 模型不在范围"),
                         "游戏接入、调参和游戏内验收由项目方执行")
        self.assertEqual(boundary.goal_claim("交付可商用贴图，项目方负责报价审批"),"")

    def test_flow_designer_no_longer_invents_project_stages(self):
        self.assertNotIn("项目方负责的接入、取证和归档也要有执行阶段",flow_design.PRINCIPLES)
        self.assertIn("不要设计由项目方执行的阶段",flow_design.PRINCIPLES)


class Case(unittest.TestCase):
    def setUp(self):
        (ROOT/".test-runs").mkdir(exist_ok=True)
        tmp = tempfile.TemporaryDirectory(dir=ROOT/".test-runs")
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)/"studio"
        self.outside = Path(tmp.name)
        self.db = schema.init(self.home)
        self.addCleanup(self.db.close)
        self.pid,_ = projects.create_from_template(self.db,self.home,"audio_production","港口音效")
        for draft in briefs.pending(self.db,self.pid):
            briefs.discard(self.db,draft["id"])

    def repo(self):
        path = self.outside/"game"
        path.mkdir(exist_ok=True)
        git(path,"init","-q")
        git(path,"config","user.name","Studio Test")
        git(path,"config","user.email","studio@example.invalid")
        (path/"README.md").write_text("game","utf-8")
        git(path,"add","README.md")
        git(path,"commit","-qm","baseline")
        return path

    def brief(self, *tasks, goal=""):
        doc = {"title":"港口","tasks":list(tasks)}
        if goal:
            doc["goal"] = goal
        return briefs.create(self.db,self.pid,json.dumps(doc,ensure_ascii=False))

    def issues(self, bid, level=None):
        return [i for i in json.loads(briefs.load(self.db,bid)["issues"]) if level is None or i["level"]==level]


AUDIO = {"audio":{"channels":1,"min_sec":0.1,"max_sec":2}}


class FilesGroupTest(Case):
    def setUp(self):
        super().setUp()
        group_policy.set_delivery(self.db,self.home,self.pid,group_policy.FILES)

    def test_project_side_work_leaves_the_brief_and_reaches_the_report(self):
        bid = self.brief(
            {"id":"BELL","title":"港口铃声","acceptance":["清脆、有金属余韵","进游戏后在码头场景实机试听无爆音"],"metadata":AUDIO},
            {"id":"INGAME","title":"游戏内实机验收","instruction":"项目方在构建里触发铃声并录制实机片段，签收后归档",
             "executor":"project","acceptance":["实机片段完整"],"metadata":AUDIO},
            {"id":"MIX","title":"混音版本","depends_on":["INGAME"],"acceptance":["响度一致"],"metadata":AUDIO})
        self.assertFalse([i for i in self.issues(bid,"error")])
        plan = {r["id"]:r for r in json.loads(briefs.load(self.db,bid)["plan"])}
        self.assertNotIn("INGAME",plan)
        self.assertEqual(plan["MIX"]["depends_on"],[])
        self.assertEqual(plain(plan["BELL"]["metadata"]["acceptance"]),["清脆、有金属余韵"])
        self.assertEqual(plan["BELL"]["metadata"]["after_delivery"],["进游戏后在码头场景实机试听无爆音"])
        briefs.confirm(self.db,bid)
        self.assertEqual(self.db.execute("SELECT count(*) FROM work_items WHERE project=?",(self.pid,)).fetchone()[0],2)
        self.assertEqual(self.db.execute("SELECT delivery_mode FROM projects WHERE id=?",(self.pid,)).fetchone()[0],"files")
        report = handoff.markdown(handoff.build(self.db,self.home,self.pid))
        self.assertIn("## 交付后由项目方完成",report)
        self.assertIn("游戏内实机验收",report)
        self.assertIn("进游戏后在码头场景实机试听无爆音",report)

    def test_worded_like_project_work_stays_in_the_brief_until_someone_says(self):
        bid = self.brief({"id":"INGAME","title":"游戏内实机验收","instruction":"项目方在构建里触发铃声并录制实机片段",
                          "acceptance":["实机片段完整"],"metadata":AUDIO})
        plan = {r["id"]:r for r in json.loads(briefs.load(self.db,bid)["plan"])}
        self.assertIn("INGAME",plan)
        self.assertTrue(any("executor" in i["message"] for i in self.issues(bid,"warn")))

    def test_stated_project_work_is_frozen_by_fix(self):
        item_import.import_items(self.db,self.pid,[{"id":"TASK10-07","title":"实机验收","acceptance":["三个角色实机证据齐全"],
            "metadata":{**AUDIO,"executor":"project","instruction":"逐角色录制实机片段"}}])
        iid = self.db.execute("SELECT id FROM work_items WHERE external_id='TASK10-07'").fetchone()[0]
        store.open_decision(self.db,iid,"WORKER_QUESTION","缺少 SAMPLE-A_实机验收.md")
        problems = boundary.group_problems(self.db,self.pid)
        self.assertTrue(any(level=="error" and "TASK10-07" in message for level,message in problems),problems)
        from game_loop_studio.diagnosis import project_actions
        from game_loop_studio.flows import project_flow
        flow = project_flow(self.db,self.pid)
        actions = project_actions(self.db,self.pid,{s["id"]:s for s in flow["stages"]},[],{})
        self.assertTrue(any(a.kind=="boundary" for a in actions))
        done = boundary.fix(self.db,self.pid)
        self.assertTrue(any("TASK10-07" in line for line in done))
        row = self.db.execute("SELECT status,metadata FROM work_items WHERE id=?",(iid,)).fetchone()
        self.assertEqual(row["status"],"FROZEN")
        self.assertIn("项目方待办：实机验收",json.loads(row["metadata"])["after_delivery"])
        self.assertFalse(self.db.execute("SELECT 1 FROM decisions WHERE item=? AND resolved IS NULL",(iid,)).fetchone())
        self.assertFalse([p for p in boundary.group_problems(self.db,self.pid) if p[0]=="error"])

    def test_a_reading_of_the_wording_is_confirmed_before_anything_is_frozen(self):
        item_import.import_items(self.db,self.pid,[
            {"id":"TASK10-07","title":"实机验收","acceptance":["三个角色片段齐全"],
             "metadata":{**AUDIO,"instruction":"项目方在制作与回交阶段读取合入记录，逐角色录制实机片段"}},
            {"id":"TASK10-08","title":"录制动作参考","acceptance":["参考齐全"],
             "metadata":{**AUDIO,"instruction":"项目方使用动捕设备录制参考后交给工人整理"}}])
        problems = boundary.group_problems(self.db,self.pid)
        self.assertFalse([p for p in problems if p[0]=="error"],problems)
        self.assertTrue(any(level=="warn" and "TASK10-07" in m and "--owner" in m for level,m in problems),problems)
        self.assertEqual(boundary.fix(self.db,self.pid),[])
        status = lambda x:self.db.execute("SELECT status FROM work_items WHERE external_id=?",(x,)).fetchone()[0]
        self.assertEqual(status("TASK10-07"),"QUEUED")
        from game_loop_studio.diagnosis import project_actions
        from game_loop_studio.flows import project_flow
        flow = project_flow(self.db,self.pid)
        actions = project_actions(self.db,self.pid,{s["id"]:s for s in flow["stages"]},[],{})
        self.assertTrue(any(a.kind=="boundary" and "待确认归属" in a.title for a in actions),actions)
        done = boundary.set_owner(self.db,self.pid,{"TASK10-07":"project","TASK10-08":"workbench"})
        self.assertEqual(status("TASK10-07"),"FROZEN")
        self.assertEqual(status("TASK10-08"),"QUEUED")
        self.assertTrue(any("TASK10-07 已冻结" in line for line in done),done)
        self.assertFalse(boundary.unconfirmed(self.db,self.pid))
        self.assertFalse(boundary.group_problems(self.db,self.pid))
        with self.assertRaisesRegex(ValueError,"project"):
            boundary.set_owner(self.db,self.pid,{"TASK10-08":"someone"})

    def test_settings_dialog_names_each_contradiction_and_confirms_ownership(self):
        from unittest import mock
        from PySide6.QtCore import Qt
        from PySide6.QtWidgets import QApplication,QMessageBox,QWidget
        from game_loop_studio import group_settings_ui
        app = QApplication.instance() or QApplication([])
        item_import.import_items(self.db,self.pid,[
            {"id":"TASK10-06","title":"合入记录","acceptance":["记录齐全"],
             "metadata":{**AUDIO,"executor":"project","instruction":"合入游戏工程并写记录"}},
            {"id":"TASK10-07","title":"实机验收","acceptance":["三个角色片段齐全"],
             "metadata":{**AUDIO,"instruction":"项目方在制作与回交阶段读取合入记录，逐角色录制实机片段"}}])
        window = QWidget()
        window.db,window.home,window.pid = self.db,self.home,self.pid
        window.project_title = lambda:"港口音效"
        dlg = group_settings_ui.GroupSettingsDialog(window,self.pid)
        self.addCleanup(dlg.deleteLater)
        listed = [dlg.conflict_list.item(n).text() for n in range(dlg.conflict_list.count())]
        self.assertTrue(any(t.startswith("错误：TASK10-06") and "按边界处理" in t and "--fix" not in t for t in listed),listed)
        self.assertFalse(any("TASK10-07" in t for t in listed),listed)
        self.assertEqual(dlg.guess_list.count(),1)
        self.assertFalse(dlg.guess_box.isHidden())
        status = lambda x:self.db.execute("SELECT status FROM work_items WHERE external_id=?",(x,)).fetchone()[0]
        with mock.patch.object(QMessageBox,"question",return_value=QMessageBox.StandardButton.Yes), \
             mock.patch.object(QMessageBox,"information"):
            dlg.fix_conflicts()
            self.assertEqual(status("TASK10-06"),"FROZEN")
            self.assertEqual(status("TASK10-07"),"QUEUED")        # 「按边界处理」 never acts on a reading
            dlg.guess_list.item(0).setCheckState(Qt.CheckState.Checked)
            dlg.confirm_owner("workbench")
        self.assertEqual(status("TASK10-07"),"QUEUED")
        self.assertTrue(dlg.conflicts.isHidden())
        self.assertTrue(any("TASK10-06" in line for line in dlg.fixed) and any("TASK10-07" in line for line in dlg.fixed))
        app.processEvents()

    def test_art_workspace_alone_is_not_a_game_project(self):
        with store.transaction(self.db):
            self.db.execute("UPDATE projects SET delivery_mode=NULL WHERE id=?",(self.pid,))
        flow = {"workspaces":{"supplier":{"path":str(self.outside),"access":"write"}},"stages":[]}
        self.assertEqual(boundary.inferred(self.db,self.pid,flow),"files")
        self.assertEqual(group_policy.settings(self.db,self.pid)["mode"],"files")
        self.assertTrue(any("没有明确交付边界" in m for _,m in boundary.group_problems(self.db,self.pid)))
        boundary.settle(self.db,self.pid)
        self.assertFalse(any("没有明确交付边界" in m for _,m in boundary.group_problems(self.db,self.pid)))


class IntegrateGroupTest(Case):
    def setUp(self):
        super().setUp()
        self.game = self.repo()
        self.db.execute("UPDATE projects SET delivery_mode='integrate' WHERE id=?", (self.pid,))

    def test_legacy_group_may_handoff_project_side_work(self):
        bid = self.brief({"id":"BELL","title":"港口铃声","acceptance":["清脆"],"metadata":AUDIO},
                         goal="交付可商用音效。游戏接入、调参和游戏内验收由项目方执行。")
        self.assertFalse(any("由项目方执行" in e["message"] for e in self.issues(bid,"error")))
        self.assertEqual(boundary.mode(self.db,self.pid),"files")

    def test_switching_to_files_hands_project_work_over_instead_of_finishing_it(self):
        item_import.import_items(self.db,self.pid,[
            {"id":"BELL","title":"港口铃声","acceptance":["清脆"],"metadata":AUDIO},
            {"id":"ENGINE","title":"工程接入与终审","acceptance":["游戏内无爆音"],
             "metadata":{**AUDIO,"execution_owner":"project"},"stage":"asset_produce"}])
        ids = dict(self.db.execute("SELECT external_id,id FROM work_items WHERE project=?",(self.pid,)))
        messages = boundary.switch(self.db,self.home,self.pid,group_policy.FILES)
        self.assertTrue(any("ENGINE 已冻结" in m for m in messages),messages)
        engine = self.db.execute("SELECT status,metadata FROM work_items WHERE id=?",(ids["ENGINE"],)).fetchone()
        self.assertEqual(engine["status"],"FROZEN")
        self.assertIn("项目方待办：工程接入与终审",json.loads(engine["metadata"])["after_delivery"])
        self.assertEqual(self.db.execute("SELECT status FROM work_items WHERE id=?",(ids["BELL"],)).fetchone()[0],"QUEUED")
        self.assertEqual(boundary.mode(self.db,self.pid),"files")
        self.assertFalse([p for p in boundary.group_problems(self.db,self.pid) if p[0]=="error"])

    def test_switching_to_files_waits_for_unconfirmed_readings(self):
        item_import.import_items(self.db,self.pid,[
            {"id":"REC","title":"实机录制","acceptance":["片段齐全"],
             "metadata":{**AUDIO,"instruction":"项目方在构建里触发铃声并录制实机片段"}}])
        with self.assertRaisesRegex(ValueError,"REC"):
            boundary.switch(self.db,self.home,self.pid,group_policy.FILES)
        self.assertEqual(boundary.mode(self.db,self.pid),"files")
        messages = boundary.set_owner(self.db,self.pid,{"REC":"project"})
        messages += boundary.switch(self.db,self.home,self.pid,group_policy.FILES)
        self.assertTrue(any("REC 已冻结" in m for m in messages),messages)

    def test_in_game_criteria_move_to_project_side(self):
        bid = self.brief({"id":"BELL","title":"港口铃声","metadata":AUDIO,
                          "acceptance":["清脆","进游戏后在码头场景实机试听无爆音","项目方在 signoff 阶段签收"]})
        plan = json.loads(briefs.load(self.db,bid)["plan"])[0]["metadata"]
        self.assertEqual(plain(plan["acceptance"]),["清脆"])
        self.assertEqual(plan["after_delivery"],["进游戏后在码头场景实机试听无爆音","项目方在 signoff 阶段签收"])


class OwnCopyTest(Case):
    def test_legacy_copy_cannot_be_created_even_with_a_clean_repo(self):
        game = self.repo()
        flow = {"id":"vfx","workspaces":{"game":{"path":str(game),"git_write":True}}}
        with self.assertRaisesRegex(ValueError,"项目侧"):
            prepare(self.home,flow,{"id":"game_produce","workdir":"game"},self.home)
        self.assertFalse((game.parent/".gls-worktrees").exists())


if __name__ == "__main__":
    unittest.main()

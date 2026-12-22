import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM","offscreen")

from game_loop_studio import briefs,flows,packs,projects,schema,store

ROOT = Path(__file__).resolve().parents[1]

JSON_BRIEF = json.dumps({"title":"储备","goal":"六版储备","tasks":[
    {"id":"A1","title":"测潮尺","instruction":"做","acceptance":["可查"],"stage":"produce"},
    {"id":"A2","title":"岸标","instruction":"做","acceptance":["可查"]},
    {"id":"B1","title":"测绘架","instruction":"做","acceptance":["可查"],"depends_on":["A1"]},
    {"id":"C","title":"沉船","subtasks":[{"id":"C1","title":"门框","instruction":"做","acceptance":["可查"]},
                                       {"id":"C2","title":"粮箱","instruction":"做","acceptance":["可查"]}]}]},ensure_ascii=False)


class BriefEditTest(unittest.TestCase):
    def setUp(self):
        (ROOT/".test-runs").mkdir(exist_ok=True)
        self.tmp = tempfile.TemporaryDirectory(dir=ROOT/".test-runs")
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name)/"studio"
        self.db = schema.init(self.home)
        self.addCleanup(self.db.close)
        self.pid = projects.create_project(self.db,self.home,"游戏 · 储备")
        self.stages = [s["id"] for s in flows.project_flow(self.db,self.pid)["stages"]]

    def plan(self, bid):
        return {r["id"]:r for r in json.loads(briefs.load(self.db,bid)["plan"])}

    def test_top_level_json_task_is_edited_in_place(self):
        bid = briefs.create(self.db,self.pid,JSON_BRIEF)
        review = self.stages[1]
        rows,issues = briefs.edit_task(self.db,bid,"B1",stage=review,depends_on=[["A1",review],["A2","DONE"]])
        plan = self.plan(bid)
        self.assertEqual(plan["B1"]["stage"],review)
        self.assertEqual(plan["B1"]["depends_on"],[["A1",review],["A2","DONE"]])
        raw = json.loads(briefs.load(self.db,bid)["raw"])
        self.assertEqual(raw["goal"],"六版储备")              # the rest of the source is kept as written
        self.assertIn("subtasks",raw["tasks"][3])
        self.assertFalse(briefs.has_errors(issues))
        briefs.edit_task(self.db,bid,"A1",stage=None,depends_on=[])
        self.assertNotIn("stage",self.plan(bid)["A1"])        # back to the entry stage

    def test_subtasks_and_other_formats_become_explicit_json(self):
        bid = briefs.create(self.db,self.pid,JSON_BRIEF)
        briefs.edit_task(self.db,bid,"C2",depends_on=[["B1","DONE"]])
        plan = self.plan(bid)
        self.assertEqual(plan["C2"]["depends_on"],[["B1","DONE"]])
        self.assertEqual(set(plan),{"A1","A2","B1","C1","C2"})
        md = briefs.create(self.db,self.pid,"# 清单\n\n- 甲：做甲\n- 乙：做乙\n")
        first,second = list(self.plan(md))
        briefs.edit_task(self.db,md,second,depends_on=[[first,"DONE"]])
        row = briefs.load(self.db,md)
        self.assertEqual(row["source_format"],"json")
        self.assertIn("已转为 JSON",row["note"])
        self.assertEqual(self.plan(md)[second]["depends_on"],[[first,"DONE"]])

    def test_local_edits_keep_invalid_rows_unresolved_dependencies_and_generated_ids(self):
        samples = {
            "yaml":"tasks:\n  - 标题: 封面\n  - 编号: B\n    标题: 印刷\n    前置: 版权批准\n  - 编号: C",
            "json":json.dumps({"items":[{"标题":"封面"},{"编号":"B","标题":"印刷","前置":"版权批准"},{"编号":"C"}]}),
            "csv":"编号,标题,前置\n,封面,\nB,印刷,版权批准\nC,,",
        }
        for fmt,raw in samples.items():
            with self.subTest(fmt=fmt):
                bid = briefs.create(self.db,self.pid,raw,filename="任务书."+fmt)
                original = briefs.load(self.db,bid)
                cover = next(r["id"] for r in json.loads(original["plan"]) if r["title"]=="封面")
                rows,issues = briefs.edit_task(self.db,bid,cover,stage="review")
                updated = briefs.load(self.db,bid)
                self.assertTrue(briefs.has_errors(issues))
                self.assertEqual({i["task"] for i in issues if i["level"]=="error"},{"B","C"})
                self.assertEqual(json.loads(original["generated_ids"]),json.loads(updated["generated_ids"]))
                self.assertEqual(json.loads(updated["raw"])["tasks"][-1]["编号"],"C")
                self.assertEqual(self.plan(bid)["B"]["depends_on"],[["版权批准","DONE"]])
                with self.assertRaisesRegex(ValueError,"仍有错误"):
                    briefs.confirm(self.db,bid)

    def test_nested_override_only_changes_selected_leaf(self):
        raw = {"tasks":[{"id":"ROOT","title":"批次","subtasks":[{"id":"A","title":"封面"},
              {"id":"B","title":"印刷"},{"id":"C","title":"装订","前置":"外审"}]}]}
        bid = briefs.create(self.db,self.pid,json.dumps(raw))
        _,issues = briefs.edit_task(self.db,bid,"B",stage="review",depends_on=[])
        plan = self.plan(bid)
        self.assertEqual(plan["B"]["depends_on"],[])
        self.assertEqual(plan["C"]["depends_on"],[["外审","DONE"],["B","DONE"]])
        self.assertTrue(briefs.has_errors(issues))
        after = json.loads(briefs.load(self.db,bid)["raw"])["tasks"][0]["subtasks"]
        self.assertEqual(after[0],raw["tasks"][0]["subtasks"][0])
        self.assertEqual(after[2],raw["tasks"][0]["subtasks"][2])

    def test_bad_edits_show_up_as_errors_and_stale_edits_are_refused(self):
        bid = briefs.create(self.db,self.pid,JSON_BRIEF)
        _,issues = briefs.edit_task(self.db,bid,"A1",depends_on=[["B1","DONE"]])
        self.assertTrue(any("循环" in i["message"] for i in issues))
        with self.assertRaises(ValueError):
            briefs.edit_task(self.db,bid,"A1",depends_on=[],expected=0.5)
        with self.assertRaises(ValueError):
            briefs.edit_task(self.db,bid,"NOPE",depends_on=[])

    def test_planning_can_be_undone(self):
        bid = briefs.create(self.db,self.pid,JSON_BRIEF)
        with self.assertRaises(ValueError):
            briefs.restore_prior(self.db,bid)
        before = briefs.load(self.db,bid)["raw"]
        self.db.execute("UPDATE briefs SET prior_raw=? WHERE id=?",(before,bid))
        briefs.revise(self.db,bid,'{"tasks":[{"id":"X","title":"规划后","instruction":"做","acceptance":["可查"]}]}')
        briefs.restore_prior(self.db,bid)
        row = briefs.load(self.db,bid)
        self.assertEqual(row["raw"],before)
        self.assertIsNone(row["prior_raw"])
        self.assertIn("恢复",row["note"])


class BriefDialogTest(unittest.TestCase):
    def test_cooling_planners_stay_visible_and_recover_in_place(self):
        from game_loop_studio import brief_ui,health
        from game_loop_studio.ui import Window
        with tempfile.TemporaryDirectory(dir=ROOT/".test-runs") as name:
            w = Window(Path(name))
            try:
                bid = briefs.create(w.db,w.pid,JSON_BRIEF)
                wid = w.db.execute("SELECT id FROM workers WHERE backend='codex'").fetchone()[0]
                w.db.execute("UPDATE workers SET role='PRIMARY',cooldown=?,error='服务商限流' WHERE id=?",(time.time()+600,wid))
                dialog = brief_ui.BriefDialog(w,bid)
                dialog.planner.setCurrentIndex(dialog.planner.findData(wid))
                self.assertIn("冷却至",dialog.planner.currentText())
                self.assertFalse(dialog.plan_button.isEnabled())
                w.db.execute("UPDATE workers SET error=? WHERE id=?",
                    ("启动失败：Codex 命令进程未启动：registered Core launch requires an installed app",wid))
                dialog.refresh_planners()
                self.assertTrue(dialog.plan_button.isEnabled())
                self.assertIn("可做文本规划",dialog.planner.currentText())
                state,detail = health.subscription_states(w.db,w.db.execute("SELECT * FROM workers"))["Codex"]
                self.assertEqual(state,"冷却中")
                self.assertIn("启动失败",detail)
                w.db.execute("UPDATE workers SET capacity=1 WHERE id=?",(wid,))
                now=time.time()
                w.db.execute("""INSERT INTO executions(worker,backend,model,started,updated,activity,source_dir)
                                VALUES(?,'codex','',?,?,'试调用','probe')""",(wid,now,now))
                dialog.refresh_planners()
                self.assertIn("并发已满",dialog.planner.currentText())
                self.assertFalse(dialog.plan_button.isEnabled())
                w.db.execute("UPDATE workers SET capacity=2 WHERE id=?",(wid,))
                dialog.refresh_planners()
                self.assertTrue(dialog.plan_button.isEnabled())
                self.assertIn("全工作台 1/2",dialog.planner.toolTip())
                self.assertIn("试调用 #",dialog.planner.toolTip())
                w.db.execute("UPDATE executions SET finished=? WHERE worker=?",(now,wid))
                w.db.execute("UPDATE workers SET cooldown=0 WHERE id=?",(wid,))
                dialog.refresh_planners()
                self.assertEqual(dialog.planner.currentData(),wid)
                self.assertTrue(dialog.plan_button.isEnabled())
            finally:
                w.close()

    @classmethod
    def setUpClass(cls):
        from PySide6.QtWidgets import QApplication
        cls.app = QApplication.instance() or QApplication([])

    def settle(self, seconds=0.3):
        end = time.monotonic()+seconds
        while time.monotonic()<end:
            self.app.processEvents()
            time.sleep(0.01)

    def test_editing_one_stage_cannot_turn_an_invalid_yaml_brief_green(self):
        from PySide6.QtWidgets import QDialog,QWidget
        from game_loop_studio import brief_ui
        with tempfile.TemporaryDirectory(dir=ROOT/".test-runs") as folder:
            w = QWidget()
            w.home = Path(folder)
            w.db = schema.init(w.home)
            try:
                pid = projects.create_project(w.db,w.home,"制作")
                raw = "tasks:\n  - {id: A, title: 封面}\n  - {id: B, title: 印刷, 前置: 外审}\n  - {id: C}"
                bid = briefs.create(w.db,pid,raw,filename="稿件.yaml")
                dialog = brief_ui.BriefDialog(w,bid)
                self.assertFalse(dialog.confirm_button.isEnabled())
                def choose(editor):
                    editor.stage.setCurrentIndex(editor.stage.findData("review"))
                    return QDialog.DialogCode.Accepted
                with mock.patch.object(brief_ui.TaskEditor,"exec",choose):
                    dialog.task_button.click()
                self.assertEqual(dialog.rows[0]["stage"],"review")
                self.assertFalse(dialog.confirm_button.isEnabled())
                self.assertIn("外审",dialog.notes.toPlainText())
                self.assertIn("C：缺少标题",dialog.notes.toPlainText())
                self.assertIn("有错误",dialog.banner_title.text())
                self.assertEqual(w.db.execute("SELECT count(*) FROM work_items").fetchone()[0],0)
                dialog.done(0)
            finally:
                w.db.close()

    def test_planning_feedback_undo_and_task_editor(self):
        from PySide6.QtWidgets import QDialog,QMessageBox
        from game_loop_studio import brief_ui
        from game_loop_studio.ui import Window
        with tempfile.TemporaryDirectory(dir=ROOT/".test-runs") as name:
            w = Window(Path(name))
            try:
                w.error = self.fail
                pid = projects.create_project(w.db,w.home,"游戏 · 储备")
                w.project_list(pid)
                bid = briefs.create(w.db,pid,JSON_BRIEF)
                w.db.execute("UPDATE workers SET role='PRIMARY' WHERE backend='codex'")
                dialog = brief_ui.BriefDialog(w,bid)
                self.assertEqual(dialog.plan_button.text(),"AI 重新规划整份")
                self.assertIn("整份任务书（5 项",dialog.plan_button.toolTip())

                def fake_plan(home,brief,worker,expected=None):
                    db = store.connect(home)
                    try:
                        with store.transaction(db):
                            db.execute("UPDATE briefs SET prior_raw=raw WHERE id=?",(brief,))
                        briefs.revise(db,brief,json.dumps({"tasks":[{"id":"A1","title":"测潮尺","instruction":"做","acceptance":["可查"]},
                            {"id":"N1","title":"新增","instruction":"做","acceptance":["可查"]}]},ensure_ascii=False))
                    finally:
                        db.close()
                    return True,"Codex 已规划为 2 项，请核对后确认"
                asked = []
                with mock.patch.object(brief_ui.briefs,"plan_with_agent",side_effect=fake_plan), \
                        mock.patch.object(QMessageBox,"question",side_effect=lambda *a,**k:asked.append(a[2]) or QMessageBox.StandardButton.Yes):
                    dialog.planner.setEnabled(True)
                    dialog.plan()
                    self.assertIn("整份任务书（当前 5 项",asked[0])
                    self.assertFalse(dialog.banner.isHidden())
                    dialog.future.result(timeout=10)
                    dialog.poll()
                self.assertIn("✓",dialog.banner_title.text())
                self.assertIn("原 5 项 → 现 2 项",dialog.banner_text.text())
                self.assertIn("新增 N1",dialog.banner_text.text())
                self.assertFalse(dialog.undo_button.isHidden())
                notices = []
                with mock.patch.object(w,"notice",side_effect=lambda message,*a,**k:notices.append(message)):
                    w.check_planning()
                self.assertTrue(any("已规划为 2 项" in n for n in notices))
                dialog.undo_button.click()
                self.assertEqual(len(dialog.rows),5)

                with mock.patch.object(brief_ui.briefs,"plan_with_agent",return_value=(False,"规划未完成（TIMEOUT）：超时")), \
                        mock.patch.object(QMessageBox,"question",return_value=QMessageBox.StandardButton.Yes):
                    dialog.plan()
                    dialog.future.result(timeout=10)
                    dialog.poll()
                self.assertIn("没有完成",dialog.banner_title.text())
                self.assertIn("原草稿已保留",dialog.banner_text.text())

                dialog.grid.selectRow(next(i for i,r in enumerate(dialog.rows) if r["id"]=="B1"))
                self.assertTrue(dialog.task_button.isEnabled())
                review = [s["id"] for s in flows.project_flow(w.db,pid)["stages"]][1]
                def choose(editor):
                    self.assertEqual(editor.grid.rowCount(),4)  # the other four tasks of the brief
                    return QDialog.DialogCode.Accepted
                with mock.patch.object(brief_ui.TaskEditor,"exec",choose), \
                        mock.patch.object(brief_ui.TaskEditor,"result_values",return_value=(review,[["A2","DONE"]])):
                    dialog.task_button.click()
                b1 = next(r for r in dialog.rows if r["id"]=="B1")
                self.assertEqual((b1["stage"],b1["depends_on"]),(review,[["A2","DONE"]]))
                self.assertIn("已修改 B1",dialog.banner_title.text())
                dialog.timer.stop()
                dialog.done(0)
            finally:
                w.close()

    def test_task_editor_reads_and_returns_choices(self):
        from game_loop_studio.brief_ui import TaskEditor
        flow = {"stages":[{"id":"make","name":"制作","kind":"agent"},{"id":"check","name":"校验","kind":"script"},
                          {"id":"done","name":"完成","kind":"terminal"}],"entry":"make"}
        task = {"id":"B","title":"乙","depends_on":[["A","check"]],"stage":"check"}
        rows = [{"id":"A","title":"甲"},task]
        editor = TaskEditor(None,task,rows,flow,[("OLD","已有工作")],False)
        self.assertEqual(editor.result_values(),("check",[["A","check"]]))
        self.assertEqual(editor.grid.rowCount(),2)
        from PySide6.QtCore import Qt
        editor.grid.item(1,0).setCheckState(Qt.CheckState.Checked)
        editor.stage.setCurrentIndex(0)
        self.assertEqual(editor.result_values(),(None,[["A","check"],["OLD","DONE"]]))
        locked = TaskEditor(None,task,rows,flow,[],True)
        self.assertFalse(locked.stage.isEnabled())
        task = {"id":"B","title":"乙","stage":"done","depends_on":[["A","check"],["A","make"],["外审","缺失阶段"]]}
        problem = TaskEditor(None,task,rows,flow,[],False)
        self.assertEqual(problem.result_values(),("done",task["depends_on"]))
        self.assertEqual(problem.grid.item(2,2).text(),"待修正")


if __name__ == "__main__":
    unittest.main()

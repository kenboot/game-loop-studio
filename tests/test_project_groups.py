import json
import os
import tempfile
import time
import unittest
from contextlib import closing
from pathlib import Path
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM","offscreen")

from game_loop_studio import flows,insights,item_import,packs,projects,schema,store
from game_loop_studio.store import transaction

ROOT = Path(__file__).resolve().parents[1]


class ProjectGroupTest(unittest.TestCase):
    def setUp(self):
        (ROOT/".test-runs").mkdir(exist_ok=True)
        self.tmp = tempfile.TemporaryDirectory(dir=ROOT/".test-runs")
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name)/"studio"
        self.db = schema.init(self.home)
        self.addCleanup(self.db.close)

    def test_names_split_into_project_and_task_group(self):
        self.assertEqual(store.split_name("纸上花园 · ICON-A"),("纸上花园","ICON-A"))
        self.assertEqual(store.split_name("本地演练"),("本地演练","本地演练"))
        self.assertEqual(store.group_label("纸上花园 · ICON-A"),"ICON-A")
        pid = packs.demo(self.db,self.home)
        self.assertEqual(self.db.execute("SELECT umbrella FROM projects WHERE id=?",(pid,)).fetchone()[0],"本地演练")

    def test_legacy_rows_get_a_project_on_upgrade(self):
        pid = projects.create_project(self.db,self.home,"纸上花园 · ICON-A")
        self.db.execute("UPDATE projects SET umbrella=NULL")
        self.db.close()
        self.db = schema.init(self.home)
        self.addCleanup(self.db.close)
        self.assertEqual(self.db.execute("SELECT umbrella FROM projects WHERE id=?",(pid,)).fetchone()[0],"纸上花园")

    def test_create_groups_from_blank_template_and_copy(self):
        first,_ = projects.create_group(self.db,self.home,"纸上花园","ICON-A")
        second,examples = projects.create_group(self.db,self.home,"纸上花园","主菜单",("template","ui_art_landing"))
        third,_ = projects.create_group(self.db,self.home,"纸上花园","ICON-B",("copy",second))
        rows = {r["id"]:r for r in self.db.execute("SELECT * FROM projects")}
        self.assertEqual({rows[p]["umbrella"] for p in (first,second,third)},{"纸上花园"})
        self.assertEqual(rows[third]["name"],"纸上花园 · ICON-B")
        self.assertGreater(examples,0)
        copied,source = flows.project_flow(self.db,third),flows.project_flow(self.db,second)
        self.assertEqual([s["id"] for s in copied["stages"]],[s["id"] for s in source["stages"]])
        self.assertNotEqual(rows[third]["flow_key"],rows[second]["flow_key"])
        self.assertFalse(self.db.execute("SELECT 1 FROM work_items WHERE project=?",(third,)).fetchone())
        for bad in (("","x"),("a · b","x"),("游戏","")):
            with self.assertRaises(ValueError):
                projects.create_group(self.db,self.home,*bad)
        with self.assertRaisesRegex(ValueError,"已有任务组"):
            projects.create_group(self.db,self.home,"纸上花园","ICON-A")
        self.assertEqual(store.rename_umbrella(self.db,"纸上花园","Paper Garden"),3)


class MoveBriefTest(unittest.TestCase):
    def setUp(self):
        (ROOT/".test-runs").mkdir(exist_ok=True)
        self.tmp = tempfile.TemporaryDirectory(dir=ROOT/".test-runs")
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name)/"studio"
        self.db = schema.init(self.home)
        self.addCleanup(self.db.close)

    def test_draft_moves_to_another_group_and_is_rechecked_there(self):
        from game_loop_studio import briefs
        wrong,_ = projects.create_group(self.db,self.home,"纸上花园","ICON-A")
        item_import.import_items(self.db,wrong,[{"id":"R01","title":"已有工作"}])
        with transaction(self.db):
            self.db.execute("""INSERT INTO review_assignments(project,stage,workers) VALUES(?,?,?)""",
                            (wrong,"review",'["codex"]'))
        right,_ = projects.create_group(self.db,self.home,"纸上花园","储备",("copy",wrong))
        self.assertEqual(self.db.execute("SELECT workers FROM review_assignments WHERE project=?",(right,)).fetchone()[0],'["codex"]')
        raw = '{"title":"储备","tasks":[{"id":"D1","title":"甲","instruction":"做甲","acceptance":["可查"]},'              '{"id":"D2","title":"乙","instruction":"做乙","acceptance":["可查"],"depends_on":["D1"]},'              '{"id":"R01","title":"同号","instruction":"与 ICON-A 的 R01 同号","acceptance":["可查"]}]}'
        bid = briefs.create(self.db,wrong,raw,source="agent")
        self.assertIn("R01",json.loads(briefs.load(self.db,bid)["review_base"]))
        tasks,issues = briefs.move(self.db,bid,right)
        row = briefs.load(self.db,bid)
        self.assertEqual(row["project"],right)
        self.assertEqual([t["id"] for t in tasks],["D1","D2","R01"])
        self.assertEqual(json.loads(row["review_base"]),{})  # R01 is new in the right group, not an update
        self.assertFalse(briefs.has_errors(issues))
        moved = [r[0] for r in self.db.execute("SELECT project FROM events WHERE kind='BRIEF' AND message LIKE '%移%'")]
        self.assertEqual(sorted(moved),sorted([wrong,right]))
        self.assertEqual(briefs.move(self.db,bid,right)[0],tasks)
        with self.assertRaises(ValueError):
            briefs.move(self.db,bid,9999)
        briefs.confirm(self.db,bid)
        self.assertEqual(self.db.execute("SELECT count(*) FROM work_items WHERE project=?",(right,)).fetchone()[0],3)
        self.assertEqual(self.db.execute("SELECT count(*) FROM work_items WHERE project=?",(wrong,)).fetchone()[0],1)
        with self.assertRaises(ValueError):
            briefs.move(self.db,bid,wrong)

    def test_older_saved_answers_are_rebound_without_opening_the_dialog(self):
        from game_loop_studio import briefs
        source,_ = projects.create_group(self.db,self.home,"书","初稿")
        target,_ = projects.create_group(self.db,self.home,"书","定稿")
        item_import.import_items(self.db,target,[{"id":"T01","title":"占用"}])
        bid = briefs.create(self.db,source,"tasks:\n  - title: 封面\n    question: 颜色？\n  - title: 排版\n    question: 字号？",
                            filename="旧稿.yaml")
        self.db.execute("UPDATE briefs SET answers=? WHERE id=?",(json.dumps({"T01":"蓝色","T02":"12pt"}),bid))
        briefs.move(self.db,bid,target)
        row = briefs.load(self.db,bid)
        self.assertEqual(briefs.stored_answers(row),{"T02":"蓝色","T03":"12pt"})
        records = json.loads(row["answers"])
        self.assertEqual(records["T02"]["task"],["path","/1"])
        records["T02"]["question"] = "早期已替换的问题"
        self.db.execute("UPDATE briefs SET answers=? WHERE id=?",(json.dumps(records),bid))
        briefs.confirm(self.db,bid)
        items = dict(self.db.execute("SELECT title,status FROM work_items WHERE project=?",(target,)))
        self.assertEqual((items["封面"],items["排版"]),("NEED_HUMAN","QUEUED"))

    def test_two_reviewers_can_answer_separate_questions_and_conflicting_moves_are_atomic(self):
        from game_loop_studio import briefs
        source,_ = projects.create_group(self.db,self.home,"书","初稿")
        target,_ = projects.create_group(self.db,self.home,"书","定稿")
        bid = briefs.create(self.db,source,json.dumps([{"id":"A","title":"封面","question":"颜色？"},
                                                      {"id":"B","title":"配音","question":"语言？"}]))
        stamp = briefs.load(self.db,bid)["updated"]
        with closing(store.connect(self.home)) as second:
            briefs.save_answers(second,bid,{"A":"蓝色"},expected=stamp,original={})
            with self.assertRaisesRegex(ValueError,"其他窗口已把 A"):
                briefs.move(self.db,bid,target,answers={"A":"红色"},expected=stamp,original_answers={})
            self.assertEqual(briefs.load(self.db,bid)["project"],source)
            briefs.move(self.db,bid,target,answers={"B":"日语"},expected=stamp,original_answers={})
            self.assertEqual(briefs.stored_answers(briefs.load(second,bid)),{"A":"蓝色","B":"日语"})
            with self.assertRaisesRegex(ValueError,"草稿已改变"):
                briefs.save_answers(second,bid,{"A":"红色"},expected=stamp,original={})


class InsightScopeTest(unittest.TestCase):
    def setUp(self):
        (ROOT/".test-runs").mkdir(exist_ok=True)
        self.tmp = tempfile.TemporaryDirectory(dir=ROOT/".test-runs")
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name)/"studio"
        self.db = schema.init(self.home)
        self.addCleanup(self.db.close)
        self.pid = packs.demo(self.db,self.home)

    def run_item(self, external, finished, status="COMPLETED"):
        iid = self.db.execute("SELECT id,stage FROM work_items WHERE external_id=?",(external,)).fetchone()
        version = self.db.execute("SELECT active_version FROM projects WHERE id=?",(self.pid,)).fetchone()[0]
        with transaction(self.db):
            self.db.execute("""INSERT INTO stage_runs(item,version,stage,worker,attempt,status,verdict,summary,started,finished)
                               VALUES(?,?,?,1,1,?,'PASS','ok',?,?)""",(iid[0],version,iid[1],status,finished-60,finished))
        return iid[0]

    def test_report_states_what_it_measured(self):
        now = time.time()
        done = self.run_item("DEMO-01",now-3*86400)
        self.db.execute("UPDATE work_items SET status='DONE',updated=? WHERE id=?",(now-3*86400,done))
        self.run_item("DEMO-02",now-600)
        text = insights.report_markdown(self.db,self.pid,"all",now)
        self.assertIn("## 统计范围",text)
        self.assertIn("共 3 项，已完成 1 项，未完成 2 项",text)
        self.assertIn("其中 1 项还没有运行记录",text)
        self.assertIn("2 项工作项的 2 次阶段运行",text)
        self.assertIn("阶段性结果",text)
        recent = insights.report_markdown(self.db,self.pid,"24h",now)
        self.assertIn("1 项工作项的 1 次阶段运行",recent)
        finished = insights.report_markdown(self.db,self.pid,"done",now)
        self.assertIn("范围：仅已完成的工作项",finished)
        self.assertNotIn("阶段性结果",finished)
        scope = insights.report_json(self.db,self.pid,"done",now)["scope"]
        self.assertEqual((scope["items_total"],scope["items_done"],scope["items_measured"]),(3,1,1))

    def test_planning_counts_only_this_task_groups_briefs(self):
        other = projects.create_project(self.db,self.home,"别的任务组")
        mine = self.db.execute("INSERT INTO briefs(project,status,raw,created,updated) VALUES(?,?,?,?,?)",
                               (self.pid,"DRAFT","t",0,0)).lastrowid
        theirs = self.db.execute("INSERT INTO briefs(project,status,raw,created,updated) VALUES(?,?,?,?,?)",
                                 (other,"DRAFT","t",0,0)).lastrowid
        for folder,tokens in ((self.home/"planning"/str(mine),100),(self.home/"planning"/str(theirs),50),(self.home/"probe",7)):
            self.db.execute("""INSERT INTO executions(worker,backend,model,started,updated,activity,called,total_tokens,source_dir)
                               VALUES(1,'codex','',1,1,'',1,?,?)""",(tokens,str(folder)))
        self.assertEqual(insights.planning_usage(self.db,self.pid),(1,100))

    def test_recount_clears_cached_scores(self):
        insights._SCORES["x"] = (time.monotonic(),{"stale":1})
        insights.reset_cache()
        self.assertEqual(insights._SCORES,{})


class WindowGroupTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from PySide6.QtWidgets import QApplication
        cls.app = QApplication.instance() or QApplication([])

    def test_move_to_second_duplicate_group_preserves_answers_after_renumbering(self):
        from PySide6.QtWidgets import QComboBox,QDialog,QWidget
        from game_loop_studio import briefs
        from game_loop_studio.brief_ui import BriefDialog
        with tempfile.TemporaryDirectory(dir=ROOT/".test-runs") as name:
            w = QWidget()
            w.home = Path(name)
            w.db = schema.init(w.home)
            w.notice = mock.Mock()
            try:
                source,_ = projects.create_group(w.db,w.home,"图书","制作")
                first,_ = projects.create_group(w.db,w.home,"图书","排版")
                # Old groups and imported packages can have the same displayed name.
                target = projects.create_project(w.db,w.home,"图书 · 排版")
                from game_loop_studio.group_ui import sources
                labels = {key:label for label,(kind,key),_ in sources(w.db) if kind=="copy"}
                self.assertIn(f"#{first}",labels[first])
                self.assertIn(f"#{target}",labels[target])
                item_import.import_items(w.db,target,[{"id":"T01","title":"已有工作"}])
                raw = [{"title":"封面","question":"颜色？"},{"title":"配音","question":"语言？","前置":"T01"}]
                bid = briefs.create(w.db,source,json.dumps(raw))
                dialog = BriefDialog(w,bid)
                dialog.answer_edits["T01"].setPlainText("蓝色")
                dialog.answer_edits["T02"].setPlainText("日语")
                def choose(dlg):
                    dest = dlg.findChild(QComboBox)
                    self.assertNotEqual(dest.itemText(dest.findData(first)),dest.itemText(dest.findData(target)))
                    dest.setCurrentIndex(dest.findData(target))
                    return QDialog.DialogCode.Accepted
                with mock.patch.object(QDialog,"exec",choose):
                    dialog.move_button.click()
                self.assertEqual(briefs.load(w.db,bid)["project"],target)
                self.assertEqual(dialog.answers(),{"T02":"蓝色","T03":"日语"})
                self.assertIn("T01 → T02",dialog.header.text())
                self.assertIn("保留 2 条",dialog.header.text())
                self.assertIn("已同步 1 项的前置引用",dialog.header.text())
                self.assertEqual(dialog.rows[1]["depends_on"],[["T02","DONE"]])
                dialog.confirm_button.click()
                data = {r["title"]:json.loads(r["metadata"]) for r in w.db.execute(
                    "SELECT title,metadata FROM work_items WHERE project=?",(target,))}
                self.assertEqual(data["封面"]["prestart_answers"],[{"question":"颜色？","answer":"蓝色"}])
                self.assertEqual(data["配音"]["prestart_answers"],[{"question":"语言？","answer":"日语"}])
                dependency = w.db.execute("""SELECT a.title,b.title FROM dependencies d JOIN work_items a ON a.id=d.item
                                              JOIN work_items b ON b.id=d.prerequisite WHERE a.project=?""",(target,)).fetchone()
                self.assertEqual(tuple(dependency),("配音","封面"))
                self.assertFalse(w.db.execute("SELECT 1 FROM work_items WHERE project=?",(first,)).fetchone())
            finally:
                w.db.close()

    def test_revised_question_with_same_number_cannot_reuse_old_answer(self):
        from PySide6.QtWidgets import QWidget
        from game_loop_studio import briefs
        from game_loop_studio.brief_ui import BriefDialog
        with tempfile.TemporaryDirectory(dir=ROOT/".test-runs") as name:
            w = QWidget()
            w.home = Path(name)
            w.db = schema.init(w.home)
            w.notice = mock.Mock()
            try:
                pid,_ = projects.create_group(w.db,w.home,"书","制作")
                bid = briefs.create(w.db,pid,json.dumps([{"id":"X","title":"封面","question":"颜色？"}]))
                old = BriefDialog(w,bid)
                old.answer_edits["X"].setPlainText("蓝色")
                old.keep_answers()
                with mock.patch("game_loop_studio.brief_ui.text_editor",
                                return_value=json.dumps([{"id":"X","title":"封面","question":"尺寸？"}])):
                    editor = BriefDialog(w,bid)
                    editor.edit_button.click()
                self.assertEqual(editor.answers(),{"X":""})
                editor.answer_edits["X"].setPlainText("1200px")
                editor.reject()
                old.answer_edits["X"].setPlainText("绿色")
                with mock.patch("game_loop_studio.brief_ui.QMessageBox.warning") as warning:
                    old.reject()
                warning.assert_called_once()
                self.assertEqual(briefs.stored_answers(briefs.load(w.db,bid)),{"X":"1200px"})
            finally:
                w.db.close()

    def test_selectors_preview_and_recount(self):
        from game_loop_studio.ui import Window
        with tempfile.TemporaryDirectory(dir=ROOT/".test-runs") as name:
            w = Window(Path(name))
            try:
                w.error = self.fail
                second,_ = projects.create_group(w.db,w.home,"纸上花园","ICON-A")
                third,_ = projects.create_group(w.db,w.home,"纸上花园","ICON-B")
                w.project_list(third)
                self.assertEqual((w.umbrella.currentText(),w.project.currentText()),("纸上花园","ICON-B · 未开始"))
                self.assertEqual([w.project.itemText(i) for i in range(w.project.count())],
                                 ["ICON-A · 未开始","ICON-B · 未开始"])   # each group shows its state
                self.assertEqual(w.project_title(),"纸上花园 · ICON-B")
                self.assertEqual(w.board_heading.text(),"ICON-B · 任务板")
                w.umbrella.setCurrentIndex(w.umbrella.findData("本地演练"))
                self.assertEqual(store.group_label(w.current_group_name()),"本地演练")
                w.umbrella.setCurrentIndex(w.umbrella.findData("纸上花园"))
                self.assertEqual(w.pid,third)  # remembers the last task group used in each project

                d = w.designer
                kinds = [(d.flow_choice.itemData(i) or (None,))[0] for i in range(d.flow_choice.count())]
                self.assertEqual(kinds[0],"current")
                self.assertIn("group",kinds)
                self.assertIn("template",kinds)
                own = (d.flow,d.draft_revision)
                index = kinds.index("template")
                d.flow_choice.setCurrentIndex(index)
                d.choose_flow(index)
                self.assertFalse(d.banner.isHidden())
                self.assertFalse(d.add_button.isEnabled())
                self.assertFalse(d.apply_button.isEnabled())
                d.delete_selection()
                d.add_stage()
                self.assertIsNone(w.db.execute("SELECT 1 FROM workflow_drafts WHERE project=?",(third,)).fetchone())
                made = []
                with mock.patch.object(w,"new_group",side_effect=lambda source=None,**_:made.append(source)):
                    d.use_preview()
                self.assertEqual(made[0][0],"template")
                d.end_preview()
                self.assertTrue(d.banner.isHidden())
                self.assertEqual((d.flow,d.draft_revision),own)
                self.assertTrue(d.add_button.isEnabled())

                index = next(i for i in range(w.tabs.count()) if w.tabs.tabText(i)=="复盘与绩效")
                w.tabs.setCurrentIndex(index)
                self.assertIn("统计范围",w.insights_view.toPlainText())
                w.insight_scope.setCurrentIndex(w.insight_scope.findData("done"))
                self.assertIn("仅已完成的工作项",w.insights_view.toPlainText())
                w.recount_button.click()
                self.assertIn("已重新统计",w.statusBar().currentMessage())

                from game_loop_studio import briefs
                from game_loop_studio.brief_ui import BriefDialog
                bid = briefs.create(w.db,second,'{"tasks":[{"id":"X1","title":"储备件","instruction":"做","acceptance":["可查"]}]}')
                dialog = BriefDialog(w,bid)
                self.assertIn("纸上花园 / ICON-A",dialog.header.text())
                self.assertTrue(dialog.move_button.isEnabled())
                from PySide6.QtWidgets import QComboBox,QDialog
                def choose_destination(dlg):
                    dest = dlg.findChild(QComboBox)
                    dest.setCurrentIndex(dest.findData(third))
                    return QDialog.DialogCode.Accepted
                with mock.patch.object(QDialog,"exec",choose_destination):
                    dialog.move_button.click()
                self.assertEqual(briefs.load(w.db,bid)["project"],third)
                self.assertIn("纸上花园 / ICON-B",dialog.header.text())
                dialog.timer.stop()
                dialog.done(0)

                made,_ = projects.create_group(w.db,w.home,"别的游戏","第一卷")  # e.g. from the command line
                w.inbox_due = 0
                w.tick()
                self.assertIn("别的游戏",[w.umbrella.itemText(i) for i in range(w.umbrella.count())])
                self.assertEqual(w.pid,third)
            finally:
                w.close()


if __name__ == "__main__":
    unittest.main()

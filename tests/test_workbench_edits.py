from routing_fixture import routing_group
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM","offscreen")
from PySide6.QtCore import QPointF,Qt,QTimer
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication,QFileDialog,QMessageBox
from game_loop_studio import projects
from game_loop_studio import flows, item_import
from game_loop_studio.scheduler import claim
from game_loop_studio.model_profiles import model_args
from game_loop_studio.ui import Window
from game_loop_studio.worker_ui import ProfileFields


class WorkbenchEdits(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app=QApplication.instance() or QApplication([])

    def setUp(self):
        root=Path(__file__).resolve().parents[1]/".test-runs"
        root.mkdir(exist_ok=True)
        self.temp=tempfile.TemporaryDirectory(dir=root)
        self.addCleanup(self.temp.cleanup)
        self.home=Path(self.temp.name)
        self.w=Window(self.home)
        self.addCleanup(self.w.close)
        self.w.resize(1220,800)
        self.w.show()
        self.app.processEvents()
        self.w.error=self.fail
        self.w.designer.notify=self.fail

    def test_import_project_and_tasks_from_ui(self):
        menu=self.w.project_menu.menu()
        actions={a.text():a for a in menu.actions() if a.text()}
        self.assertEqual(menu.actions()[0].text(),"新建任务组…")
        def fill(window,umbrella,source,fresh):
            self.assertTrue(fresh)
            pid,examples=projects.create_group(window.db,window.home,"美术项目","美术项目")
            return pid,examples,"美术项目"
        with patch("game_loop_studio.group_ui.new_group",side_effect=fill):
            actions["新建项目…"].trigger()
        self.assertEqual((self.w.umbrella.currentText(),self.w.project.currentText()),("美术项目","美术项目 · 未开始"))
        self.assertEqual(self.w.board.rowCount(),0)
        folder=projects.export_example(self.home)
        path=folder/"workflow.yaml"
        with patch.object(QFileDialog,"getOpenFileName",return_value=(str(path),"")), \
                patch.object(QMessageBox,"question",return_value=QMessageBox.StandardButton.Yes), \
                patch.object(QMessageBox,"information"):
            actions["导入流程包为任务组…"].trigger()
        self.assertEqual(self.w.board.rowCount(),2)
        pid=self.w.pid
        self.assertEqual(self.w.db.execute("select paused from projects where id=?",(pid,)).fetchone()[0],1)
        # Imported files become a brief that must be confirmed before items change.
        from game_loop_studio.brief_ui import BriefDialog
        def confirm(dialog):
            self.assertTrue(dialog.confirm_button.isEnabled())
            dialog.confirm_button.click()
            return 1
        with patch.object(QFileDialog,"getOpenFileName",return_value=(str(folder/"items.json"),"")), \
                patch.object(BriefDialog,"exec",confirm):
            self.assertIn("已确认",self.w.import_json())
        self.assertEqual(self.w.board.rowCount(),2)
        changed=path.read_text("utf-8").replace("harbor_example","invalid_batch")
        path.write_text(changed,"utf-8")
        with self.assertRaisesRegex(ValueError,"依赖无效"):
            projects.import_package(self.w.db,path,changed,[{"id":"X","title":"x","acceptance":["按工单交付"],"depends_on":[["other","DONE"]]}])
        self.assertIsNone(self.w.db.execute("select id from projects where flow_key='invalid_batch'").fetchone())

    def test_graph_connect_disconnect_delete_undo_redo(self):
        g=self.w.designer
        self.w.tabs.setCurrentIndex(2)
        g.insert_stage("inspect","复核关卡","human_gate")
        self.assertEqual(g.selected_id(),"inspect")
        self.assertTrue(g.view.viewport().rect().intersects(g.view.mapFromScene(g.nodes["inspect"].sceneBoundingRect()).boundingRect()))
        g.undo_button.click()
        self.assertNotIn("inspect",g.nodes)
        g.redo_button.click()
        g.set_route("inspect","PASS","done")
        g.set_route("check","PASS","inspect")
        g.select("check")
        self.assertEqual(g.fields["PASS"].currentData(),"inspect")
        g.set_route("check","PASS",None)
        self.assertNotIn("PASS",g.nodes["check"].stage["transitions"])
        g.view.setFocus()
        QTest.keyClick(g.view,Qt.Key.Key_Z,Qt.KeyboardModifier.ControlModifier)
        self.assertEqual(g.nodes["check"].stage["transitions"]["PASS"],"inspect")
        g.select("inspect")
        g.delete_selection()
        self.assertNotIn("PASS",g.nodes["check"].stage["transitions"])
        g.undo()
        self.assertEqual(g.nodes["check"].stage["transitions"]["PASS"],"inspect")
        g.fit()
        source=g.view.mapFromScene(g.nodes["prepare"].ports["PASS"].scenePos())
        dest=g.view.mapFromScene(g.nodes["inspect"].scenePos()+QPointF(40,25))
        QTest.mouseClick(g.view.viewport(),Qt.MouseButton.LeftButton,pos=source)
        self.assertEqual(g.wiring,("prepare","PASS"))
        QTest.mouseClick(g.view.viewport(),Qt.MouseButton.LeftButton,pos=dest)
        self.assertEqual(g.nodes["prepare"].stage["transitions"]["PASS"],"inspect")
        g.undo()
        self.assertEqual(g.nodes["prepare"].stage["transitions"]["PASS"],"check")
        source=g.view.mapFromScene(g.nodes["prepare"].ports["REWORK"].scenePos())
        dest=g.view.mapFromScene(g.nodes["inspect"].scenePos()+QPointF(40,25))
        QTest.mousePress(g.view.viewport(),Qt.MouseButton.LeftButton,pos=source)
        QTest.mouseMove(g.view.viewport(),dest,15)
        QTest.mouseRelease(g.view.viewport(),Qt.MouseButton.LeftButton,pos=dest)
        self.assertEqual(g.nodes["prepare"].stage["transitions"]["REWORK"],"inspect")
        g.undo()
        edge=next(e for e in g.edges if e.source=="prepare" and e.route=="PASS")
        midpoint=g.view.mapFromScene(edge.path().pointAtPercent(.45))
        QTest.mouseClick(g.view.viewport(),Qt.MouseButton.LeftButton,pos=midpoint)
        self.assertTrue(edge.isSelected())
        QTest.keyClick(g.view,Qt.Key.Key_Delete)
        self.assertNotIn("PASS",g.nodes["prepare"].stage["transitions"])
        g.undo()
        self.assertEqual(g.nodes["prepare"].stage["transitions"]["PASS"],"check")

    def test_profile_controls_and_dispatch_args(self):
        fields=ProfileFields()
        fields.setup("agy","gemini-4-neon-high","high")
        fields.level.setCurrentIndex(fields.level.findData("low"))
        profile=fields.values()
        self.assertEqual(model_args(dict(backend="agy",**profile)),["--model","gemini-4-neon-low","--effort","low"])
        fields.setup("codex","gpt-6.2-sol","high")
        self.assertEqual(model_args(dict(backend="codex",**fields.values())),
                         ["--model","gpt-6.2-sol","-c",'model_reasoning_effort="high"'])
        fields.setup("codex")
        self.assertEqual(model_args(dict(backend="codex",**fields.values())),[])
        fields.setup("chatgptapi")
        self.assertEqual(model_args(dict(backend="chatgptapi",**fields.values())),["--model","gpt-6.2-sol"])
        self.w.tabs.setCurrentIndex(5)
        profiles = {self.w.profiles.item(row,0).text():self.w.profiles.item(row,1).text()
                    for row in range(self.w.profiles.rowCount())}
        self.assertEqual(profiles["ChatGPT API"],"默认（gpt-6.2-sol）")
        self.assertEqual(self.w.profiles.item(0,1).text(),"跟随客户端")
        def change():
            dialog=QApplication.activeModalWidget()
            panel=dialog.findChild(ProfileFields)
            panel.model.setCurrentText("gpt-6.2-sol")
            panel.level.setCurrentIndex(panel.level.findData("low"))
            dialog.accept()
        QTimer.singleShot(0,change)
        self.w.edit_model_profile()
        self.assertEqual(self.w.profiles.item(0,1).text(),"gpt-6.2-sol")
        self.assertEqual(self.w.profiles.item(0,2).text(),"低")

    def test_separate_routes_review_overrides_and_reader(self):
        pid,_ = routing_group(self.w.db)
        self.w.project_list(pid)
        graph=self.w.designer
        def check_layout():
            self.assertEqual(len(graph.edges),10)
            self.assertFalse(graph.route_conflicts)
            lines=[]
            for edge in graph.edges:
                for p,q in zip(edge.points,edge.points[1:]):
                    axis=0 if p[1]==q[1] else 1
                    self.assertEqual(p[1-axis],q[1-axis])
                    lo,hi=sorted((p[axis],q[axis]))
                    for other,fixed,a,b in lines:
                        if other==axis and fixed==p[1-axis]:
                            self.assertLessEqual(min(hi,b)-max(lo,a),0)
                    lines.append((axis,p[1-axis],lo,hi))
        check_layout()
        graph.nodes["draft_check"].setPos(graph.nodes["draft_make"].pos())
        check_layout()
        self.w.open_review_settings("draft_review")
        panel=self.w.settings
        self.assertEqual(panel.primary.currentData(),"codex")
        self.assertEqual(panel.backup.currentData(),"agy")
        panel.primary.setCurrentIndex(panel.primary.findData("agy"))
        panel.backup.setCurrentIndex(panel.backup.findData("codex"))
        panel.apply_review.click()
        self.assertIn("首选 Antigravity",graph.stage_assignment(graph.nodes["draft_review"].stage))
        self.w.db.execute("update workers set role='PRIMARY' where backend in ('codex','agy')")
        item_import.import_items(self.w.db,pid,[{"id":"trial","title":"验证","acceptance":["按工单交付"],"stage":"draft_review"}])
        iid=self.w.db.execute("select id from work_items where external_id='trial'").fetchone()[0]
        self.assertEqual(claim(self.w.db,item_id=iid)["worker"]["backend"],"agy")
        panel.reset_button.click()
        self.assertEqual(panel.primary.currentData(),"codex")
        for leaf in panel.pages.values():
            self.assertIsNotNone(leaf.parent().parent())
            self.assertIsNone(leaf.parent().parent().parent())
        self.w.tabs.setCurrentIndex(6)
        self.w.report()
        self.app.processEvents()
        self.assertGreater(self.w.report_view.height(),self.w.tabs.currentWidget().height()*0.8)
        self.assertIn("当前任务",self.w.report_view.toPlainText())

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM","offscreen")
from PySide6.QtCore import QUrl
from PySide6.QtGui import QDesktopServices
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication,QDialog,QMessageBox
from game_loop_studio import flows,projects,schema,store
from game_loop_studio.designer import Designer
from game_loop_studio.widgets import EvidencePane,evidence_dialog


class DraftsAndEvidence(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app=QApplication.instance() or QApplication([])

    def setUp(self):
        root=Path(__file__).resolve().parents[1]/".test-runs"
        root.mkdir(exist_ok=True)
        temp=tempfile.TemporaryDirectory(dir=root)
        self.addCleanup(temp.cleanup)
        self.home=Path(temp.name)
        self.db=schema.init(self.home)
        self.addCleanup(self.db.close)
        self.pid=projects.create_project(self.db,self.home,"草稿验证")
        self.messages=[]

    def editor(self,db=None):
        widget=Designer(db or self.db,self.messages.append)
        widget.load(self.pid)
        self.addCleanup(widget.close)
        return widget

    def test_empty_unapplied_graph_survives_switch_and_new_connection(self):
        g=self.editor()
        path=g.path
        original=g.active
        while g.nodes:
            g.delete_selection()
        self.assertIn("已自动保存",g.notice.text())
        self.assertEqual(flows.project_flow(self.db,self.pid)["stages"][0]["id"],"produce")
        g.load(projects.create_project(self.db,self.home,"另一个项目"))
        self.assertFalse(g.discard_button.isEnabled())
        g.load(self.pid)
        self.assertFalse(g.nodes)
        g.undo()
        self.assertEqual(len(g.nodes),1)
        g.redo()
        db2=store.connect(self.home)
        self.addCleanup(db2.close)
        restarted=self.editor(db2)
        self.assertFalse(restarted.nodes)
        restarted.save()
        self.assertIn("至少需要一个阶段",self.messages[-1])
        with patch.object(QMessageBox,"question",return_value=QMessageBox.StandardButton.No):
            restarted.discard_button.click()
        self.assertFalse(restarted.nodes)
        with patch.object(QMessageBox,"question",return_value=QMessageBox.StandardButton.Yes):
            restarted.discard_button.click()
        self.assertEqual(len(self.editor(db2).nodes),3)
        self.assertEqual(path.read_text("utf-8"),original)
        self.assertEqual(self.db.execute("SELECT count(*) FROM workflow_versions WHERE project=?",(self.pid,)).fetchone()[0],1)

    def test_unfinished_field_edit_is_saved_and_apply_creates_one_version(self):
        g=self.editor()
        g.select("review")
        field=g.fields["name"]
        field.selectAll()
        QTest.keyClicks(field,"Review A")
        reopened=self.editor()
        self.assertEqual(reopened.nodes["review"].stage["name"],"Review A")
        self.assertEqual(reopened.selected_id(),"review")
        self.assertEqual(len(g.undo_stack),1)
        with patch.object(reopened,"text_dialog",return_value=""):
            reopened.save()
        self.assertFalse(self.messages)
        self.assertEqual(flows.project_flow(self.db,self.pid)["stages"][1]["name"],"Review A")
        self.assertIsNone(self.db.execute("SELECT project FROM workflow_drafts WHERE project=?",(self.pid,)).fetchone())
        self.assertFalse(reopened.discard_button.isEnabled())
        self.assertEqual(self.db.execute("SELECT count(*) FROM workflow_versions WHERE project=?",(self.pid,)).fetchone()[0],2)

    def test_disk_change_seen_before_open_and_during_confirmation(self):
        g=self.editor()
        disk=g.active.replace("草稿验证","磁盘作者")
        g.path.write_text(disk,"utf-8")
        g.load(self.pid)
        g.select("review")
        g.fields["name"].setText("验收修改")
        g.update_stage()
        self.assertFalse(g.apply_button.isEnabled())
        reopened=self.editor()
        self.assertIn("磁盘文件已变更",reopened.notice.text())
        self.assertEqual(reopened.nodes["review"].stage["name"],"验收修改")
        with patch.object(QMessageBox,"question",return_value=QMessageBox.StandardButton.No):
            reopened.reload_disk()
        self.assertEqual(reopened.nodes["review"].stage["name"],"验收修改")
        with patch.object(QMessageBox,"question",return_value=QMessageBox.StandardButton.Yes):
            reopened.reload_disk()
        self.assertEqual(reopened.flow["name"],"磁盘作者")
        self.assertTrue(reopened.apply_button.isEnabled())
        external=disk+"\n# 确认对话框期间的修改\n"
        def changed_during_confirmation(*_):
            reopened.path.write_text(external,"utf-8")
            return ""
        with patch.object(reopened,"text_dialog",side_effect=changed_during_confirmation):
            reopened.save()
        self.assertIn("磁盘文件已改变",self.messages[-1])
        self.assertEqual(reopened.path.read_text("utf-8"),external)
        self.assertEqual(flows.project_flow(self.db,self.pid)["name"],"草稿验证")
        self.assertEqual(self.editor().flow["name"],"磁盘作者")

    def test_active_version_change_preserves_draft_and_blocks_stale_apply(self):
        g=self.editor()
        g.fields["name"].setText("本地修改")
        g.update_stage()
        new_active=g.active.replace("草稿验证","其他窗口的新版本")
        flows.activate(self.db,g.path,new_active)
        restored=self.editor()
        self.assertEqual(restored.nodes["produce"].stage["name"],"本地修改")
        self.assertIn("运行版本已更新",restored.notice.text())
        with patch.object(restored,"text_dialog",return_value=""):
            restored.save()
        self.assertIn("运行版本已更新",self.messages[-1])
        self.assertEqual(flows.project_flow(self.db,self.pid)["name"],"其他窗口的新版本")
        with patch.object(QMessageBox,"question",return_value=QMessageBox.StandardButton.Yes):
            restored.discard()
        self.assertEqual(restored.flow["name"],"其他窗口的新版本")
        self.assertEqual(restored.nodes["produce"].stage["name"],"制作交付")

    def test_another_editor_cannot_replace_a_newer_saved_draft(self):
        first,second=self.editor(),self.editor()
        first.fields["name"].setText("另一窗口的草稿")
        first.update_stage()
        second.fields["name"].setText("同时修改")
        second.update_stage()
        self.assertIn("本窗口修改尚未保存",second.notice.text())
        self.assertFalse(second.apply_button.isEnabled())
        with patch.object(QMessageBox,"question",return_value=QMessageBox.StandardButton.Yes):
            second.discard()
        self.assertEqual(second.nodes["produce"].stage["name"],"另一窗口的草稿")

    def test_graph_position_and_failed_autosave_feedback(self):
        g=self.editor()
        g.nodes["review"].setPos(460,120)
        reopened=self.editor()
        self.assertEqual(reopened.nodes["review"].pos(),g.nodes["review"].pos())
        self.db.execute("PRAGMA query_only=ON")
        g.fields["name"].setText("暂时只读")
        g.update_stage()
        self.assertIn("草稿保存失败",g.notice.text())
        self.assertNotIn("已自动保存",g.notice.text())
        self.db.execute("PRAGMA query_only=OFF")
        self.assertEqual(self.editor().nodes["produce"].stage["name"],"制作交付")

    def test_open_audio_compare_runs_missing_file_and_report_links(self):
        urls=[]
        files=[]
        for name in ("第一轮","第二轮"):
            folder=self.home/name
            folder.mkdir()
            audio=folder/"对白.wav"
            audio.write_bytes(b"RIFF")
            files.append(audio)
        report=self.home/"第二轮"/"交付.md"
        report.write_text("[试听](对白.wav)","utf-8")
        missing=self.home/"第一轮"/"遗失.png"
        def inspect(dialog):
            panes=dialog.findChildren(EvidencePane)
            self.assertEqual(len(panes),2)
            left,right=panes
            self.assertIn("第一轮验收",left.info.text())
            self.assertIn("第二轮验收",right.info.text())
            self.assertIn("这些运行共用此路径",right.info.text())
            self.assertIn("4 字节",left.info.text())
            self.assertIn(str(files[1]),right.info.text())
            self.assertNotEqual(left.choose.currentText(),right.choose.currentText())
            left.open_file.click()
            right.open_folder.click()
            right.choose.setCurrentIndex(2)
            right.follow_link(QUrl("对白.wav"))
            self.assertEqual(right.choose.currentData(),str(files[1]))
            left.choose.setCurrentIndex(3)
            self.assertIn("文件缺失",left.info.text())
            self.assertFalse(left.open_file.isEnabled())
            self.assertTrue(left.open_folder.isEnabled())
            files[1].unlink()
            right.open_file.click()
            self.assertFalse(right.open_file.isEnabled())
            right.choose.setCurrentIndex(4)
            self.assertIn("交付文件夹",right.info.text())
            right.open_folder.click()
            return 0
        origins={str(files[0]):"第一轮验收",str(files[1]):["第二轮验收","复核"]}
        with patch.object(QDialog,"exec",inspect),patch.object(QDesktopServices,"openUrl",side_effect=lambda url:urls.append(url.toLocalFile()) or True):
            evidence_dialog(None,[*files,report,missing,self.home],origins)
        self.assertEqual([Path(p) for p in urls],[files[0],files[1].parent,self.home])

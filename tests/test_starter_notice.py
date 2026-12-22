import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM","offscreen")
from PySide6.QtWidgets import QApplication,QMessageBox
from game_loop_studio import flows,item_import,projects,schema
from game_loop_studio.designer import Designer
from game_loop_studio.flow_match import is_starter


class StarterNotice(unittest.TestCase):
    """A blank task group's flow is a placeholder until its brief is split; the flow editor says so."""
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
        self.pid,_=projects.create_group(self.db,self.home,"纸上花园","DEMO-001")
        self.messages,self.replaced=[],[]

    def editor(self):
        widget=Designer(self.db,self.messages.append)
        widget.home=self.home
        widget.flow_replaced=self.replaced.append
        widget.load(self.pid)
        self.addCleanup(widget.close)
        return widget

    def template_key(self):
        return projects.templates()[0]["key"]

    def test_notice_shows_for_the_placeholder_and_goes_once_the_flow_changes(self):
        g=self.editor()
        self.assertFalse(g.starter.isHidden())
        self.assertIn("流程还没定",g.starter_text.text())
        g.delete_selection()
        self.assertTrue(g.starter.isHidden())
        g.undo()
        self.assertFalse(g.starter.isHidden())

    def test_notice_hides_while_previewing_and_adopt_replaces_the_placeholder(self):
        g=self.editor()
        g.preview("template",self.template_key())
        self.assertTrue(g.starter.isHidden())
        self.assertTrue(g.can_adopt())
        with patch.object(QMessageBox,"question",return_value=QMessageBox.StandardButton.No):
            g.adopt_preview()
        self.assertTrue(is_starter(flows.project_flow(self.db,self.pid)))
        with patch.object(QMessageBox,"question",return_value=QMessageBox.StandardButton.Yes):
            g.adopt_preview()
        self.assertFalse(is_starter(flows.project_flow(self.db,self.pid)))
        self.assertIsNone(g.preview_state)
        self.assertTrue(g.starter.isHidden())
        self.assertFalse(g.undo_stack)
        self.assertEqual(len(self.replaced),1)
        # With a real flow in place, previewing another template no longer offers to swap in place.
        g.preview("template",self.template_key())
        self.assertFalse(g.can_adopt())

    def test_adopt_discards_an_unapplied_draft(self):
        g=self.editor()
        g.delete_selection()
        self.assertIsNotNone(g.draft_revision)
        g.preview("template",self.template_key())
        with patch.object(QMessageBox,"question",return_value=QMessageBox.StandardButton.Yes):
            g.adopt_preview()
        self.assertIsNone(self.db.execute("SELECT 1 FROM workflow_drafts WHERE project=?",(self.pid,)).fetchone())
        self.assertFalse(g.discard_button.isEnabled())

    def test_no_adopt_once_work_has_started(self):
        item_import.import_items(self.db,self.pid,[{"id":"A-1","title":"港口标志"}])
        self.db.execute("UPDATE work_items SET status='RUNNING' WHERE project=?",(self.pid,))
        g=self.editor()
        g.preview("template",self.template_key())
        self.assertFalse(g.can_adopt())
        self.assertTrue(g.adopt_button.isHidden())


if __name__=="__main__":
    unittest.main()

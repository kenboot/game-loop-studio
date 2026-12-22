"""Task group states (shown in the selector and `status`) and archiving finished groups."""
import contextlib
import io
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM","offscreen")

from game_loop_studio import __main__ as cli
from game_loop_studio import briefs,item_import,projects,schema,store

ROOT = Path(__file__).resolve().parents[1]


class GroupArchiveTest(unittest.TestCase):
    def setUp(self):
        (ROOT/".test-runs").mkdir(exist_ok=True)
        tmp = tempfile.TemporaryDirectory(dir=ROOT/".test-runs")
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)/"studio"
        self.db = schema.init(self.home)
        self.addCleanup(self.db.close)
        self.pid,_ = projects.create_group(self.db,self.home,"纸上花园","ICON-B")
        self.db.execute("DELETE FROM work_items WHERE project=?",(self.pid,))
        self.db.commit()

    def finish(self,status="DONE"):
        with store.transaction(self.db):
            self.db.execute("UPDATE work_items SET status=? WHERE project=?",(status,self.pid))

    def test_states_follow_the_work(self):
        self.assertEqual(projects.group_state(self.db,self.pid)["key"],"EMPTY")
        item_import.import_items(self.db,self.pid,[{"id":"A","title":"一"},{"id":"B","title":"二"}])
        self.assertEqual(projects.group_state(self.db,self.pid)["key"],"PAUSED")
        store.set_paused(self.db,self.pid,False)
        self.assertEqual(projects.group_state(self.db,self.pid)["key"],"RUNNING")
        item = self.db.execute("SELECT id FROM work_items WHERE project=? AND external_id='A'",(self.pid,)).fetchone()[0]
        with store.transaction(self.db):
            store.open_decision(self.db,item,"WORKER_QUESTION","用哪个版本？")
        state = projects.group_state(self.db,self.pid)
        self.assertEqual((state["key"],state["label"]),("NEEDS_YOU","待你处理"))
        self.assertIn("1 项待决定",state["detail"])
        with store.transaction(self.db):
            self.db.execute("UPDATE decisions SET resolved=1 WHERE item=?",(item,))
            self.db.execute("UPDATE work_items SET status='DONE' WHERE id=?",(item,))
            self.db.execute("UPDATE work_items SET status='FROZEN' WHERE project=? AND external_id='B'",(self.pid,))
        state = projects.group_state(self.db,self.pid)
        self.assertEqual((state["key"],state["detail"]),("DONE","1/2 项完成，1 项冻结"))

    def test_only_finished_groups_archive_and_new_work_brings_them_back(self):
        item_import.import_items(self.db,self.pid,[{"id":"A","title":"一"}])
        with self.assertRaisesRegex(ValueError,"1 个工作项没有完成"):
            projects.archive_group(self.db,self.pid)
        self.finish("FROZEN")
        with self.assertRaisesRegex(ValueError,"还没有完成任何工作项"):
            projects.archive_group(self.db,self.pid)
        self.finish()
        store.set_paused(self.db,self.pid,False)
        state = projects.archive_group(self.db,self.pid)
        self.assertEqual(state["key"],"ARCHIVED")
        row = self.db.execute("SELECT paused,archived FROM projects WHERE id=?",(self.pid,)).fetchone()
        self.assertEqual(row["paused"],1)                  # archiving turns dispatch off
        self.assertIsNotNone(row["archived"])
        with self.assertRaisesRegex(ValueError,"已归档"):
            store.set_paused(self.db,self.pid,False)
        self.assertTrue(projects.unarchive_group(self.db,self.pid))
        self.assertEqual(projects.group_state(self.db,self.pid)["key"],"DONE")
        self.assertFalse(projects.unarchive_group(self.db,self.pid))

        projects.archive_group(self.db,self.pid)
        briefs.create(self.db,self.pid,"# 追加\n\n## 新图标\n- 一张\n",filename="more.md")
        self.assertEqual(projects.group_state(self.db,self.pid)["key"],"NEEDS_YOU")   # brief waits for you
        self.assertEqual(self.db.execute("SELECT paused FROM projects WHERE id=?",(self.pid,)).fetchone()[0],1)

        self.db.execute("DELETE FROM briefs WHERE project=?",(self.pid,))
        self.db.commit()
        projects.archive_group(self.db,self.pid)
        item_import.import_items(self.db,self.pid,[{"id":"A","title":"一"}])          # nothing new: stays put
        self.assertEqual(projects.group_state(self.db,self.pid)["key"],"ARCHIVED")
        item_import.import_items(self.db,self.pid,[{"id":"C","title":"三"}])
        self.assertEqual(projects.group_state(self.db,self.pid)["key"],"PAUSED")

    def test_command_line(self):
        item_import.import_items(self.db,self.pid,[{"id":"A","title":"一"}])
        self.finish()
        def call(*args):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                code = cli.main(["--data-dir",str(self.home),*args])
            return code,out.getvalue()
        code,text = call("status")
        self.assertEqual(code,0)
        self.assertIn("ICON-B · 已完成（1/1 项完成）",text)
        self.assertEqual(call("archive",str(self.pid))[0],0)
        code,text = call("status")
        self.assertIn("ICON-B · 已归档",text)
        self.assertNotIn(" A ",text.split("ICON-B",1)[1].split("任务组",1)[0])   # archived groups list no items
        self.assertEqual(call("unarchive",str(self.pid))[0],0)
        self.assertEqual(projects.group_state(self.db,self.pid)["key"],"DONE")


class WindowArchiveTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from PySide6.QtWidgets import QApplication
        cls.app = QApplication.instance() or QApplication([])

    def test_selector_marks_states_and_hides_archived(self):
        from game_loop_studio.ui import Window
        (ROOT/".test-runs").mkdir(exist_ok=True)
        tmp = tempfile.TemporaryDirectory(dir=ROOT/".test-runs")
        self.addCleanup(tmp.cleanup)
        w = Window(Path(tmp.name)/"studio")
        w.error = self.fail
        self.addCleanup(lambda:(setattr(w,"force_close",True),w.close()))
        done,_ = projects.create_group(w.db,w.home,"纸上花园","ICON-A")
        other,_ = projects.create_group(w.db,w.home,"纸上花园","ICON-B")
        for pid in (done,other):
            w.db.execute("DELETE FROM work_items WHERE project=?",(pid,))
        w.db.commit()
        item_import.import_items(w.db,done,[{"id":"A","title":"一"}])
        w.db.execute("UPDATE work_items SET status='DONE' WHERE project=?",(done,))
        w.db.commit()
        w.project_list(done)
        texts = [w.project.itemText(i) for i in range(w.project.count())]
        self.assertEqual(texts,["ICON-A · 已完成","ICON-B · 未开始"])
        self.assertIn("1/1 项完成",w.project.itemData(0,0x0003))   # ToolTipRole
        self.assertFalse(w.archive_button.isHidden())
        self.assertEqual(w.archive_button.text(),"归档")

        with mock.patch("game_loop_studio.ui.QMessageBox.question",
                        return_value=__import__("PySide6.QtWidgets",fromlist=["QMessageBox"]).QMessageBox.StandardButton.Yes):
            w.do(w.toggle_archive)()
        self.assertEqual(projects.group_state(w.db,done)["key"],"ARCHIVED")
        self.assertEqual(w.pid,other)                              # moved on to a group still in use
        self.assertEqual([w.project.itemText(i) for i in range(w.project.count())],["ICON-B · 未开始"])
        self.assertTrue(w.archive_button.isHidden())               # nothing to archive here yet

        w.show_archived_action.setChecked(True)
        self.assertIn("ICON-A · 已归档",[w.project.itemText(i) for i in range(w.project.count())])
        w.project.setCurrentIndex(w.project.findData(done))
        self.assertEqual(w.archive_button.text(),"取消归档")
        self.assertFalse(w.run_button.isEnabled())
        w.do(w.toggle_archive)()
        self.assertEqual(projects.group_state(w.db,done)["key"],"DONE")
        self.assertTrue(w.run_button.isEnabled())


if __name__ == "__main__":
    unittest.main()

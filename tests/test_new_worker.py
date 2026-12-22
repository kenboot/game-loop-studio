import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM","offscreen")

from PySide6.QtWidgets import QApplication,QDialog,QLineEdit

from game_loop_studio import accounts,worker_ui

ROOT = Path(__file__).resolve().parents[1]


class NewWorkerTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        (ROOT/".test-runs").mkdir(exist_ok=True)
        tmp = tempfile.TemporaryDirectory(dir=ROOT/".test-runs")
        self.addCleanup(tmp.cleanup)
        self.name = tmp.name

    def window(self, name):
        from game_loop_studio.ui import Window
        w = Window(Path(name))
        self.addCleanup(w.close)
        w.error = self.fail
        return w

    def test_defaults_follow_the_backend(self):
        if True:
            name = self.name
            w = self.window(name)
            with mock.patch("game_loop_studio.runner.executable",return_value=sys.executable):
                dialog = worker_ui.NewWorkerDialog(w,"codex")
                self.assertEqual(dialog.name.text(),"Codex 2")          # "Codex" is taken by the seed worker
                self.assertEqual(dialog.values()["tags"],["review"])
                self.assertEqual(dialog.role.currentData(),"PRIMARY")
                dialog.choose("agy")
                self.assertEqual(dialog.values()["tags"],["produce","review"])
                self.assertEqual(dialog.account.itemData(0),None)
                self.assertEqual(dialog.account.itemData(dialog.account.count()-1),"new")
            with mock.patch("game_loop_studio.runner.executable",return_value=None):
                dialog = worker_ui.NewWorkerDialog(w,"kimi")
                self.assertEqual(dialog.role.currentData(),"DISABLED")   # not installed: added switched off
                self.assertIn("没有找到",dialog.exe.text())
            dialog.done(0)

    def test_problems_keep_the_dialog_open_and_its_contents(self):
        if True:
            name = self.name
            w = self.window(name)
            dialog = worker_ui.NewWorkerDialog(w,"codex")
            dialog.name.setText("Codex")
            dialog.save()
            self.assertIsNone(dialog.created)
            self.assertIn("已有名为「Codex」",dialog.error.text())
            self.assertEqual(dialog.name.text(),"Codex")
            dialog.name.setText("Codex 工作室")
            for check in dialog.caps.values():
                check.setChecked(False)
            dialog.role.setCurrentIndex(dialog.role.findData("PRIMARY"))
            dialog.save()
            self.assertIn("至少勾选一项能力",dialog.error.text())
            dialog.caps["review"].setChecked(True)
            dialog.save()
            self.assertIsNotNone(dialog.created)

    def test_new_worker_can_start_on_its_own_account(self):
        if True:
            name = self.name
            w = self.window(name)
            aid = accounts.create(w.db,w.home,"codex","oauth","备用号")
            with mock.patch("game_loop_studio.runner.executable",return_value=sys.executable):
                dialog = worker_ui.NewWorkerDialog(w,"codex")
            dialog.account.setCurrentIndex(dialog.account.findData(aid))
            with mock.patch("game_loop_studio.worker_ui.QDialog.exec",return_value=QDialog.DialogCode.Accepted), \
                    mock.patch("game_loop_studio.worker_ui.NewWorkerDialog",return_value=dialog), \
                    mock.patch("PySide6.QtWidgets.QMessageBox.question",return_value=0):
                dialog.save()
                message = worker_ui.new_worker(w)
            self.assertIn("已新增工人「Codex 2」",message)
            row = w.db.execute("SELECT * FROM workers WHERE name='Codex 2'").fetchone()
            self.assertEqual((row["backend"],row["account"],row["role"],row["tags"]),("codex",aid,"PRIMARY",'["review"]'))

    def test_workers_page_button_opens_the_guided_dialog(self):
        if True:
            name = self.name
            w = self.window(name)
            seen = []
            with mock.patch("game_loop_studio.ui.new_worker",side_effect=lambda win:seen.append("workers page") or None),                     mock.patch("game_loop_studio.worker_ui.new_worker",side_effect=lambda win:seen.append("settings") or None):
                for b in w.findChildren(type(w.run_button)):
                    if b.text()=="新增工人":
                        b.click()
            self.assertEqual(sorted(seen),["settings","workers page"])

    def test_edit_dialog_validates_before_closing(self):
        if True:
            name = self.name
            w = self.window(name)
            worker = w.db.execute("SELECT * FROM workers WHERE backend='kimi'").fetchone()
            seen = {}
            def run(dialog):
                field = next(e for e in dialog.findChildren(QLineEdit) if e.text()=="Kimi Code")
                field.setText("Codex")
                save = next(b for b in dialog.findChildren(type(w.run_button)) if b.text() in ("Save","保存","&Save"))
                save.click()
                seen["open"] = dialog.result()==0
                seen["error"] = next(l.text() for l in dialog.findChildren(type(w.brand)) if l.objectName()=="error")
                return QDialog.DialogCode.Rejected
            with mock.patch.object(QDialog,"exec",run):
                worker_ui.edit_worker(w,w.db,worker)
            self.assertTrue(seen["open"])
            self.assertIn("已有名为「Codex」",seen["error"])


if __name__ == "__main__":
    unittest.main()

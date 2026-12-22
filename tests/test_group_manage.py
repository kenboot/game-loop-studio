"""Fixing a task group made by mistake: rename it, or delete it (with a backup), and import Markdown briefs from files."""
import json
import os
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM","offscreen")

from game_loop_studio import briefs,item_import,packs,projects,schema
from game_loop_studio.daemon import serve

ROOT = Path(__file__).resolve().parents[1]
MARKDOWN = "# 主菜单界面\n\n## 按钮与页签\n- 四态：normal / pressed / disabled / focus\n\n## 设置面板\n- 音量、画质、语言三页\n"


class GroupManageTest(unittest.TestCase):
    def setUp(self):
        (ROOT/".test-runs").mkdir(exist_ok=True)
        tmp = tempfile.TemporaryDirectory(dir=ROOT/".test-runs")
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)/"studio"
        self.db = schema.init(self.home)
        self.addCleanup(self.db.close)

    def test_rename_keeps_project_and_rejects_duplicates(self):
        a,_ = projects.create_group(self.db,self.home,"纸上花园","sound-pass")
        b,_ = projects.create_group(self.db,self.home,"纸上花园","ICON-B")
        self.assertEqual(projects.rename_group(self.db,a,"SOUND-A 表现音效"),"SOUND-A 表现音效")
        row = self.db.execute("SELECT name,umbrella FROM projects WHERE id=?",(a,)).fetchone()
        self.assertEqual((row["name"],row["umbrella"]),("纸上花园 · SOUND-A 表现音效","纸上花园"))
        with self.assertRaises(ValueError):
            projects.rename_group(self.db,a,"ICON-B")           # another group of the same project
        with self.assertRaises(ValueError):
            projects.rename_group(self.db,b,"  ")
        with self.assertRaises(ValueError):
            projects.rename_group(self.db,b,"A · B")

    def test_delete_removes_everything_and_keeps_a_backup(self):
        demo = packs.demo(self.db,self.home)
        keep,_ = projects.create_group(self.db,self.home,"纸上花园","ICON-B")
        item_import.import_items(self.db,keep,[{"id":"K-1","title":"留下的工作项"}])
        self.db.execute("UPDATE projects SET paused=0 WHERE id=?",(demo,))
        self.db.commit()
        serve(self.home,drain=True)                             # real runs, decisions and events for the demo group
        briefs.create(self.db,demo,MARKDOWN,filename="menu.md")
        flow_key = self.db.execute("SELECT flow_key FROM projects WHERE id=?",(demo,)).fetchone()[0]
        footprint = projects.group_footprint(self.db,demo)
        self.assertGreater(footprint["runs"],0)
        self.assertEqual(footprint["running"],0)
        iid = self.db.execute("SELECT max(id) FROM work_items WHERE project=?",(demo,)).fetchone()[0]
        self.db.execute("INSERT INTO stage_preferences(project,stage,worker,created) VALUES(?,'make','codex',0)",(demo,))
        self.db.execute("INSERT INTO item_holds VALUES(?,9999999999,'等待环境恢复')",(iid,))
        keys = [f"client_todo:{demo}",f"consistency:{iid}",f"rule_hint_off:{demo}:make"]
        self.db.executemany("INSERT INTO settings VALUES(?,'old')",[(k,) for k in keys])

        backup = projects.delete_group(self.db,self.home,demo)

        self.assertTrue(backup.is_file())
        with closing(sqlite3.connect(backup)) as old:
            self.assertEqual(old.execute("SELECT count(*) FROM projects WHERE id=?",(demo,)).fetchone()[0],1)
        self.assertIsNone(self.db.execute("SELECT 1 FROM projects WHERE id=?",(demo,)).fetchone())
        for table,column in (("work_items","project"),("briefs","project"),("digests","project"),("workflow_versions","project")):
            self.assertEqual(self.db.execute(f"SELECT count(*) FROM {table} WHERE {column}=?",(demo,)).fetchone()[0],0,table)
        self.assertEqual(self.db.execute("SELECT count(*) FROM stage_runs").fetchone()[0],0)
        self.assertFalse((self.home/"packs"/flow_key).exists())
        self.assertTrue(any(p.name.endswith(flow_key) for p in (self.home/"backups").iterdir()))
        self.assertEqual(self.db.execute("SELECT title FROM work_items WHERE project=?",(keep,)).fetchone()[0],"留下的工作项")
        self.assertEqual(self.db.execute("PRAGMA foreign_key_check").fetchall(),[])
        self.assertIsNone(self.db.execute("SELECT 1 FROM item_holds WHERE item=?",(iid,)).fetchone())
        for key in keys:
            self.assertIsNone(self.db.execute("SELECT 1 FROM settings WHERE key=?",(key,)).fetchone())

    def test_last_group_and_running_group_are_protected(self):
        only = packs.demo(self.db,self.home)
        with self.assertRaises(ValueError):
            projects.delete_group(self.db,self.home,only)
        projects.create_group(self.db,self.home,"纸上花园","ICON-B")
        with mock.patch.object(projects,"group_footprint",return_value={"running":1}):
            with self.assertRaises(ValueError) as caught:
                projects.delete_group(self.db,self.home,only)
        self.assertIn("暂停派单",str(caught.exception))


class BriefFileTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)

    def test_reads_common_encodings(self):
        for name,encoding in (("utf8.md","utf-8"),("bom.md","utf-8-sig"),("gbk.md","gbk"),("utf16.md","utf-16")):
            path = self.dir/name
            path.write_bytes(MARKDOWN.encode(encoding))
            self.assertEqual(briefs.read_file(path).replace("\r\n","\n"),MARKDOWN,name)

    def test_office_files_get_a_clear_message(self):
        path = self.dir/"需求.docx"
        path.write_bytes(b"PK\x03\x04")
        with self.assertRaises(ValueError) as caught:
            briefs.read_file(path)
        self.assertIn("另存为 .md",str(caught.exception))

    def test_markdown_headings_become_tasks(self):
        doc,issues = briefs.parse_source(MARKDOWN,"menu.md")
        self.assertEqual(doc["title"],"主菜单界面")
        self.assertEqual([t["title"] for t in doc["tasks"]],["按钮与页签","设置面板"])


class ImportFromWindowTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from PySide6.QtWidgets import QApplication
        cls.app = QApplication.instance() or QApplication([])

    def test_gbk_markdown_file_imports_into_current_group(self):
        from game_loop_studio import brief_ui
        from game_loop_studio.ui import Window
        (ROOT/".test-runs").mkdir(exist_ok=True)
        tmp = tempfile.TemporaryDirectory(dir=ROOT/".test-runs")
        self.addCleanup(tmp.cleanup)
        w = Window(Path(tmp.name)/"studio")
        w.error = self.fail
        self.addCleanup(lambda:(setattr(w,"force_close",True),w.close()))
        path = Path(tmp.name)/"主菜单.md"
        path.write_bytes(MARKDOWN.encode("gbk"))
        with mock.patch.object(brief_ui,"review",return_value="ok") as shown:
            self.assertEqual(brief_ui.import_file(w,path),"ok")
        row = w.db.execute("SELECT * FROM briefs WHERE id=?",(shown.call_args[0][1],)).fetchone()
        self.assertEqual(row["project"],w.pid)
        self.assertEqual(row["origin"],"file:主菜单.md")
        self.assertEqual(len(json.loads(row["plan"])),2)      # the two ## headings

    def test_rename_from_the_menu(self):
        from game_loop_studio.ui import Window
        (ROOT/".test-runs").mkdir(exist_ok=True)
        tmp = tempfile.TemporaryDirectory(dir=ROOT/".test-runs")
        self.addCleanup(tmp.cleanup)
        w = Window(Path(tmp.name)/"studio")
        w.error = self.fail
        self.addCleanup(lambda:(setattr(w,"force_close",True),w.close()))
        with mock.patch("game_loop_studio.ui.QInputDialog.getText",return_value=("演练组",True)):
            w.do(w.rename_group)()
        self.assertTrue(w.project.currentText().startswith("演练组 · "))
        self.assertIn("演练组",w.windowTitle())


if __name__ == "__main__":
    unittest.main()

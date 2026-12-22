"""Changing a live task group's flow: the group keeps its name, unrelated running work does not block the change,
and a stage that needs the game project is flagged before anyone gets stuck on it."""
import os
import tempfile
import time
import unittest
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM","offscreen")

from game_loop_studio import diagnosis,flows,item_import,projects,schema,store

ROOT = Path(__file__).resolve().parents[1]


class FlowChangeTest(unittest.TestCase):
    def setUp(self):
        (ROOT/".test-runs").mkdir(exist_ok=True)
        tmp = tempfile.TemporaryDirectory(dir=ROOT/".test-runs")
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)/"studio"
        self.db = schema.init(self.home)
        self.addCleanup(self.db.close)
        self.pid,_ = projects.create_group(self.db,self.home,"纸上花园","音频制作",("template","audio_production"))
        self.path = Path(self.db.execute("SELECT path FROM projects WHERE id=?",(self.pid,)).fetchone()[0])

    def revise_signoff(self):
        text = self.path.read_text("utf-8").replace("name: 试听签收","name: 文件试听签收")
        self.path.write_text(text,"utf-8")

    def test_template_does_not_require_a_game_project(self):
        self.assertEqual(diagnosis.integration_gaps(self.db,self.pid),[])
        self.assertNotIn("integrate", {s["id"] for s in flows.project_flow(self.db,self.pid)["stages"]})

    def test_frozen_item_migrates_only_when_restored(self):
        from game_loop_studio.item_control import control
        item_import.import_items(self.db,self.pid,[{"id":"OLD","title":"旧接入"}])
        iid = self.db.execute("SELECT id FROM work_items WHERE project=?",(self.pid,)).fetchone()[0]
        self.db.execute("UPDATE work_items SET stage='integrate' WHERE id=?",(iid,))
        control(self.db,iid,"remove",notes="本批不用")
        self.revise_signoff()
        flows.activate(self.db,self.path)
        self.assertEqual(self.db.execute("SELECT status FROM work_items WHERE id=?",(iid,)).fetchone()[0],"FROZEN")
        control(self.db,iid,"retry")
        self.assertEqual(self.db.execute("SELECT reason FROM decisions WHERE item=? AND resolved IS NULL",(iid,)).fetchone()[0],
                         "WORKFLOW_MIGRATION")
        self.assertEqual(self.db.execute("SELECT removed_from_batch FROM batch_items WHERE id=?",(iid,)).fetchone()[0],0)

    def test_integration_details_in_items_clear_the_flag(self):
        item_import.import_items(self.db,self.pid,[{"id":"S1","title":"破水","metadata":{"integration":{"engine":"Godot 4.3"}}}])
        self.assertEqual(diagnosis.integration_gaps(self.db,self.pid),[])

    def test_rename_survives_applying_the_flow(self):
        projects.rename_group(self.db,self.pid,"配音第二期")
        self.revise_signoff()
        flows.activate(self.db,self.path)
        self.assertEqual(self.db.execute("SELECT name FROM projects WHERE id=?",(self.pid,)).fetchone()[0],"纸上花园 · 配音第二期")

    def test_running_item_only_blocks_changes_to_its_own_stage(self):
        item_import.import_items(self.db,self.pid,[{"id":"S1","title":"破水"}])
        item = self.db.execute("SELECT id FROM work_items WHERE project=?",(self.pid,)).fetchone()[0]
        version = self.db.execute("SELECT active_version FROM projects WHERE id=?",(self.pid,)).fetchone()[0]
        with store.transaction(self.db):
            self.db.execute("UPDATE work_items SET status='RUNNING',stage='asset_produce' WHERE id=?",(item,))
            self.db.execute("""INSERT INTO stage_runs(item,version,stage,worker,attempt,status,started)
                               VALUES(?,?,'asset_produce',1,1,'RUNNING',?)""",(item,version,time.time()))
        self.revise_signoff()
        flows.activate(self.db,self.path)                       # An unrelated signoff may change during production.
        text = self.path.read_text("utf-8").replace("prompt_file: prompts/asset_produce.md","prompt_file: prompts/sound_brief.md")
        self.path.write_text(text,"utf-8")
        with self.assertRaises(ValueError) as caught:
            flows.activate(self.db,self.path)                   # but the running stage itself must wait
        self.assertIn("素材制作",str(caught.exception))


if __name__ == "__main__":
    unittest.main()

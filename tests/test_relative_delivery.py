import json
import os
import tempfile
import unittest
from pathlib import Path

import yaml

from game_loop_studio import delivery_gate, flows, item_import, packs, schema
from game_loop_studio.flow_parts import deliverables_check
from game_loop_studio.workflow import absolute_delivery, delivery_base


def supplier_flow(root):
    return {"workspaces":{"supplier":{"path":str(root),"access":"write"}},
            "stages":[{"id":"produce","kind":"agent","workdir":"supplier"},
                      {"id":"basic_check","kind":"script"},
                      {"id":"done","kind":"terminal"}]}


class RelativeDeliveryTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name)
        self.supplier = self.home/"supplier"
        self.supplier.mkdir()

    def test_relative_folder_is_anchored_to_the_producing_workspace(self):
        flow = supplier_flow(self.supplier)
        self.assertEqual(delivery_base(flow),self.supplier)
        anchored = absolute_delivery(flow,{"delivery":"validation","outputs":["a.md"]})
        self.assertEqual(Path(anchored["delivery"]),(self.supplier/"validation").resolve())
        self.assertEqual(anchored["outputs"],["a.md"])
        absolute = {"delivery":str(self.home/"elsewhere")}
        self.assertIs(absolute_delivery(flow,absolute),absolute)
        with self.assertRaisesRegex(ValueError,"越出"):
            absolute_delivery(flow,{"delivery":"../outside"})
        # No writable workspace: nothing to anchor to, so the value is kept as written.
        self.assertEqual(absolute_delivery({"stages":[]},{"delivery":"validation"}),{"delivery":"validation"})

    def test_gate_ignores_a_same_named_file_in_the_launch_directory(self):
        flow = supplier_flow(self.supplier)
        root = self.home/"launcher"
        (root/"validation").mkdir(parents=True)
        (root/"validation"/"record.txt").write_text("错误的副本","utf-8")
        meta = {"delivery":"validation","outputs":"record.txt"}
        previous = Path.cwd()
        try:
            os.chdir(root)
            files,problem = delivery_gate.inspect(flow,meta)
            self.assertFalse(files)
            self.assertIn(str((self.supplier/"validation").resolve()),problem)
            target = self.supplier/"validation"/"record.txt"
            target.parent.mkdir()
            target.write_text("已签收的副本","utf-8")
            self.assertEqual(delivery_gate.inspect(flow,meta),([str(target.resolve())],""))
        finally:
            os.chdir(previous)

    def test_startup_migrates_signed_paths_using_their_run_version_and_queue_using_current_version(self):
        from contextlib import closing
        with closing(schema.init(self.home)) as db:
            pid = packs.demo(db,self.home)
            path = Path(db.execute("SELECT path FROM projects WHERE id=?",(pid,)).fetchone()[0])
            flow = yaml.safe_load(path.read_text("utf-8-sig"))
            flow["stages"][0]["workdir"] = "supplier"
            flow["workspaces"] = {"supplier":{"path":str(self.supplier),"access":"write"}}
            flows.activate(db,path,source=yaml.safe_dump(flow),write=True)
            old = db.execute("SELECT active_version FROM projects WHERE id=?",(pid,)).fetchone()[0]
            db.execute("UPDATE work_items SET metadata=json_set(metadata,'$.delivery','validation') WHERE id IN (1,2)")
            db.execute("UPDATE work_items SET status='DONE',stage='done' WHERE id=1")
            db.execute("""INSERT INTO stage_runs(item,version,stage,attempt,status,verdict,started,finished)
                VALUES(1,?,'prepare',1,'COMPLETED','PASS',1,2)""",(old,))
            new_root = self.home/"supplier-v2"
            flow["workspaces"]["supplier"]["path"] = str(new_root)
            flows.activate(db,path,source=yaml.safe_dump(flow),write=True)
            db.execute("DELETE FROM settings WHERE key='anchored_deliveries_v1'")
        for _ in range(2):
            with closing(schema.init(self.home)) as db:
                paths = dict(db.execute("SELECT id,json_extract(metadata,'$.delivery') FROM work_items WHERE id IN (1,2)"))
                self.assertEqual(paths,{1:str((self.supplier/"validation").resolve()),2:str((new_root/"validation").resolve())})

    def test_basic_check_finds_files_the_producer_wrote_in_its_workdir(self):
        """The check script runs in its own run folder; a relative delivery must still point at the supplier copy."""
        folder = self.supplier/"validation"
        folder.mkdir()
        (folder/"FEEL_合入记录.md").write_text("合入完成","utf-8")
        run = self.home/"run"
        run.mkdir()
        metadata = absolute_delivery(supplier_flow(self.supplier),{"delivery":"validation","outputs":["FEEL_合入记录.md"]})
        item = {"stage":"basic_check","metadata":metadata,
                "previous_result":{"attachments":[str(folder/"FEEL_合入记录.md")]}}
        here = os.getcwd()
        os.chdir(run)
        self.addCleanup(os.chdir,here)
        _,_,problems = deliverables_check.check(item)
        self.assertEqual(problems,[])

    def test_import_stores_an_absolute_delivery(self):
        db = schema.init(self.home)
        self.addCleanup(db.close)
        pid = packs.demo(db,self.home)
        path = Path(db.execute("SELECT path FROM projects WHERE id=?",(pid,)).fetchone()[0])
        flow = yaml.safe_load(path.read_text("utf-8-sig"))
        flow["workspaces"] = {"supplier":{"path":str(self.supplier),"access":"write"}}
        flow["stages"][0]["workdir"] = "supplier"
        flows.activate(db,path,source=yaml.safe_dump(flow,allow_unicode=True),write=True)
        item_import.import_items(db,pid,[{"id":"BR-07","title":"实机签收","metadata":{"delivery":"validation"}}])
        stored = json.loads(db.execute("SELECT metadata FROM work_items WHERE external_id='BR-07'").fetchone()[0])
        self.assertEqual(Path(stored["delivery"]),(self.supplier/"validation").resolve())


if __name__ == "__main__":
    unittest.main()

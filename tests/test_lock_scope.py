"""Workers with spare concurrency must not wait on each other just because their items live in the same supplier
folder: a run locks what it writes (its own delivery folder), and directory locks nest so whole-folder work stays safe."""
import os
import tempfile
import time
import unittest
from pathlib import Path

import yaml

os.environ.setdefault("QT_QPA_PLATFORM","offscreen")

from game_loop_studio import flows,item_import,scheduler,schema,store

ROOT = Path(__file__).resolve().parents[1]


class LockScopeTest(unittest.TestCase):
    def setUp(self):
        (ROOT/".test-runs").mkdir(exist_ok=True)
        tmp = tempfile.TemporaryDirectory(dir=ROOT/".test-runs")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.home = self.root/"studio"
        self.supplier = self.root/"Example Assets"
        (self.supplier/"shared_models").mkdir(parents=True)
        self.db = schema.init(self.home)
        self.addCleanup(self.db.close)
        pack = self.home/"packs"/"lock_flow"
        pack.mkdir(parents=True)
        (pack/"produce.md").write_text("只写本项交付目录。","utf-8")
        self.flow = {"schema_version":1,"id":"lock_flow","name":"锁测试","entry":"produce",
                     "capabilities":{"produce":"制作"},
                     "workspaces":{"supplier":{"path":str(self.supplier),"access":"write"}},
                     "stages":[{"id":"produce","name":"制作","kind":"agent","required_capabilities":["produce"],
                                "prompt_file":"produce.md","workdir":"supplier","transitions":{"PASS":"done"}},
                               {"id":"done","name":"完成","kind":"terminal"}]}
        self.path = pack/"workflow.yaml"
        self.path.write_text(yaml.safe_dump(self.flow,allow_unicode=True),"utf-8")
        self.pid = flows.activate(self.db,self.path)
        store.set_paused(self.db,self.pid,False)
        with store.transaction(self.db):
            self.db.execute("""UPDATE workers SET role='PRIMARY',capacity=2,tags='["produce"]' WHERE backend='agy'""")
            self.db.execute("UPDATE workers SET role='DISABLED' WHERE backend!='agy'")
        deliver = lambda key:str(self.supplier/"shared_models"/f"ICON-A-{key}")
        item_import.import_items(self.db,self.pid,[{"id":k,"title":k,"metadata":{"delivery":deliver(k)}} for k in ("PLANT-A","PLANT-B")]
                           +[{"id":"ALL","title":"整理总表","metadata":{}}])

    def item(self, key):
        return self.db.execute("SELECT * FROM work_items WHERE external_id=?",(key,)).fetchone()

    def stage(self):
        return flows.project_flow(self.db,self.pid)["stages"][0]

    def test_denied_supplier_delivery_gets_one_bounded_retry_before_escalation(self):
        iid = self.item("PLANT-A")["id"]
        with store.transaction(self.db):
            self.db.execute("""UPDATE workers SET role='PRIMARY', tags='["produce"]' WHERE backend='codex'""")
        first = scheduler.claim(self.db,item_id=iid)
        denial = {"verdict":"BLOCKED","summary":"交付目录拒绝写入","feedback":"未能更新本次文件"}
        scheduler.finish(self.db,first,"COMPLETED",denial,"")
        self.assertFalse(self.db.execute("SELECT 1 FROM decisions WHERE resolved IS NULL").fetchone())
        second = scheduler.claim(self.db,item_id=iid)
        self.assertNotEqual(first["worker"]["id"],second["worker"]["id"])
        scheduler.finish(self.db,second,"COMPLETED",denial,"")
        self.assertEqual(self.db.execute("SELECT reason FROM decisions WHERE resolved IS NULL AND item=?",
                                         (iid,)).fetchone()[0],"STAGE_BLOCKED")

    def test_a_run_locks_its_own_delivery_folder(self):
        flow = flows.project_flow(self.db,self.pid)
        self.assertEqual(scheduler.write_scope(self.item("PLANT-A"),self.stage(),flow),
                         (self.supplier/"shared_models"/"ICON-A-PLANT-A").resolve())
        self.assertEqual(scheduler.write_scope(self.item("ALL"),self.stage(),flow),self.supplier.resolve())
        for variant in ({"lock_scope":"workspace"},):
            self.assertEqual(scheduler.write_scope(self.item("PLANT-A"),{**self.stage(),**variant},flow),self.supplier.resolve())
        git_flow = {**flow,"workspaces":{"supplier":{"path":str(self.supplier),"git_write":True}}}
        self.assertEqual(scheduler.write_scope(self.item("PLANT-A"),self.stage(),git_flow),self.supplier.resolve())
        outside = dict(self.item("PLANT-A"))
        outside["metadata"] = '{"delivery":"D:/elsewhere/PLANT-A"}'
        self.assertEqual(scheduler.write_scope(outside,self.stage(),flow),self.supplier.resolve())

    def test_directory_locks_nest(self):
        key = scheduler.workspace_key
        f12,f13,whole = (key(self.supplier/"shared_models"/"ICON-A-PLANT-A"),
                         key(self.supplier/"shared_models"/"ICON-A-PLANT-B"),key(self.supplier))
        self.assertIsNone(scheduler.lock_conflict({f13},{f12}))
        self.assertEqual(scheduler.lock_conflict({whole},{f12}),f12)
        self.assertEqual(scheduler.lock_conflict({f12},{whole}),whole)
        self.assertIsNone(scheduler.lock_conflict({key(self.root/"Example Assets2")},{whole}))    # a sibling sharing a prefix
        self.assertEqual(scheduler.lock_conflict({"item:3"},{"item:3"}),"item:3")

    def test_items_in_the_same_supplier_folder_run_side_by_side(self):
        first = scheduler.claim(self.db)
        second = scheduler.claim(self.db)
        self.assertEqual({first["item"]["external_id"],second["item"]["external_id"]},{"PLANT-A","PLANT-B"})
        self.assertEqual(first["worker"]["id"],second["worker"]["id"])          # one worker, both slots in use
        self.assertIsNone(scheduler.claim(self.db))                             # capacity 2 is the only limit now
        flow = flows.project_flow(self.db,self.pid)
        locked = {r[0] for r in self.db.execute("SELECT key FROM resource_locks")}
        with store.transaction(self.db):
            self.db.execute("UPDATE workers SET capacity=3 WHERE backend='agy'")
        worker,_,reason = scheduler.find_worker(self.item("ALL"),self.stage(),flow,scheduler.worker_roster(self.db),
                                                locked,time.time())
        self.assertIsNone(worker)                                               # whole-folder work waits for both
        self.assertIn("等待目录",reason)
        self.assertIn("释放",reason)

    def test_flow_validation_knows_lock_scope(self):
        bad = {**self.flow,"stages":[{**self.flow["stages"][0],"lock_scope":"item"},self.flow["stages"][1]]}
        self.path.write_text(yaml.safe_dump(bad,allow_unicode=True),"utf-8")
        with self.assertRaises(ValueError):
            flows.activate(self.db,self.path)


if __name__ == "__main__":
    unittest.main()

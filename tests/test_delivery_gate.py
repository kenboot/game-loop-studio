import tempfile
import unittest
from pathlib import Path

import yaml

from game_loop_studio import briefs, flows, item_control, item_import, packs, scheduler, schema


class DeliveryGateTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name)
        self.db = schema.init(self.home)
        self.addCleanup(self.db.close)
        self.pid = packs.demo(self.db,self.home)
        path = Path(self.db.execute("SELECT path FROM projects WHERE id=?",(self.pid,)).fetchone()[0])
        self.flow = yaml.safe_load(path.read_text("utf-8-sig"))
        make,check = self.flow["stages"][:2]
        make["skip_if"] = check["skip_if"] = "item.metadata.owner == 'external'"
        check["script"] = "scripts/deliverables_check.py"
        (path.parent/check["script"]).write_text("# test fixture","utf-8")
        flows.activate(self.db,path,source=yaml.safe_dump(self.flow),write=True)
        self.output = self.home/"delivery"
        self.output.mkdir()

    def add(self, key, **fields):
        item_import.import_items(self.db,self.pid,[{"id":key,"title":key,**fields}])
        return self.db.execute("SELECT id FROM work_items WHERE project=? AND external_id=?",(self.pid,key)).fetchone()[0]

    def claim(self, item):
        return scheduler.claim(self.db,item_id=item)

    def test_shared_external_handoff_holds_fourteen_children_and_wakes_on_delivery(self):
        parent = self.add("SAMPLE",metadata={"owner":"external","delivery":str(self.output)})
        children = [self.add(f"BATCH-{n}",depends_on=[["SAMPLE","prepare" if n==0 else "DONE"]]) for n in range(14)]
        (self.output/".gitkeep").write_text("ignored","utf-8")
        handoff = self.output/"style.md"
        handoff.touch()
        self.assertIsNone(self.claim(parent))
        for child in children:
            self.assertIsNone(self.claim(child))
        self.assertFalse(self.db.execute("SELECT 1 FROM decisions WHERE resolved IS NULL").fetchone())
        self.assertIsNotNone(self.claim(self.add("UNRELATED")))
        handoff.write_text("signed baseline","utf-8")
        self.assertIsNone(self.claim(parent))
        self.assertIsNone(self.claim(children[0]))
        decision = self.db.execute("SELECT id FROM decisions WHERE item=? AND resolved IS NULL",(parent,)).fetchone()[0]
        handoff.unlink()
        with self.assertRaisesRegex(ValueError,"等待交付"):
            item_control.control(self.db,parent,"approve",decision_id=decision)
        handoff.write_text("signed baseline","utf-8")
        item_control.control(self.db,parent,"approve",notes="采用此版",decision_id=decision)
        # A previously signed item, including a legacy DONE row, cannot unlock a missing delivery.
        handoff.unlink()
        for child in children:
            self.assertFalse(scheduler.dependencies_ready(self.db,child))
        handoff.write_text("restored baseline","utf-8")
        self.assertTrue(all(scheduler.dependencies_ready(self.db,c) for c in children))
        actual = self.claim(children[1])["item"]["upstream_items"]["SAMPLE"]
        self.assertEqual([Path(p) for p in actual["delivery_files"]],[handoff.resolve()])
        self.assertEqual(actual["gate_approval"]["notes"],"采用此版")

    def test_missing_named_output_is_reworked_without_holding_an_earlier_milestone(self):
        parent = self.add("DRAW",metadata={"delivery":str(self.output),"outputs":["art.png","style.md"]})
        early = self.add("EARLY",depends_on=[["DRAW","prepare"]])
        art = self.output/"art.png"
        art.write_bytes(b"fixture")
        job = self.claim(parent)
        scheduler.finish(self.db,job,"COMPLETED",{"verdict":"PASS","summary":"已制作","attachments":[str(art)]},"")
        self.assertTrue(scheduler.dependencies_ready(self.db,early))
        check = self.claim(parent)
        scheduler.finish(self.db,check,"COMPLETED",{"verdict":"PASS","summary":"检查"},"")
        new = self.claim(parent)
        self.assertEqual(new["stage"]["id"],"prepare")
        self.assertIn("style.md",new["item"]["rework_trail"][-1]["feedback"])
        self.assertFalse(self.db.execute("SELECT 1 FROM decisions WHERE resolved IS NULL").fetchone())

    def test_signed_parent_releases_children_and_hands_over_every_matching_file(self):
        path = Path(self.db.execute("SELECT path FROM projects WHERE id=?",(self.pid,)).fetchone()[0])
        make = self.flow["stages"][0]
        make.update(kind="agent",prompt_file="make.md")
        make.pop("script")
        (path.parent/"make.md").write_text("Produce the asset","utf-8")
        flows.activate(self.db,path,source=yaml.safe_dump(self.flow),write=True)
        self.db.execute("""UPDATE workers SET role='PRIMARY',tags='["verify"]' WHERE backend='codex'""")
        parent = self.add("SAMPLE",metadata={"owner":"external","delivery":str(self.output),"outputs":["*.md"]})
        files = [self.output/name for name in ("colors.md","scale.md")]
        for file in files:
            file.write_text("Signed baseline","utf-8")
        child = self.add("DRAW",depends_on=[["SAMPLE","DONE"]])
        self.assertIsNone(self.claim(child))
        self.assertIsNone(self.claim(parent))
        item_control.control(self.db,parent,"approve")
        self.assertEqual(self.db.execute("SELECT status FROM work_items WHERE id=?",(child,)).fetchone()[0],"QUEUED")
        job = self.claim(child)
        self.assertEqual(list(map(Path,job["item"]["upstream_items"]["SAMPLE"]["delivery_files"])),
                         [file.resolve() for file in files])
        incoming = "请提供 SAMPLE 的签收文件"
        self.assertIn("scale.md",scheduler.referenced_delivery(job["item"],incoming))
        self.assertFalse(scheduler.referenced_delivery(job["item"],"请提供其他组的签收文件"))
        self.assertEqual(job["stage"]["kind"],"agent")
        for count in (0,1):
            scheduler.finish(self.db,job,"COMPLETED",{"verdict":"NEED_HUMAN","summary":incoming},"")
            self.assertEqual(self.db.execute("SELECT count(*) FROM decisions WHERE item=? AND resolved IS NULL",(child,)).fetchone()[0],count)
            if not count:
                job=self.claim(child)
                self.assertIn("scale.md",job["item"]["feedback"])

    def test_only_the_source_is_flagged_in_the_plan_and_pure_decisions_still_work(self):
        doc = {"tasks":[{"id":"BASE","title":"定调","metadata":{"owner":"external","delivery":str(self.output)}},
                        {"id":"A","title":"烟","depends_on":["BASE"]},{"id":"B","title":"火","depends_on":["BASE"]}]}
        _,issues,*_ = briefs.calibrate(self.db,self.pid,doc)
        relevant = [p for p in issues if "跳过全部制作" in p["message"]]
        self.assertEqual([p["task"] for p in relevant],["BASE"])
        item = self.add("BUDGET",metadata={"owner":"external","delivery":str(self.output),"outputs":[]})
        self.assertIsNone(self.claim(item))
        decision = self.db.execute("SELECT id FROM decisions WHERE item=? AND resolved IS NULL",(item,)).fetchone()[0]
        item_control.control(self.db,item,"approve",decision_id=decision)
        self.assertIsNotNone(self.claim(self.add("START",depends_on=[["BUDGET","DONE"]])))

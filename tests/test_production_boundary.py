import tempfile
import unittest
import zipfile
from pathlib import Path

import yaml

from game_loop_studio import customer, delivery_access, delivery_gate, flows, inputs, item_import, library, packs, scheduler, schema
from game_loop_studio.production_boundary import check_job


class ProductionBoundaryTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.home = self.root/"studio"
        self.db = schema.init(self.home)
        self.addCleanup(self.db.close)

    def test_select_asset_but_reject_game_repo_cache_and_enclosing_directory(self):
        game = self.root/"Game"
        assets = game/"art"
        assets.mkdir(parents=True)
        sprite = assets/"sprite.png"
        sprite.write_bytes(b"image")
        (game/"project.godot").touch()
        self.assertEqual(library.expand([assets],[".png"]),[sprite])
        for path in (game, self.root):
            with self.subTest(path=path), self.assertRaises(ValueError):
                library.expand([path],[".png"])
        (game/"project.godot").unlink()
        for marker in (".git",".godot"):
            (game/marker).touch()
            with self.assertRaises(ValueError):
                library.expand([game],[])
            (game/marker).unlink()
        archive = self.root/"assets.zip"
        with zipfile.ZipFile(archive,"w") as z:
            z.writestr("effects/sprite.png",b"image")
        self.assertEqual(library.expand([archive],[]),[archive])
        with zipfile.ZipFile(archive,"a") as z:
            z.writestr("Game/.git/HEAD","ref")
        with self.assertRaisesRegex(ValueError,"压缩包"):
            library.expand([archive],[])

    def test_claim_and_write_probe_do_not_recreate_retired_copy(self):
        pid = packs.demo(self.db,self.home)
        target = self.home/"integration"/"EFFECT-A"/"game"/"out"
        item_import.import_items(self.db,pid,[{"id":"OLD","title":"旧交付","metadata":{"delivery":str(target)}}])
        iid = self.db.execute("SELECT id FROM work_items WHERE external_id='OLD'").fetchone()[0]
        self.assertIsNone(scheduler.claim(self.db,item_id=iid))
        self.assertIn("旧工程副本",self.db.execute("SELECT question FROM decisions WHERE item=?",(iid,)).fetchone()[0])
        self.assertFalse(self.db.execute("SELECT 1 FROM stage_runs WHERE item=?",(iid,)).fetchone())
        self.assertIn("旧工程副本",inputs.delivery_unwritable(str(target)))
        self.assertFalse((self.home/"integration").exists())

    def test_embedded_project_blocks_file_signoff(self):
        pid = packs.demo(self.db,self.home)
        flow = flows.project_flow(self.db,pid)
        folder = self.home/"delivery"
        project = folder/"effects"
        project.mkdir(parents=True)
        (project/"project.godot").touch()
        message = delivery_gate.before_gate(flow,flow["stages"][-1],{"delivery":str(folder)})
        self.assertIn("完整工程",message)

    def test_read_only_reference_may_not_become_output(self):
        game = self.root/"Game"
        game.mkdir()
        flow = {"workspaces":{"game":{"path":str(game),"access":"read"}}}
        check_job(self.home,flow,{},{"delivery":str(self.home/"delivery")})
        with self.assertRaises(ValueError):
            check_job(self.home,flow,{},{"delivery":str(game/"asset")})
        (game/"project.godot").touch()
        with self.assertRaises(ValueError):
            check_job(self.home,{}, {},{"delivery":str(game/"asset")})
        self.assertFalse((game/"asset").exists())

    def test_probe_and_customer_export_respect_registered_game_without_engine_marker(self):
        pid, pack = packs.load_pack(self.db,self.home,"audio_production")
        game = self.root/"external"
        game.mkdir()
        flow = flows.project_flow(self.db,pid)
        flow["workspaces"] = {"game":{"path":str(game),"access":"read"}}
        flows.activate(self.db,pack/"workflow.yaml",yaml.safe_dump(flow,allow_unicode=True))
        target = game/"assets"
        stage = {"kind":"agent","required_capabilities":["produce"]}
        self.assertIn("只读",delivery_access.problem(flow,stage,{"delivery":str(target)},fresh=True))
        with self.assertRaisesRegex(ValueError,"只读"):
            customer.export(self.db,pid,target)
        self.assertFalse(target.exists())

    def test_customer_export_checks_the_last_item_before_publishing_the_first(self):
        pid = packs.demo(self.db,self.home)
        for key in ("FIRST","SECOND"):
            folder = library.item_folder(self.home,"local_demo",key)
            folder.mkdir(parents=True)
            (folder/"preview.png").write_bytes(b"preview")
            item_import.import_items(self.db,pid,[{"id":key,"title":key,"metadata":{"delivery":str(folder)}}])
        (folder/"project.godot").touch()
        target = self.root/"export"
        with self.assertRaisesRegex(ValueError,"工程"):
            customer.export(self.db,pid,target,include_unfinished=True)
        self.assertFalse(target.exists())
        (folder/"project.godot").unlink()
        with self.assertRaises(ValueError):
            customer.export(self.db,pid,folder/"export",include_unfinished=True)
        self.assertFalse((folder/"export").exists())
        self.assertEqual(customer.export(self.db,pid,target,include_unfinished=True),(2,2))

    def test_migration_retires_paths_but_preserves_receipts_and_unfinished_gate(self):
        pid,pack = packs.load_pack(self.db,self.home,"audio_production")
        path = pack/"workflow.yaml"
        flow = yaml.safe_load(path.read_text("utf-8"))
        previous = {"id":"in_game","name":"实机验收","kind":"agent","game_project":"test",
                    "prompt_file":"prompts/mix_review.md","transitions":{"PASS":"done"}}
        flow["stages"].insert(-1,previous)
        flow["stages"][-3]["transitions"]["PASS"] = "in_game"
        flow["workspaces"] = {"game":{"path":str(self.home/"integration"/"game"),"git_write":True}}
        flow["game_variant"] = {"parked":[],"changes":{}}
        old = yaml.safe_dump(flow,allow_unicode=True,sort_keys=False)
        path.write_text(old,"utf-8")
        version = self.db.execute("SELECT active_version FROM projects WHERE id=?",(pid,)).fetchone()[0]
        self.db.execute("UPDATE workflow_versions SET source=? WHERE id=?",(old,version))
        item_import.import_items(self.db,pid,[{"id":"pending","title":"待验收","stage":"in_game"}])
        flows.migrate_delivery_boundary(self.db,self.home)
        active = flows.project_flow(self.db,pid)
        self.assertNotIn("game_variant",active)
        self.assertNotIn("game",active["workspaces"])
        self.assertNotIn("in_game",[s["id"] for s in active["stages"]])
        self.assertEqual(self.db.execute("SELECT source FROM workflow_versions WHERE id=?",(version,)).fetchone()[0],old)
        self.assertEqual(self.db.execute("SELECT reason FROM decisions WHERE resolved IS NULL").fetchone()[0],"WORKFLOW_MIGRATION")
        self.assertFalse(self.db.execute("SELECT 1 FROM work_items WHERE status='DONE'").fetchone())
        before = self.db.total_changes
        flows.migrate_delivery_boundary(self.db,self.home)
        self.assertEqual(self.db.total_changes,before)

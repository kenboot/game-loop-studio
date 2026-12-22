import json
import hashlib
import runpy
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from game_loop_studio import flows,packs,schema
from game_loop_studio.runner import agent_command,output_snapshot,unchanged_outputs

ROOT = Path(__file__).resolve().parents[1]


class PackBoundaryTest(unittest.TestCase):
    def test_review_evidence_survives_rework_and_duplicate_names(self):
        from game_loop_studio.runner import freeze_evidence,check_review_evidence
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp).resolve()
            run=root/"run"
            run.mkdir()
            local=run/"metrics.json"
            local.write_text("{}")
            files=[]
            for name in ("sun","rain"):
                path=root/name/"preview.png"
                path.parent.mkdir()
                path.write_bytes(name.encode())
                files.append(path)
            snapshot=freeze_evidence([str(local),*map(str,files),str(files[0])],root,run)
            frozen=list(snapshot.values())
            files[0].write_bytes(b"new revision")
            review={"kind":"agent","required_capabilities":["review"]}
            self.assertIn(str(files[0]),check_review_evidence(review,{"verdict":"PASS"},snapshot))
            self.assertEqual(frozen[0],str(local))
            self.assertEqual([Path(p).read_bytes() for p in frozen[1:]],[b"sun",b"rain"])
            self.assertTrue(all(Path(p).is_relative_to(run) for p in frozen))
            self.assertEqual(json.loads((run/"evidence-sources.json").read_text()),dict(zip(map(str,files),frozen[1:])))

    def setUp(self):
        (ROOT/".test-runs").mkdir(exist_ok=True)
        self.tmp = tempfile.TemporaryDirectory(dir=ROOT/".test-runs")
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name)/"studio"
        self.db = schema.init(self.home)
        self.addCleanup(self.db.close)

    def test_changed_outputs_detects_unchanged_delivery(self):
        delivery = Path(self.tmp.name)/"delivery"
        (delivery/"exports").mkdir(parents=True)
        model = delivery/"exports"/"a.glb"
        model.write_bytes(b"v1")
        stage = {"changed_outputs":["exports/*.glb"]}
        snap = output_snapshot(stage,{"delivery":str(delivery)})
        self.assertIn("与领单时相同",unchanged_outputs(snap))
        model.write_bytes(b"v2")
        self.assertEqual(unchanged_outputs(snap),"")
        self.assertIsNone(output_snapshot({},{"delivery":str(delivery)}))

    def test_refresh_upgrades_pristine_copy_and_keeps_edited_files(self):
        dest = self.home/"packs"/"local_demo"
        shutil.copytree(packs.builtin("local_demo"),dest,ignore=shutil.ignore_patterns("__pycache__"))
        script = dest/"scripts"/"demo.py"
        old = script.read_text("utf-8").replace(
            '        # stage_results holds the latest receipt of every upstream stage, so the check reads prepare\'s delivery directly.\n'
            '        upstream = item.get("stage_results",{}).get("prepare") or item["previous_result"]\n'
            '        delivery = next((Path(p) for p in upstream.get("attachments",[])',
            '        delivery = next((Path(p) for p in item["previous_result"].get("attachments",[])')
        script.write_text(old,"utf-8")
        if packs.fingerprint(script) not in packs.SHIPPED["local_demo"]["scripts/demo.py"]:
            self.skipTest("旧版指纹与测试重建内容不一致")
        pid = packs.demo(self.db,self.home)
        notes = packs.refresh_builtin(self.db,self.home)
        self.assertTrue(any("已升级内置包 local_demo" in n for n in notes),notes)
        self.assertIn("stage_results",script.read_text("utf-8"))
        script.write_text(script.read_text("utf-8")+"\n# 本地修改\n","utf-8")
        notes = packs.refresh_builtin(self.db,self.home)
        self.assertTrue(any("保留未覆盖" in n for n in notes),notes)
        self.assertIn("本地修改",script.read_text("utf-8"))
        self.assertEqual(self.db.execute("SELECT count(*) FROM events WHERE kind='PACK' AND project=?",(pid,)).fetchone()[0],2)

    def test_declared_importer_syncs_items(self):
        pack = Path(self.tmp.name)/"pack"
        (pack/"scripts").mkdir(parents=True)
        (pack/"p.md").write_text("制作","utf-8")
        (pack/"scripts"/"items.py").write_text(
            "def read_items(count='2'):\n    return [{'id':f'T{n}','title':f'任务 {n}'} for n in range(int(count))]\n","utf-8")
        (pack/"workflow.yaml").write_text(json.dumps({"schema_version":1,"id":"sync_demo","name":"同步","capabilities":{},
            "importer":{"script":"scripts/items.py","label":"同步测试清单"},
            "stages":[{"id":"a","name":"制作","kind":"agent","prompt_file":"p.md","transitions":{"PASS":"z"}},
                      {"id":"z","name":"完成","kind":"terminal"}]},ensure_ascii=False),"utf-8")
        pid = flows.activate(self.db,pack/"workflow.yaml")
        self.assertEqual(packs.importer(self.db,pid)[1],"同步测试清单")
        self.assertEqual(packs.sync(self.db,pid,count="3"),3)
        demo = packs.demo(self.db,self.home)
        with self.assertRaisesRegex(ValueError,"没有声明 importer"):
            packs.sync(self.db,demo)


if __name__ == "__main__":
    unittest.main()

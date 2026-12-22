import json
import runpy
import subprocess
import tempfile
import unittest
import wave
from pathlib import Path

from game_loop_studio import briefs, flows, group_policy, item_control, item_import, packs, projects, runner, scheduler, schema, store, workspaces


ROOT = Path(__file__).resolve().parents[1]


class GameTemplateTest(unittest.TestCase):
    def setUp(self):
        root = ROOT / ".test-runs"
        root.mkdir(exist_ok=True)
        tmp = tempfile.TemporaryDirectory(dir=root)
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.home = self.root / "studio"
        self.db = schema.init(self.home)
        self.addCleanup(self.db.close)

    def test_new_templates_return_to_production_then_deliver(self):
        start = {"id":"ask","text":"进港吗？","choices":[{"label":"进港","next":"in"},{"label":"离开","next":"out"}]}
        ends = [{"id":n,"text":n,"ending":True} for n in ("in","out")]
        cases = [
            ("level_layout","DOCK","layout.txt","S#E\n.#*","S.E\n.#*"),
            ("quest_dialogue","HARBOR-PASS","dialogue.json",
             json.dumps({"entry":"ask","nodes":[start,ends[0]]}),json.dumps({"entry":"ask","nodes":[start,*ends]})),
            ("game_localization","BAG-EN","strings.json",json.dumps({"locale":"en","strings":{"bag.full":"Full"}}),
             json.dumps({"locale":"en","strings":{"bag.full":"Full","bag.added":"{count} × {item}"}})),
        ]
        self.db.execute("""UPDATE workers SET role='PRIMARY',tags='["produce","review"]' WHERE backend='codex'""")
        for template, key, name, invalid, valid in cases:
            with self.subTest(template=template):
                pid,_ = projects.create_group(self.db,self.home,"样例",template,("template",template))
                briefs.confirm(self.db,briefs.pending(self.db,pid)[0]["id"])
                iid = self.db.execute("SELECT id FROM work_items WHERE project=? AND external_id=?",(pid,key)).fetchone()[0]
                next_job = lambda: scheduler.claim(self.db,item_id=iid)
                for data, wanted in ((invalid,"REWORK"),(valid,"PASS")):
                    job = next_job()
                    self.assertEqual(job["stage"]["id"],"produce")
                    artifact = self.root / name
                    artifact.write_text(data,"utf-8")
                    result = {"verdict":"PASS","summary":"制作","attachments":[str(artifact)]}
                    scheduler.finish(self.db,job,"COMPLETED",result,"log")
                    job = next_job()
                    self.assertEqual(job["stage"]["kind"],"script")
                    state,result,log = runner.execute(self.home,job)
                    self.assertEqual((state,result["verdict"]),("COMPLETED",wanted),result)
                    scheduler.finish(self.db,job,state,result,log)
                review = next_job()
                self.assertEqual(review["stage"]["id"],"review")
                scheduler.finish(self.db,review,"COMPLETED",{"verdict":"PASS","summary":"复核","attachments":[str(artifact)]},"log")
                self.assertIsNone(next_job())
                self.assertIsNotNone(self.db.execute("SELECT 1 FROM decisions WHERE item=? AND resolved IS NULL",(iid,)).fetchone())
                item_control.control(self.db,iid,"approve")
                self.assertEqual(self.db.execute("SELECT status FROM work_items WHERE id=?",(iid,)).fetchone()[0],"DONE")

    def test_templates_route_file_delivery_and_reject_game_mode(self):
        repo = self.root / "game"
        repo.mkdir()
        for cmd in (["init","-q"],["config","user.name","Template Test"],["config","user.email","test@example.invalid"],
                    ["-c","commit.gpgsign=false","commit","--allow-empty","-qm","initial"]):
            subprocess.run(["git",*cmd],cwd=repo,check=True,capture_output=True)
        cases = [("audio_production","mix_review","listen_signoff","asset_produce"),
                 ("ui_art_landing","asset_check","art_signoff","asset_export"),
                 ("interaction_polish","design_review","signoff","design"),
                 ("numeric_tuning","experience_review","designer_signoff","model_tables")]
        for key, predecessor, signoff, rework in cases:
            with self.subTest(template=key):
                pid,_ = projects.create_from_template(self.db,self.home,key,key)
                old_nodes = [s["id"] for s in flows.project_flow(self.db,pid)["stages"]]
                group_policy.set_delivery(self.db,self.home,pid,group_policy.FILES)
                slim = {s["id"]:s for s in flows.project_flow(self.db,pid)["stages"]}
                self.assertEqual(slim[predecessor]["transitions"]["PASS"],signoff)
                self.assertEqual(slim[signoff]["transitions"]["REWORK"],rework)
                self.assertFalse(group_policy.settings(self.db,pid)["integration_names"])
                item_import.import_items(self.db,pid,[{"id":"WAIT","title":"待签收"}])
                iid = self.db.execute("SELECT id FROM work_items WHERE project=? AND external_id='WAIT'",(pid,)).fetchone()[0]
                self.db.execute("UPDATE work_items SET stage=? WHERE id=?",(signoff,iid))
                store.open_decision(self.db,iid,"STAGE_NEED_HUMAN","核对文件")
                with self.assertRaisesRegex(ValueError,"项目侧"):
                    group_policy.set_delivery(self.db,self.home,pid,group_policy.INTEGRATE,str(repo))
                flow = flows.project_flow(self.db,pid)
                self.assertEqual([s["id"] for s in flow["stages"]],old_nodes)
                self.assertNotIn("game_variant",flow)
                self.assertEqual(self.db.execute("SELECT stage FROM work_items WHERE id=?",(iid,)).fetchone()[0],signoff)
                self.assertFalse((repo.parent/".gls-worktrees").exists())

    @staticmethod
    def before_typed(text):
        """The audio flow as shipped before it declared inputs, fields and deliverables."""
        out, skipping = [], False
        for line in text.splitlines(keepends=True):
            if line.startswith("# 类型化模板："):
                continue
            if line.startswith("# 规格写在工作项 metadata.audio；"):
                out.append('# 规格写在工作项 metadata.audio，例如 {"sample_rate":48000,"channels":2,"min_sec":0.2,"max_sec":3,"loop":false}。\n')
                continue
            if line.startswith(("inputs:","fields:","deliverables:")):
                skipping = True
                continue
            if skipping and line.startswith("stages:"):
                skipping = False
            if not skipping:
                out.append(line)
        return "".join(out)

    def test_upgrade_pristine_cloned_template_and_preserve_user_edits(self):
        for version in ("before typed","before game stages"):
            with self.subTest(version=version):
                pid,_ = projects.create_from_template(self.db,self.home,"audio_production","旧音频组 "+version)
                pack = group_policy.pack_dir(self.db,pid)
                path = pack/"workflow.yaml"
                current = path.read_text("utf-8")
                legacy = self.before_typed(current)
                if version=="before game stages":
                    legacy = "".join(line for line in legacy.splitlines(keepends=True)
                                     if not line.lstrip().startswith(("game_project:", "files_question:")))
                flows.activate(self.db,path,legacy,write=True)
                custom = pack/"prompts"/"integrate.md"
                custom.write_text("制作组自己的总线与接入说明","utf-8")
                self.assertTrue(packs.refresh_template_copies(self.db,self.home))
                self.assertEqual(path.read_text("utf-8"),current)
                self.assertEqual(custom.read_text("utf-8"),"制作组自己的总线与接入说明")
                flows.activate(self.db,path,legacy+"# 负责人自己的备注\n",write=True)
                self.assertFalse(packs.refresh_template_copies(self.db,self.home))
                self.assertIn("负责人自己的备注",path.read_text("utf-8"))

    def test_invalid_existing_template_deliveries(self):
        def check(pack,script,files,**meta):
            item = {"run_dir":str(self.root),"title":"test","metadata":meta,"previous_result":{"attachments":[str(p) for p in files]}}
            fn = runpy.run_path(str(ROOT/"workflow_packs"/pack/"scripts"/script))["check"]
            return fn(item)
        page = self.root/"chapter.md"
        page.write_text("  \n","utf-8")
        self.assertEqual(check("novel_writing","manuscript_check.py",[page])["verdict"],"REWORK")
        spec = self.root/"ui_spec.json"
        spec.write_text('{"assets":[]}',"utf-8")
        self.assertEqual(check("ui_art_landing","png_check.py",[spec])["verdict"],"NEED_HUMAN")
        curve = self.root/"curve.json"
        curve.write_text('{"levels":[{"level":1,"need":10,"rate":2}]}',"utf-8")
        self.assertEqual(check("numeric_tuning","simulate.py",[curve])["verdict"],"NEED_HUMAN")
        curve.write_text('{"levels":[{"level":1,"need":1,"rate":1},{"level":2,"need":5,"rate":1}]}',"utf-8")
        band = {"from":1,"to":2,"minutes":[1,4]}
        self.assertEqual(check("numeric_tuning","simulate.py",[curve],targets={"bands":[band]})["verdict"],"PASS")
        band["check_each"] = True
        flagged = check("numeric_tuning","simulate.py",[curve],targets={"bands":[band]})
        self.assertEqual(flagged["verdict"],"REWORK")
        self.assertIn("2 级",flagged["feedback"])
        self.assertEqual(check("interaction_polish","run_tests.py",[],project_dir=str(self.root),test_command="unused",
                               test_timeout=-1)["verdict"],"BLOCKED")
        wav = self.root/"one.wav"
        with wave.open(str(wav),"wb") as out:
            out.setparams((1,2,48000,0,"NONE","not compressed"))
            out.writeframes(b"\x00\x10"*4800)
        other = self.root/"two.wav"
        other.write_bytes(wav.read_bytes())
        result = check("audio_production","audio_check.py",[wav,other],audio={"variants":2})
        self.assertEqual(result["verdict"],"REWORK")
        self.assertIn("变体 1 个",result["feedback"])

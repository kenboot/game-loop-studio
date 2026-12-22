"""交付目录写权限的底层机制：设计流程时补齐可写工作区，派单前复查，整组同一原因只问一次。"""
import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

import yaml

from game_loop_studio import delivery_access, flow_design, flows, inputs, item_control, item_import, packs, publication, runner, scheduler, schema, store
from game_loop_studio.workflow import validate
from game_loop_studio.workspaces import WorkspaceBlocked

ROOT = Path(__file__).resolve().parents[1]
SPEC = {"name":"测试流程","stages":[
    {"id":"produce","name":"制作本工单交付件","kind":"agent","role":"produce","prompt":"按工单制作并写入 metadata.delivery。"*6},
    {"id":"basic_check","name":"基础核验","kind":"check","rework":"produce"},
    {"id":"review","name":"对照验收标准复核","kind":"agent","role":"review","prompt":"逐条对照 metadata.acceptance 判断。"*6,
     "rework":"produce","max_reworks":2},
    {"id":"done","name":"已完成","kind":"terminal"}]}


def denied(path):
    return f"环境故障：PowerShell New-Item 无法创建 {path}/stage1。报错原文：New-Item : 对路径“stage1”的访问被拒绝。"


class Case(unittest.TestCase):
    def setUp(self):
        (ROOT/".test-runs").mkdir(exist_ok=True)
        tmp = tempfile.TemporaryDirectory(dir=ROOT/".test-runs")
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.supplier = self.tmp/"Example Assets"
        for sub in ("demo_audio/DEMO-01","models/DEMO-02","models/DEMO-03"):
            (self.supplier/sub).mkdir(parents=True)


class UnitTest(Case):
    def test_explicit_write_replaces_same_digest_and_verifies_readback(self):
        target = self.supplier/"models/DEMO-02"
        original = target/"A06.glb"
        original.write_bytes(b"verified model")
        os.utime(original,(1_600_000_000,1_600_000_000))
        folder = self.tmp/"run"
        folder.mkdir()
        draft = publication.Draft(self.tmp,{"flow":{},"item":{"metadata":{"outputs":["A06.glb"]}},
                                          "stage":{}},folder,target)
        before = publication.fingerprint(original)
        unchanged, = draft.publish(lambda: None)
        self.assertEqual(unchanged["state"],"unchanged")
        self.assertEqual(publication.fingerprint(original),before)
        published, = draft.publish(lambda: None,require_write=True)
        self.assertEqual(published["state"],"published")
        self.assertEqual(published["write_evidence"]["readback"],"PASS")
        self.assertEqual(published["write_evidence"]["sha256"],unchanged["sha256"])
        self.assertNotEqual(publication.fingerprint(original),before)
        self.assertEqual(original.read_bytes(),b"verified model")

    def test_failed_install_restores_original_and_keeps_production_draft(self):
        target = self.supplier/"models/DEMO-02"
        paths = [target/name for name in ("A02_scene_compare.png","S06_LOD0.glb")]
        for path in paths:
            path.write_bytes(b"previous published bytes")
        folder = self.tmp/"run"
        folder.mkdir()
        job = {"flow": {}, "item": {"metadata": {"outputs":[path.name for path in paths]}}, "stage": {}}
        draft = publication.Draft(self.tmp,job,folder,target)
        for path in paths:
            (draft.root/path.name).write_bytes(b"new worker bytes")
        replace = publication.os.replace

        def refuse_one_install(source, destination):
            if destination == paths[1]:
                raise PermissionError("existing deliverable is locked")
            return replace(source,destination)

        with mock.patch.object(publication.os,"replace",side_effect=refuse_one_install):
            with self.assertRaisesRegex(PermissionError,"locked"):
                draft.publish(lambda: None)
        self.assertEqual([path.read_bytes() for path in paths],[b"previous published bytes"]*2)
        self.assertEqual([(draft.root/path.name).read_bytes() for path in paths],[b"new worker bytes"]*2)
        self.assertEqual(list(target.glob(".gls-publish-*")),[])

    def test_same_directory_keeps_a_peers_files_out_of_publication(self):
        target = self.supplier/"models/DEMO-02"
        other = target/"S05_index.json"
        other.write_bytes(b"peer version")
        folder = self.tmp/"run"
        folder.mkdir()
        job = {"flow": {}, "stage": {}, "item": {
            "metadata":{"outputs":["S06_LOD0.glb"]}, "shared_delivery":[{"outputs":["S05_*.json"]}]}}
        draft = publication.Draft(self.tmp,job,folder,target)
        (draft.root/other.name).write_bytes(b"must not replace peer")
        glb = draft.root/"S06_LOD0.glb"
        glb.write_bytes(b"new version")
        receipt = draft.publish(lambda: None)
        self.assertEqual([file["target"] for file in receipt],[str(target/glb.name)])
        self.assertEqual((target/glb.name).read_bytes(),b"new version")
        self.assertEqual(other.read_bytes(),b"peer version")

    def test_review_evidence_stays_in_draft_when_only_the_glb_is_published(self):
        target = self.supplier/"models/DEMO-02"
        folder = self.tmp/"run"
        folder.mkdir()
        model = "WORLD013_A06_LOD0.glb"
        job = {"flow": {}, "stage": {}, "item": {"metadata":{"outputs":[model]}}}
        draft = publication.Draft(self.tmp,job,folder,target)
        (draft.root/model).write_bytes(b"model")
        companion = "A06_basis13_companions/basis.blend"
        (draft.root/companion).parent.mkdir()
        (draft.root/companion).write_bytes(b"evidence")
        receipt = {"verdict":"PASS","summary":"量测通过","attachments":[str(draft.root/companion)]}
        receipt["publication"] = draft.publish(lambda: None)
        self.assertEqual(publication.review_attachments(receipt),[str(draft.root/companion)])
        self.assertEqual(receipt["publication"][0]["source"],str(draft.root/model))
        self.assertEqual(receipt["publication"][0]["target"],str(target/model))
        self.assertEqual((target/model).read_bytes(),b"model")
        self.assertFalse((target/companion).exists())

        # Recover results from the older publisher, which rewrote original evidence into the formal path.
        (target/companion).parent.mkdir()
        (target/companion).write_bytes(b"evidence")
        legacy = {**receipt,"attachments":[str(target/companion)]}
        restored = publication.restore_evidence(legacy,receipt,draft.root,target)
        self.assertEqual(restored,receipt["attachments"])
        (target/companion).write_bytes(b"new revision")
        with self.assertRaises(publication.PublicationBlocked):
            publication.restore_evidence(legacy,receipt,draft.root,target)

    def test_draft_pass_cannot_leave_registered_formal_documents_on_an_old_version(self):
        target = self.supplier/"models/DEMO-02"
        model = target/"V08.glb"
        handoff = target/"handoff.md"
        model.write_bytes(b"previous model")
        handoff.write_text("Revision 3","utf-8")
        folder = self.tmp/"run"
        folder.mkdir()
        job = {"flow": {}, "stage": {}, "item": {"metadata":{"outputs":[model.name]}}}
        draft = publication.Draft(self.tmp,job,folder,target)
        (draft.root/model.name).write_bytes(b"updated model")
        (draft.root/handoff.name).write_text("Revision 5","utf-8")
        evidence = draft.root/"measurement.json"
        evidence.write_text("{}","utf-8")
        with self.assertRaisesRegex(publication.PublicationBlocked,r"未包含：handoff\.md"):
            draft.publish(lambda: None,attachments=[str(draft.root)])
        self.assertEqual(handoff.read_text("utf-8"),"Revision 3")
        self.assertEqual(model.read_bytes(),b"previous model")
        self.assertTrue(evidence.is_file())

        retry = self.tmp/"retry"
        retry.mkdir()
        job["item"]["metadata"]["outputs"].extend([handoff.name,"index.json"])
        draft = publication.Draft(self.tmp,job,retry,target)
        (draft.root/handoff.name).write_text("Revision 5","utf-8")
        with self.assertRaisesRegex(publication.PublicationBlocked,r"缺少.*index\.json"):
            draft.publish(lambda: None)
        (draft.root/"index.json").write_text("{}","utf-8")
        receipt = draft.publish(lambda: None,attachments=[str(draft.root)])
        self.assertEqual(handoff.read_text("utf-8"),"Revision 5")
        self.assertEqual({Path(r["target"]).name:r["state"] for r in receipt},
                         {"V08.glb":"unchanged","handoff.md":"published","index.json":"published"})

    def test_root_is_the_common_parent_never_a_drive(self):
        deliveries = [str(self.supplier/"demo_audio/DEMO-01"),str(self.supplier/"models/DEMO-02/new")]
        self.assertEqual(delivery_access.derive_root(deliveries).resolve(),self.supplier.resolve())
        self.assertEqual(delivery_access.derive_root(deliveries,[self.tmp]),self.tmp)        # a candidate holding all
        self.assertIsNone(delivery_access.derive_root(["relative/folder"]))
        self.assertIsNone(delivery_access.derive_root(["C:/a/b","C:/c/d"]))                  # only the drive in common

    def test_apply_adds_workspace_and_puts_producers_in_it(self):
        flow = yaml.safe_load(flow_design.compile_spec(SPEC,"k","名")["workflow.yaml"])
        upgraded,changed = delivery_access.apply(flow,self.supplier)
        self.assertTrue(changed)
        self.assertEqual(upgraded["workspaces"]["supplier"],{"path":self.supplier.as_posix(),"access":"write"})
        by_id = {s["id"]:s for s in upgraded["stages"]}
        self.assertEqual((by_id["produce"]["workdir"],by_id["produce"]["unattended_tools"]),("supplier",True))
        self.assertNotIn("workdir",by_id["review"])        # a review never gets write access through this layer
        self.assertFalse(delivery_access.apply(upgraded,self.supplier)[1])

    def test_compiled_designs_carry_the_layer_and_validate(self):
        files = flow_design.compile_spec(SPEC,"k","名",self.supplier)
        folder = self.tmp/"pack"
        flow_design.write(folder,files)
        flow = validate((folder/"workflow.yaml").read_text("utf-8"),folder)
        self.assertEqual(flow["stages"][0]["workdir"],"supplier")

    def test_problem_and_grant(self):
        bare = yaml.safe_load(flow_design.compile_spec(SPEC,"k","名")["workflow.yaml"])
        stage = bare["stages"][0]
        existing,missing = str(self.supplier/"demo_audio/DEMO-01"),str(self.supplier/"demo_audio/DEMO-99")
        self.assertEqual(delivery_access.problem(bare,stage,{"delivery":existing}),"")
        with mock.patch("game_loop_studio.inputs.delivery_unwritable",return_value="拒绝访问"):
            self.assertTrue(delivery_access.problem(bare,stage,{"delivery":existing}).startswith(inputs.UNWRITABLE_PREFIX))
            self.assertEqual(delivery_access.problem(bare,bare["stages"][2],{"delivery":existing}),"")   # review: not checked
        run = self.tmp/"run"
        run.mkdir()
        self.assertEqual(delivery_access.grant(bare,stage,{"delivery":existing},run),[str(Path(existing).resolve())])
        self.assertEqual(delivery_access.grant(bare,stage,{"delivery":existing},self.supplier),[])
        with self.assertRaises(WorkspaceBlocked):
            delivery_access.grant(bare,stage,{"delivery":missing},run)
        full,_ = delivery_access.apply(bare,self.supplier)
        self.assertEqual(delivery_access.grant(full,full["stages"][0],{"delivery":missing},run),[str(Path(missing).resolve())])
        self.assertTrue(Path(missing).is_dir())

    def test_run_folder_is_granted_once_the_worker_works_elsewhere(self):
        full,_ = delivery_access.apply(yaml.safe_load(flow_design.compile_spec(SPEC,"k","名")["workflow.yaml"]),self.supplier)
        produce,review = full["stages"][0],full["stages"][2]
        delivery = self.supplier/"models/DEMO-02"
        run = self.tmp/"runs/969"
        run.mkdir(parents=True)
        self.assertEqual(delivery_access.writable_dirs(full,produce,{"delivery":str(delivery)},delivery,run),
                         [str(run.resolve())])
        self.assertEqual(delivery_access.writable_dirs(full,produce,{"delivery":str(delivery)},run,run),
                         [str(delivery.resolve())])
        self.assertEqual(delivery_access.writable_dirs(full,{**review,"sandbox_mode":"read-only"},{"delivery":str(delivery)},
                                                       self.supplier,run),[])

    def test_codex_command_grants_the_run_folder(self):
        from game_loop_studio import runner
        full,_ = delivery_access.apply(yaml.safe_load(flow_design.compile_spec(SPEC,"k","名")["workflow.yaml"]),self.supplier)
        pack = self.tmp/"pack"
        flow_design.write(pack,flow_design.compile_spec(SPEC,"k","名",self.supplier))
        delivery = self.supplier/"models/DEMO-02"
        run = self.tmp/"runs/969"
        run.mkdir(parents=True)
        job = {"worker":{"backend":"codex","name":"Codex","model":"","effort":"","personal_tools":1,"executable":"codex"},
               "stage":full["stages"][0],"flow":full}
        context = {"metadata":{"delivery":str(delivery)},"id":1,"external_id":"BR-1","title":"t","stage":"produce"}
        with mock.patch.object(runner,"cli_command",return_value=["codex"]), \
             mock.patch.object(runner,"handoff_brief",return_value=""), mock.patch.object(runner,"context_block",return_value=""):
            command,_ = runner.agent_command(job,pack,run,context,delivery)
        self.assertEqual(command[command.index("-C")+1],str(delivery))
        self.assertIn(str(run.resolve()),[command[n+1] for n,part in enumerate(command) if part=="--add-dir"])

    def test_mentioned(self):
        folder = "F:/Program Files/Example Assets/models/DEMO-02"
        self.assertTrue(delivery_access.mentioned(r"对路径“F:\Program Files\Example Assets\models\DEMO-02\SHA256SUMS.txt”的访问被拒绝",folder))
        self.assertFalse(delivery_access.mentioned("对路径“C:/other”的访问被拒绝",folder))
        self.assertFalse(delivery_access.mentioned(folder+" 已写入",folder))


class GroupFixture(Case):
    """A designed flow on a supplier folder, with Codex and Antigravity ready to produce."""
    def setUp(self):
        super().setUp()
        self.home = self.tmp/"studio"
        self.db = schema.init(self.home)
        self.addCleanup(self.db.close)
        packs.demo(self.db,self.home)
        with store.transaction(self.db):
            self.db.execute("UPDATE workers SET role='DISABLED' WHERE backend NOT IN ('agy','codex','script')")
            self.db.execute("UPDATE workers SET role='PRIMARY',cooldown=0,error='' WHERE backend IN ('agy','codex')")
            self.db.execute("""UPDATE workers SET tags='["produce","review"]' WHERE backend IN ('agy','codex')""")

    def group(self, root, deliveries, designed=True):
        folder = self.home/"packs"/f"designed_{len(deliveries)}_{int(designed)}"
        files = flow_design.compile_spec(SPEC,folder.name,"纸上花园 · 测试组",root)
        if not designed:
            files["workflow.yaml"] = files["workflow.yaml"].split("\n",1)[1]
        flow_design.write(folder,files)
        pid = flows.activate(self.db,folder/"workflow.yaml")
        item_import.import_items(self.db,pid,[{"id":f"BR-{n}","title":f"工单 {n}","acceptance":["按工单交付"],
                                               "metadata":{"delivery":d}}
                                              for n,d in enumerate(deliveries,1)])
        items = [r[0] for r in self.db.execute("SELECT id FROM work_items WHERE project=? ORDER BY id",(pid,))]
        with store.transaction(self.db):
            self.db.execute("UPDATE projects SET paused=0 WHERE id=?",(pid,))
        return pid,items

    def decisions(self, pid):
        return [tuple(r) for r in self.db.execute("""SELECT i.external_id,d.reason FROM decisions d JOIN work_items i
            ON i.id=d.item WHERE i.project=? AND d.resolved IS NULL ORDER BY d.id""",(pid,))]

    def paused(self, pid):
        return self.db.execute("SELECT paused FROM projects WHERE id=?",(pid,)).fetchone()[0]

    def answer(self, item, backend, summary, now):
        job = scheduler.claim(self.db,item_id=item,worker_backend=backend,now=now)
        self.assertIsNotNone(job,backend)
        scheduler.finish(self.db,job,"COMPLETED",{"verdict":"BLOCKED","summary":summary},"",now=now)
        return job


class GroupTest(GroupFixture):
    def test_republish_uses_verified_source_without_model_and_hands_proof_to_review(self):
        target = self.supplier/"models/DEMO-02"
        pid, (iid,) = self.group(self.supplier,[str(target)])
        self.db.execute("UPDATE work_items SET metadata=json_set(metadata,'$.outputs',json(?)) WHERE id=?",
                        (json.dumps(["A06.glb"]),iid))
        maker = scheduler.claim(self.db,item_id=iid,worker_backend="codex")
        folder = self.home/"runs"/str(maker["run"])
        folder.mkdir(parents=True)
        draft = publication.Draft(self.home,maker,folder,target)
        source = draft.root/"A06.glb"
        source.write_bytes(b"accepted original")
        receipt = {"verdict":"PASS","summary":"已完成","attachments":[str(source)],
                   "publication":draft.publish(lambda: None)}
        scheduler.finish(self.db,maker,"COMPLETED",receipt,"")
        with self.assertRaisesRegex(ValueError,"没有通过核验"):
            item_control.control(self.db,iid,"republish")
        check = scheduler.claim(self.db,item_id=iid)
        status,result,log = runner.execute(self.home,check)
        self.assertEqual((status,result["verdict"]),("COMPLETED","PASS"),result)
        scheduler.finish(self.db,check,status,result,log)
        self.db.execute("UPDATE workers SET role='DISABLED' WHERE backend='codex'")
        item_control.control(self.db,iid,"republish",delivery_run=maker["run"])
        original_target = target/"A06.glb"
        original_target.write_bytes(b"newer version outside the workbench")
        blocked = scheduler.claim(self.db,item_id=iid)
        status,result,log = runner.execute(self.home,blocked)
        self.assertEqual((status,result["verdict"]),("COMPLETED","BLOCKED"),result)
        self.assertIn("不同版本",result["feedback"])
        self.assertEqual(original_target.read_bytes(),b"newer version outside the workbench")
        scheduler.finish(self.db,blocked,status,result,log)
        original_target.write_bytes(source.read_bytes())
        decision = self.db.execute("SELECT id FROM decisions WHERE item=? AND resolved IS NULL",(iid,)).fetchone()[0]
        item_control.control(self.db,iid,"repair",decision_id=decision)
        replay = scheduler.claim(self.db,item_id=iid)
        self.assertEqual(replay["worker"]["backend"],"script")
        self.assertEqual(replay["republish"]["build"],maker["run"])
        status,result,log = runner.execute(self.home,replay)
        self.assertEqual((status,result["verdict"]),("COMPLETED","PASS"),result)
        self.assertEqual(result["attachments"],[str(source)])
        write = result["publication"][0]
        self.assertEqual(write["state"],"published")
        self.assertEqual(write["write_evidence"]["readback"],"PASS")
        self.assertEqual((target/"A06.glb").read_bytes(),source.read_bytes())
        scheduler.finish(self.db,replay,status,result,log)
        checked_again = scheduler.claim(self.db,item_id=iid)
        status,result,log = runner.execute(self.home,checked_again)
        self.assertEqual((status,result["verdict"]),("COMPLETED","PASS"),result)
        scheduler.finish(self.db,checked_again,status,result,log)
        review = scheduler.claim(self.db,item_id=iid)
        production = review["item"]["stage_results"][maker["stage"]["id"]]
        self.assertEqual(production["publication"][0],write)
        self.assertEqual(production["republication"],replay["republish"])
        self.assertNotIn(publication.REPLAY,review["item"]["metadata"])

    def test_old_delivery_files_block_only_the_affected_items(self):
        deliveries = [self.supplier/"demo_audio/DEMO-01", self.supplier/"models/DEMO-02", self.supplier/"models/DEMO-03"]
        pid, items = self.group(self.supplier, [str(p) for p in deliveries])
        now = time.time()
        for item, backend, folder, filename in zip(items, ("codex","agy"), deliveries, ("A02_scene_compare.png","S06_LOD0.glb")):
            original = folder/filename
            original.write_text("已有正式成品","utf-8")
            self.answer(item,backend,f"环境故障：Python os.replace 无法替换 '{original}'：[WinError 5] 拒绝访问",now)
        self.assertEqual(self.decisions(pid),[("BR-1","STAGE_BLOCKED"),("BR-2","STAGE_BLOCKED")])
        self.assertEqual(self.paused(pid),0)
        self.assertIsNotNone(scheduler.claim(self.db,item_id=items[2],now=now))

    def test_one_worker_reporting_folder_failures_cannot_pause_the_group(self):
        deliveries = [str(self.supplier/"demo_audio/DEMO-01"),str(self.supplier/"models/DEMO-02")]
        pid,items = self.group(self.supplier,deliveries)
        now = time.time()
        for item, folder in zip(items,deliveries):
            self.answer(item,"codex",denied(folder),now)
        self.assertEqual(self.paused(pid),0)

    def test_delivery_refusal_on_two_items_stops_the_group_once(self):
        deliveries = [str(self.supplier/"demo_audio/DEMO-01"),str(self.supplier/"models/DEMO-02"),str(self.supplier/"models/DEMO-03")]
        pid,items = self.group(self.supplier,deliveries)
        now = time.time()
        self.answer(items[0],"codex",denied(deliveries[0]),now)
        self.assertEqual(self.decisions(pid),[])
        self.assertEqual(self.db.execute("SELECT cooldown FROM workers WHERE backend='codex'").fetchone()[0],0)   # not rested
        outstanding = scheduler.claim(self.db,item_id=items[2],worker_backend="codex",now=now)
        self.assertIsNotNone(outstanding)
        self.answer(items[1],"agy",denied(deliveries[1]),now)
        self.assertEqual(self.decisions(pid),[("BR-2","GROUP_BLOCKED")])
        self.assertEqual(self.paused(pid),1)
        self.assertEqual(self.db.execute("SELECT max(cooldown) FROM workers WHERE backend IN ('agy','codex')").fetchone()[0],0)
        # A run still out when the group stopped comes back without a decision of its own.
        with self.assertRaisesRegex(ValueError,"整组受阻"):
            store.set_paused(self.db,pid,False)
        self.assertIsNone(scheduler.claim(self.db,item_id=items[0],now=now))
        scheduler.finish(self.db,outstanding,"COMPLETED",{"verdict":"BLOCKED","summary":denied(deliveries[2])},"",now=now)
        self.assertEqual(self.decisions(pid),[("BR-2","GROUP_BLOCKED")])
        decision = self.db.execute("SELECT id FROM decisions WHERE reason='GROUP_BLOCKED'").fetchone()[0]
        item_control.control(self.db,items[1],"resume_group",decision_id=decision)
        self.assertEqual((self.decisions(pid),self.paused(pid)),([],0))
        self.assertEqual(self.db.execute("SELECT status FROM work_items WHERE id=?",(items[1],)).fetchone()[0],"QUEUED")

    def test_resume_is_refused_while_the_folder_still_cannot_be_written(self):
        deliveries = [str(self.supplier/"demo_audio/DEMO-01"),str(self.supplier/"models/DEMO-02")]
        pid,items = self.group(self.supplier,deliveries)
        now = time.time()
        for item,backend,folder in zip(items,("codex","agy"),deliveries):
            self.answer(item,backend,denied(folder),now)
        decision = self.db.execute("SELECT id FROM decisions WHERE reason='GROUP_BLOCKED'").fetchone()[0]
        with mock.patch("game_loop_studio.inputs.delivery_unwritable",return_value="拒绝访问"):
            with self.assertRaisesRegex(ValueError,"复查未通过"):
                item_control.control(self.db,items[1],"resume_group",decision_id=decision)
        self.assertEqual(self.paused(pid),1)
        item_control.control(self.db,items[1],"resume_group",decision_id=decision)
        self.assertEqual(self.paused(pid),0)

    def test_account_cannot_write_either_is_a_quiet_wait_not_a_decision(self):
        deliveries = [str(self.supplier/"demo_audio/DEMO-01"),str(self.supplier/"models/DEMO-02")]
        pid,items = self.group(self.supplier,deliveries)
        job = scheduler.claim(self.db,item_id=items[0],worker_backend="codex")
        with mock.patch("game_loop_studio.inputs.delivery_unwritable",return_value="拒绝访问"):
            scheduler.finish(self.db,job,"COMPLETED",{"verdict":"BLOCKED","summary":denied(deliveries[0])},"")
            self.assertEqual((self.decisions(pid),self.paused(pid)),([],0))
            self.assertIsNone(scheduler.claim(self.db))           # held before dispatch until the folder is fixed
        self.assertEqual(self.db.execute("SELECT cooldown FROM workers WHERE backend='codex'").fetchone()[0],0)

    def test_same_environment_cause_across_items_and_workers_folds_into_one(self):
        deliveries = [str(self.supplier/"demo_audio/DEMO-01"),str(self.supplier/"models/DEMO-02"),str(self.supplier/"models/DEMO-03")]
        pid,items = self.group(self.supplier,deliveries)
        now = time.time()
        self.answer(items[0],"codex","环境故障：PowerShell 被执行策略拦截",now)
        self.answer(items[1],"agy","环境故障：PowerShell 被执行策略拦截",now)
        self.assertEqual(self.decisions(pid),[])
        self.answer(items[2],"codex","环境故障：PowerShell 被执行策略拦截",now+scheduler.LAUNCH_REST+100)
        self.assertEqual(self.decisions(pid),[("BR-3","GROUP_BLOCKED")])
        self.assertEqual([tuple(r) for r in self.db.execute("SELECT cooldown,error FROM workers WHERE backend IN ('agy','codex')")],
                         [(0,""),(0,"")])
        decision = self.db.execute("SELECT id FROM decisions WHERE reason='GROUP_BLOCKED'").fetchone()[0]
        with mock.patch("game_loop_studio.delivery_access.group_problems") as check:
            item_control.control(self.db,items[2],"resume_group",decision_id=decision)
            check.assert_not_called()

    def test_unrelated_tool_faults_do_not_pause_the_group(self):
        deliveries = [str(self.supplier/f"DEMO-{number}") for number in range(3)]
        pid,items = self.group(self.supplier,deliveries)
        now = time.time()
        blender = "环境故障：Blender 后台启动返回 0xC0000022"
        self.answer(items[0],"codex",blender,now)
        self.answer(items[1],"agy","环境故障：Get-Content 读取个人配置时被拒绝",now)
        self.answer(items[2],"codex",blender,now+scheduler.LAUNCH_REST+100)
        self.assertEqual((self.decisions(pid),self.paused(pid)),([],0))

    def test_designed_flows_get_the_layer_at_startup(self):
        deliveries = [str(self.supplier/"demo_audio/DEMO-01"),str(self.supplier/"models/DEMO-02")]
        pid,_ = self.group(None,deliveries)
        hand,_ = self.group(None,[str(self.supplier/"models/DEMO-03")],designed=False)
        notes = delivery_access.upgrade_designed(self.db)
        self.assertEqual(len(notes),1,notes)
        flow = flows.project_flow(self.db,pid)
        self.assertEqual(Path(flow["workspaces"]["supplier"]["path"]).resolve(),self.supplier.resolve())
        self.assertEqual(flow["stages"][0]["workdir"],"supplier")
        self.assertNotIn("workspaces",flows.project_flow(self.db,hand))
        self.assertEqual(delivery_access.upgrade_designed(self.db),[])


if __name__ == "__main__":
    unittest.main()

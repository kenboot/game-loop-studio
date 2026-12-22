"""After a task group: a handoff report a project agent can act on, and a clean-up that frees disk space without
touching anything still needed. Also the layered decision and item views."""
import json
import os
import subprocess
import tempfile
import unittest
import wave
from pathlib import Path
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM","offscreen")

from game_loop_studio import cleanup,handoff,item_control,item_import,packs,projects,schema,store
from game_loop_studio.daemon import serve
from game_loop_studio.scheduler import claim,finish

ROOT = Path(__file__).resolve().parents[1]


class Workspace(unittest.TestCase):
    def setUp(self):
        (ROOT/".test-runs").mkdir(exist_ok=True)
        tmp = tempfile.TemporaryDirectory(dir=ROOT/".test-runs")
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)/"studio"
        self.db = schema.init(self.home)
        self.addCleanup(self.db.close)
        self.pid = packs.demo(self.db,self.home)
        self.db.execute("UPDATE projects SET paused=0")
        self.db.commit()
        serve(self.home,drain=True)

    def finish_all(self):
        with store.transaction(self.db):
            self.db.execute("DELETE FROM decisions WHERE resolved IS NULL")
            self.db.execute("UPDATE work_items SET status='DONE',updated=updated+1 WHERE project=?",(self.pid,))


class HandoffTest(Workspace):
    def test_delete_and_reimport_keeps_old_report_and_run_files(self):
        item_control.control(self.db,3,"approve")
        old = handoff.project_folder(self.db,self.home,self.pid)
        report = json.loads((old/"handoff.json").read_text("utf-8"))
        first = next(i for i in report["items"] if i["id"]=="DEMO-01")
        attachment = next(f for f in first["delivered_files"]+first["evidence"] if Path(f["path"]).name=="delivery.json")
        old_checksum = handoff.sha256(old/"handoff.md")
        last_run = self.db.execute("SELECT max(id) FROM stage_runs").fetchone()[0]
        projects.create_group(self.db,self.home,"测试","保留组")
        projects.delete_group(self.db,self.home,self.pid)
        new = packs.demo(self.db,self.home)
        self.db.execute("UPDATE work_items SET title='城市场景' WHERE external_id='DEMO-01'")
        store.set_paused(self.db,new,False)
        serve(self.home,drain=True)
        last_item = self.db.execute("SELECT id FROM work_items WHERE project=? AND status='NEED_HUMAN'",(new,)).fetchone()[0]
        item_control.control(self.db,last_item,"approve")
        self.assertGreater(self.db.execute("SELECT min(id) FROM stage_runs").fetchone()[0],last_run)
        self.assertNotEqual(old,handoff.project_folder(self.db,self.home,new))
        self.assertEqual(handoff.sha256(old/"handoff.md"),old_checksum)
        self.assertEqual(handoff.sha256(attachment["path"]),attachment["sha256"])

    def test_default_production_links_and_final_human_signature(self):
        from game_loop_studio.report_ui import report_html
        from PySide6.QtWidgets import QApplication
        app = QApplication.instance() or QApplication([])
        pid,_ = projects.create_group(self.db,self.home,"音频","解锁音")
        item_import.import_items(self.db,pid,[{"id":"S1","title":"录制解锁音"}])
        self.db.execute("UPDATE workers SET role='PRIMARY',tags='[\"produce\"]' WHERE backend='codex'")
        item = self.db.execute("SELECT id FROM work_items WHERE project=?",(pid,)).fetchone()[0]
        job = claim(self.db,item_id=item)
        folder = self.home/"runs"/str(job["run"])
        folder.mkdir()
        wav = folder/"unlock 音效(1).wav"
        with wave.open(str(wav),"wb") as sound:
            sound.setparams((1,2,8000,0,"NONE","not compressed"))
            sound.writeframes(b"\0\0"*800)
        log = folder/"output.log"
        log.write_text("worker diagnostics","utf-8")
        finish(self.db,job,"COMPLETED",{"verdict":"PASS","summary":"已导出","attachments":[str(wav),str(log)]},log)
        self.assertIsNone(claim(self.db,item_id=item))   # opens the normal approval gate
        target = handoff.write(self.db,self.home,pid)
        self.assertFalse(json.loads((target/"handoff.json").read_text("utf-8"))["complete"])
        gate = self.db.execute("SELECT id FROM decisions WHERE item=? AND resolved IS NULL",(item,)).fetchone()[0]
        item_control.control(self.db,item,"approve",decision_id=gate)
        data = json.loads((target/"handoff.json").read_text("utf-8"))
        self.assertTrue(data["complete"])
        self.assertEqual([f["path"] for f in data["items"][0]["delivered_files"]],[str(wav)])
        self.assertEqual([f["path"] for f in data["items"][0]["evidence"]],[str(log)])
        body = (target/"handoff.md").read_text("utf-8")
        self.assertIn(wav.as_uri(),body.split("**审核与过程证据**")[0])
        self.assertIn(f'href="{wav.as_uri()}"',report_html(body))
        self.assertEqual(data["items"][0]["human_decisions"][-1]["action"],"approve")
        serve(self.home,drain=True)
        self.assertEqual(self.db.execute("SELECT count(*) FROM events WHERE project=? AND kind='HANDOFF'",(pid,)).fetchone()[0],2)

    def test_interrupted_human_handoff_is_retried_on_next_drain(self):
        target = handoff.project_folder(self.db,self.home,self.pid)
        with mock.patch.object(store,"atomic_text",side_effect=PermissionError("report temporarily unavailable")):
            message = item_control.control(self.db,3,"approve")
        self.assertIn("签收已保存",message)
        self.assertFalse((target/"handoff.md").exists())
        serve(self.home,drain=True)
        self.assertTrue(json.loads((target/"handoff.json").read_text("utf-8"))["complete"])
        self.assertIsNone(handoff.on_progress(self.db,self.home,self.pid))

    def test_legacy_run_folders_set_the_minimum_next_id(self):
        from contextlib import closing
        legacy = self.home/"runs"/"194"
        legacy.mkdir()
        (legacy/"delivery.json").write_bytes(b"old receipt")
        self.db.execute("DELETE FROM settings WHERE key='last_run_id'")
        item_import.import_items(self.db,self.pid,[{"id":"DEMO-04","title":"城市场景"}])
        with closing(schema.init(self.home)) as reopened:
            self.assertGreater(claim(reopened)["run"],194)
        self.assertEqual((legacy/"delivery.json").read_bytes(),b"old receipt")

    def test_report_lists_items_signoffs_and_next_steps(self):
        report = handoff.build(self.db,self.home,self.pid)
        self.assertEqual(report["counts"]["total"],3)
        self.assertFalse(report["complete"])
        done = [i for i in report["items"] if i["status"]=="DONE"]
        self.assertEqual(len(done),2)
        self.assertTrue(all(i["signed_off"] for i in done))
        self.assertIn("还有 1 项没有完成",report["next_steps"][0])
        text = handoff.markdown(report)
        self.assertIn("## 成品清单",text)
        self.assertIn("DEMO-01",text)

    def test_written_once_when_the_group_finishes(self):
        self.assertIsNone(handoff.on_progress(self.db,self.home,self.pid))      # not finished yet
        self.finish_all()
        target = handoff.on_progress(self.db,self.home,self.pid)
        data = json.loads((target/"handoff.json").read_text("utf-8"))
        self.assertTrue(data["complete"])
        self.assertTrue((target/"handoff.md").is_file())
        self.assertIsNone(handoff.on_progress(self.db,self.home,self.pid))      # nothing changed since

    def test_files_are_fingerprinted(self):
        delivery = self.home/"delivery"/"DEMO-01"
        (delivery/"exports").mkdir(parents=True)
        (delivery/"exports"/"model.glb").write_bytes(b"glTF")
        item = self.db.execute("SELECT id,metadata FROM work_items WHERE external_id='DEMO-01'").fetchone()
        meta = {**json.loads(item["metadata"]),"delivery":str(delivery)}
        with store.transaction(self.db):
            self.db.execute("UPDATE work_items SET metadata=? WHERE id=?",(json.dumps(meta),item["id"]))
        entry = next(i for i in handoff.build(self.db,self.home,self.pid)["items"] if i["id"]=="DEMO-01")
        self.assertEqual(entry["delivery_files"][0]["relative"],"exports/model.glb")
        self.assertEqual(entry["delivery_files"][0]["sha256"],handoff.sha256(delivery/"exports"/"model.glb"))

    def test_handoff_page_lists_published_files_and_keeps_work_reports_separate(self):
        from PySide6.QtWidgets import QApplication
        from game_loop_studio import cleanup_ui, flows, workflow
        from game_loop_studio.ui import Window
        from game_loop_studio.widgets import selected

        app = QApplication.instance() or QApplication([])
        delivery = self.home/"supplier"/"A06"
        delivery.mkdir(parents=True)
        official = delivery/"A06_LOD0.glb"
        official.write_bytes(b"formal model")
        old = delivery/"A06_old.glb"
        old.write_bytes(b"previous version")
        draft = self.home/"runs"/"8000"/"delivery-draft"/official.name
        draft.parent.mkdir(parents=True)
        draft.write_bytes(official.read_bytes())
        item = self.db.execute("SELECT id,metadata FROM work_items WHERE project=? AND external_id='DEMO-01'",
                               (self.pid,)).fetchone()
        metadata = {**json.loads(item["metadata"]),"delivery":str(delivery),"outputs":[official.name]}
        self.db.execute("UPDATE work_items SET metadata=? WHERE id=?",(json.dumps(metadata),item["id"]))
        flow = flows.project_flow(self.db,self.pid)
        maker = workflow.entry(flow)
        receipt = {"verdict":"PASS","summary":"完成","attachments":[str(draft)],
                   "publication":[{"source":str(draft),"target":str(official),"state":"published"}]}
        self.db.execute("""INSERT INTO stage_runs(id,item,version,stage,attempt,status,verdict,summary,result,started,finished)
            VALUES(8000,?,(SELECT active_version FROM projects WHERE id=?),?,1,'COMPLETED','PASS','完成',?,1,2)""",
            (item["id"],self.pid,maker,json.dumps(receipt)))
        self.finish_all()
        window = Window(self.home)
        self.addCleanup(window.close)
        window.project_list(self.pid)
        window.tabs.setCurrentWidget(window.report_view.parentWidget())
        report_index = window.tabs.currentIndex()
        cleanup_ui.show_handoff(window)
        panel = window.handoff_panel
        self.assertIs(window.tabs.currentWidget(),panel)
        self.assertNotEqual(window.tabs.currentIndex(),report_index)
        self.assertFalse(panel.generate_button.isEnabled())
        _, report = panel.pending
        report.result(timeout=5)
        panel.finish_generation()
        self.assertIsNone(panel.pending)
        self.assertIs(window.tabs.currentWidget(),panel)
        manifest = Path(panel.manifest.text())
        self.assertEqual(manifest,handoff.project_folder(self.db,self.home,self.pid)/"handoff.json")
        self.assertTrue(manifest.is_file())
        item_report = next(i for i in json.loads(manifest.read_text("utf-8"))["items"] if i["id"]=="DEMO-01")
        self.assertEqual([entry["path"] for entry in item_report["delivered_files"]],[str(official)])
        panel.copy_manifest.click()
        self.assertEqual(app.clipboard().text(),str(manifest))
        panel.search.setText("DEMO-01")
        self.assertEqual(selected(panel.items),"DEMO-01")
        self.assertEqual(panel.directory.text(),str(delivery))
        self.assertEqual(selected(panel.files),str(official))
        window.open_handoff(self.pid)
        self.assertIs(window.tabs.currentWidget(),panel)
        panel.file_kind.setCurrentIndex(1)
        self.assertEqual(selected(panel.files),str(old))
        panel.file_kind.setCurrentIndex(2)
        self.assertIn(draft.name,[panel.files.item(row,0).text() for row in range(panel.files.rowCount())])


class CleanupTest(Workspace):
    def scratch(self):
        run = self.db.execute("""SELECT r.id,r.result FROM stage_runs r JOIN work_items i ON i.id=r.item
                                 WHERE i.status='DONE' ORDER BY r.id LIMIT 1""").fetchone()
        folder = self.home/"runs"/str(run["id"])
        (folder/"k04_diag").mkdir(parents=True,exist_ok=True)
        (folder/"k04_diag"/"probe.png").write_bytes(b"x"*5000)
        (folder/"inspect.py").write_text("print(1)","utf-8")
        (folder/"output.log").write_bytes(b"line\n"*200_000)
        evidence = folder/"engine-0.png"
        evidence.write_bytes(b"png")
        result = {**json.loads(run["result"]),"attachments":[str(evidence)]}
        with store.transaction(self.db):
            self.db.execute("UPDATE stage_runs SET result=? WHERE id=?",(json.dumps(result),run["id"]))
        return folder

    def test_preview_then_clean_keeps_what_matters(self):
        folder = self.scratch()
        (folder/"result.json").write_text("{}","utf-8")
        plan = cleanup.scan(self.db,self.home)
        self.assertGreater(plan["runs"]["bytes"],0)
        self.assertTrue((folder/"inspect.py").exists())                # preview deletes nothing
        freed,problems = cleanup.apply(self.db,self.home,["runs"])
        self.assertEqual(problems,[])
        self.assertGreater(freed,0)
        self.assertFalse((folder/"k04_diag").exists())
        self.assertFalse((folder/"inspect.py").exists())
        self.assertTrue((folder/"engine-0.png").exists())                # evidence a run hands on
        self.assertTrue((folder/"result.json").exists())
        self.assertLess((folder/"output.log").stat().st_size,cleanup.LOG_TAIL+100)
        self.assertEqual(cleanup.scan(self.db,self.home)["runs"]["bytes"],0)

    def test_unfinished_items_are_left_alone(self):
        run = self.db.execute("""SELECT r.id FROM stage_runs r JOIN work_items i ON i.id=r.item
                                 WHERE i.status!='DONE' ORDER BY r.id LIMIT 1""").fetchone()
        folder = self.home/"runs"/str(run["id"])
        folder.mkdir(parents=True,exist_ok=True)
        (folder/"draft.py").write_text("x","utf-8")
        cleanup.apply(self.db,self.home,list(cleanup.CATEGORIES))
        self.assertTrue((folder/"draft.py").exists())

    def test_auto_clean_after_finishing(self):
        folder = self.scratch()
        from game_loop_studio.daemon import put
        put(self.db,"auto_cleanup","1")
        self.finish_all()
        handoff.on_progress(self.db,self.home,self.pid)
        self.assertFalse((folder/"inspect.py").exists())

    def test_cleanup_keeps_explicit_folder_and_saved_report_references(self):
        folder = self.scratch()
        delivery = folder/"scratch"/"交付副本"
        delivery.mkdir(parents=True)
        official = delivery/"final.wav"
        official.write_bytes(b"final audio")
        scratch = delivery.parent/"temporary.wav"
        scratch.write_bytes(b"scratch")
        self.db.execute("UPDATE work_items SET metadata=json_set(metadata,'$.delivery',?) WHERE external_id='DEMO-01'",
                        (str(delivery),))
        self.db.execute("INSERT OR REPLACE INTO settings VALUES('auto_cleanup','1')")
        self.finish_all()
        target = handoff.on_progress(self.db,self.home,self.pid)
        self.assertFalse(scratch.exists())
        data = json.loads((target/"handoff.json").read_text("utf-8"))
        saved = next(i for i in data["items"] if i["id"]=="DEMO-01")["delivery_files"][0]
        self.assertEqual(handoff.sha256(official),saved["sha256"])
        self.assertIn(official.as_uri(),(target/"handoff.md").read_text("utf-8"))
        # An archived report remains the only reference after the work item is edited.
        self.db.execute("UPDATE work_items SET metadata='{}' WHERE external_id='DEMO-01'")
        cited = folder/"extra"/"reference.png"
        cited.parent.mkdir()
        cited.write_bytes(b"review")
        archived = self.home/"handoff"/"archived"
        archived.mkdir()
        (archived/"handoff.json").write_text(json.dumps({"items":[{"evidence":[{"path":str(cited)}]}]}),"utf-8")
        scratch.write_bytes(b"scratch again")
        self.assertEqual(cleanup.apply(self.db,self.home,["runs"])[1],[])
        self.assertFalse(scratch.exists())
        self.assertEqual(handoff.sha256(official),saved["sha256"])
        self.assertEqual(cited.read_bytes(),b"review")


class WorktreeTest(unittest.TestCase):
    def test_pending_merge_and_safe_removal(self):
        with tempfile.TemporaryDirectory() as name:
            repo = Path(name)/"game"
            repo.mkdir()
            run = lambda *a,cwd=repo: subprocess.run(["git",*a],cwd=cwd,check=True,capture_output=True)
            run("init","-q")
            run("-c","user.email=t@t","-c","user.name=t","commit","-q","--allow-empty","-m","base")
            flow = {"id":"art_flow","workspaces":{"game":{"path":str(repo),"git_write":True}}}
            info = handoff.checkout(Path(name)/"data",flow,"game")
            run("worktree","add","-q","-b",info["branch"],info["checkout"])
            Path(info["checkout"],"HISTORY.md").write_text("note","utf-8")
            run("add","HISTORY.md",cwd=info["checkout"])
            run("-c","user.email=t@t","-c","user.name=t","commit","-q","-m","studio: BOX-B review",cwd=info["checkout"])
            state = handoff.git_state(info)
            self.assertEqual(len(state["commits"]),1)
            self.assertEqual(state["changed_files"],["HISTORY.md"])
            self.assertEqual(state["uncommitted"],[])
            target = (Path(info["checkout"]),1,"worktree:"+info["repository"])
            plan = {"worktrees":{"targets":[target],"bytes":1,"count":1,"label":"","about":""}}
            with mock.patch.object(cleanup,"scan",return_value=plan), mock.patch.object(store,"event"):
                db = mock.MagicMock()
                freed,problems = cleanup.apply(db,Path(name)/"data",["worktrees"])
            self.assertEqual(problems,[])
            self.assertFalse(Path(info["checkout"]).exists())
            self.assertIn(info["branch"],run("branch","--list",info["branch"]).stdout.decode())   # branch kept


class LayeredViewTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from PySide6.QtWidgets import QApplication
        cls.app = QApplication.instance() or QApplication([])

    def test_decision_puts_the_reason_and_conclusion_first(self):
        from game_loop_studio.decision_view import classify,render
        runs = Path("C:/data/runs")
        files = classify([str(runs/"71"/"engine-0.png"),"F:/deliver/BOX-B/exports/r03.glb","F:/input/BOX-B/front.png",
                          str(runs/"71"/"output.log")],runs,"F:/deliver/BOX-B","F:/input")
        self.assertEqual([len(files[k]) for k in ("delivery","source","evidence","log")],[1,1,1,1])
        page = render(title="BOX-B · 残针",facts=["工人请你裁定"],reason="WORKER_QUESTION",worker="Codex",stage="材质实机签收",
                      conclusion="背面针身仍有实体凹腔，需主美裁定。",previous_notes="",actions=[("按人工判断通过","进入「已验收」")],
                      criteria=[],files=files,folders=[("交付目录","F:/deliver/BOX-B")],full_text="很长的复核记录"*50,instruction="")
        order = [page.index(s) for s in ("为什么停在这里","Codex 的结论","处理方式","验收标准","相关文件","完整记录")]
        self.assertEqual(order,sorted(order))
        self.assertIn("没有判通过，也没有打回",page)

    def test_item_detail_shows_file_places_after_status(self):
        from game_loop_studio.ui import detail_html
        page = detail_html(["残针","BOX-B / 主线","","候选第 1 位","","执行说明","做四视图","","运行记录","第一轮"],[],
                           [("交付成品","F:/deliver/BOX-B")])
        self.assertLess(page.index("候选第 1 位"),page.index("文件位置"))
        self.assertLess(page.index("文件位置"),page.index("执行说明"))
        self.assertIn("打开",page)


if __name__ == "__main__":
    unittest.main()

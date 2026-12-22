import json
import os
import tempfile
from threading import Event
import unittest
from pathlib import Path
from unittest.mock import patch

import yaml
from openpyxl import Workbook, load_workbook

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from game_loop_studio import flows, item_control, item_import, review_materials, scheduler, schema, store


class ReviewWorkbenchTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from PySide6.QtWidgets import QApplication
        cls.app = QApplication.instance() or QApplication([])

    def wait_for_submission(self, dialog):
        dialog.pending_submission.result(timeout=4)
        dialog.finish_submission()
        self.assertIsNone(dialog.pending_submission)

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.home = Path(temporary.name) / "studio"
        self.db = schema.init(self.home)
        self.addCleanup(self.db.close)
        pack = self.home / "packs" / "quote"
        pack.mkdir(parents=True)
        (pack / "review.md").write_text("复核报价和签认。", "utf-8")
        flow = {"schema_version": 1, "id": "quote", "name": "报价与验收", "entry": "review",
                "capabilities": {"review": "复核"}, "stages": [
                    {"id": "review", "name": "报价复核", "kind": "agent", "required_capabilities": ["review"],
                     "prompt_file": "review.md", "transitions": {"PASS": "done", "NEED_HUMAN": "__HUMAN__"}},
                    {"id": "done", "name": "已验收", "kind": "terminal"}]}
        flow_path = pack / "workflow.yaml"
        flow_path.write_text(yaml.safe_dump(flow, allow_unicode=True), "utf-8")
        self.pid = flows.activate(self.db, flow_path)
        store.set_paused(self.db, self.pid, False)
        self.db.execute("""UPDATE workers SET role='PRIMARY',tags='["review"]' WHERE backend='codex'""")
        out = self.home / "out"
        out.mkdir()
        self.quote = out / "逐件报价.xlsx"
        self.signoff = out / "project-review" / "signoff.md"
        item_import.import_items(self.db, self.pid, [
            {"id": "T05-1", "title": "逐件报价及签认", "acceptance": ["核对报价并签认"],
             "metadata": {"delivery": str(out), "outputs": [self.quote.name, "project-review/signoff.md"]}},
            {"id": "T06", "title": "开始正式制作", "acceptance": ["读取核准报价"], "depends_on": [["T05-1", "DONE"]]}])
        self.iid = self.db.execute("SELECT id FROM work_items WHERE external_id='T05-1'").fetchone()[0]
        self.next_item = self.db.execute("SELECT id FROM work_items WHERE external_id='T06'").fetchone()[0]
        workbook = Workbook()
        sheet = workbook.active
        sheet.title = "报价"
        sheet.append(["编号", "报价（元）", "核实"])
        sheet.append(["A01", "待报价", "待核实"])
        sheet.append(["A02", None, "待核实"])
        sheet["B4"] = "=SUM(B2:B3)"
        workbook.create_sheet("签认").append(["版本", "通过"])
        workbook.save(self.quote)
        job = scheduler.claim(self.db, item_id=self.iid)
        scheduler.finish(self.db, job, "COMPLETED", {"verdict": "REWORK", "summary": "缺报价和确认",
                                                    "attachments": [str(self.quote)]}, "")
        self.decision = self.db.execute("SELECT id FROM decisions WHERE item=? AND resolved IS NULL",
                                        (self.iid,)).fetchone()[0]

    def test_workbench_edits_quote_and_signs_off_with_same_materials(self):
        from PySide6.QtCore import QItemSelection, QItemSelectionModel
        from game_loop_studio.review_ui import ReviewDialog, TablePreview
        from game_loop_studio.ui import Window

        window = Window(self.home)
        self.addCleanup(window.close)
        window.pid = self.pid
        window.refresh()
        window.queue.selectRow(0)
        self.assertEqual(window.decision_id, self.decision)
        self.assertTrue(window.review_files_button.isEnabled())

        def edit_and_submit(dialog):
            table = dialog.evidence.findChild(TablePreview)
            model = table.grid.model()
            self.assertEqual(model.data(model.index(1, 1), 0), "待报价")
            table.grid.selectionModel().select(QItemSelection(model.index(1, 1), model.index(2, 1)),
                                               QItemSelectionModel.SelectionFlag.Select)
            with patch("game_loop_studio.review_ui.QInputDialog.getText", return_value=("1", True)):
                table.fill_cells.click()
            self.assertEqual(len(table.material.edits), 2)
            self.assertTrue(dialog.save())
            revised = review_materials.revisions(window.db, self.decision)[str(self.quote.resolve())]
            saved = load_workbook(revised)
            self.assertEqual([saved["报价"][name].value for name in ("B2", "B3", "B4")], [1, 1, "=SUM(B2:B3)"])
            self.assertEqual(saved["签认"]["B1"].value, "通过")
            self.assertEqual(load_workbook(self.quote)["报价"]["B2"].value, "待报价")
            dialog.action.setCurrentIndex(dialog.action.findData("project_review"))
            dialog.notes.setPlainText("项目方核实并签认，按每项 1 元执行")
            dialog.submit()
            self.wait_for_submission(dialog)
            return 1

        with patch.object(ReviewDialog, "exec", edit_and_submit), patch(
                "game_loop_studio.review_ui.QMessageBox.warning", side_effect=lambda _, title, text: self.fail(f"{title} {text}")):
            self.assertIn("项目方已签收本阶段", window.review_decision())
        self.assertEqual(self.db.execute("SELECT status FROM work_items WHERE id=?", (self.iid,)).fetchone()[0], "DONE")
        receipts = self.db.execute("SELECT verdict,result,worker FROM stage_runs WHERE item=? ORDER BY id", (self.iid,)).fetchall()
        self.assertEqual([r["verdict"] for r in receipts], ["REWORK", "PASS"])
        self.assertIsNone(receipts[-1]["worker"])
        revised = review_materials.revisions(self.db, self.decision)
        self.assertEqual(json.loads(receipts[-1]["result"])["attachments"], [*revised.values(), str(self.signoff.resolve())])
        self.assertIn("每项 1 元", self.signoff.read_text("utf-8"))
        next_job = scheduler.claim(self.db, item_id=self.next_item)
        upstream = next_job["item"]["upstream_items"]["T05-1"]
        self.assertEqual(upstream["review_materials"], revised)
        self.assertIn("每项 1 元", upstream["gate_approval"]["notes"])

    def test_external_evidence_pauses_review_and_supplies_the_added_file(self):
        from game_loop_studio.review_ui import ReviewDialog
        from game_loop_studio.ui import Window

        item_control.control(self.db,self.iid,"repair",decision_id=self.decision)
        job = scheduler.claim(self.db,item_id=self.iid)
        counts = self.db.execute("SELECT reworks FROM work_items WHERE id=?",(self.iid,)).fetchone()[0]
        scheduler.finish(self.db,job,"COMPLETED",{
            "verdict":"REWORK", "review_disposition":"external_evidence", "summary":"待项目方签认替代碰撞图",
            "feedback":"门口实测通过，原碰撞图待补充，或由项目方签认替代图 C06。",
            "attachments":[str(self.quote)]}, "")
        row = self.db.execute("SELECT id,reason FROM decisions WHERE item=? AND resolved IS NULL",(self.iid,)).fetchone()
        self.assertEqual(row["reason"],item_control.EXTERNAL_EVIDENCE)
        self.assertEqual(self.db.execute("SELECT verdict FROM stage_runs WHERE id=?",(job["run"],)).fetchone()[0],"NEED_HUMAN")
        self.assertEqual(tuple(self.db.execute("SELECT stage,status,reworks FROM work_items WHERE id=?",(self.iid,)).fetchone()),
                         ("review","NEED_HUMAN",counts))
        self.assertIsNone(scheduler.claim(self.db,item_id=self.iid))
        source = self.home/"原碰撞图.svg"
        source.write_text("<svg/>","utf-8")

        window = Window(self.home)
        self.addCleanup(window.close)
        window.pid = self.pid
        window.refresh()
        window.queue.selectRow(0)

        def add_and_submit(dialog):
            self.assertTrue(dialog.external_evidence)
            self.assertEqual(dialog.action.findData("accept"),-1)
            self.assertTrue(dialog.save(additions=[str(source)]))
            dialog.action.setCurrentIndex(dialog.action.findData("answer"))
            dialog.submit()
            self.wait_for_submission(dialog)
            return 1

        with patch.object(ReviewDialog,"exec",add_and_submit):
            self.assertIn("已答复",window.item_action("answer",True))
        revisions = review_materials.revisions(self.db,row["id"])
        rerun = scheduler.claim(self.db,item_id=self.iid)
        self.assertEqual(rerun["stage"]["id"],"review")
        self.assertEqual(rerun["item"]["review_materials"],revisions)
        self.assertIn("原碰撞图.svg",rerun["item"]["human_notes"]["notes"])

    def test_slow_handoff_does_not_hold_the_signed_dialog_open(self):
        from game_loop_studio.review_ui import ReviewDialog
        from game_loop_studio.ui import Window

        window = Window(self.home)
        self.addCleanup(window.close)
        window.pid = self.pid
        window.refresh()
        window.queue.selectRow(0)
        report_started, finish_report, report_finished = Event(), Event(), Event()

        def delayed_report(db,home,project):
            self.assertEqual(project,self.pid)
            report_started.set()
            try:
                finish_report.wait(10)
            finally:
                report_finished.set()

        def submit(dialog):
            dialog.action.setCurrentIndex(dialog.action.findData("project_review"))
            dialog.notes.setPlainText("签收")
            dialog.submit()
            self.assertIsNotNone(dialog.pending_submission)
            self.assertFalse(dialog.confirm.isEnabled())
            dialog.submit()
            self.wait_for_submission(dialog)
            return 1

        with patch.object(ReviewDialog,"exec",submit), patch("game_loop_studio.review_ui.handoff.on_progress",delayed_report):
            try:
                self.assertIn("项目方已签收本阶段",window.review_decision())
                self.assertTrue(report_started.wait(2))
                self.assertFalse(report_finished.is_set())
                self.assertEqual(self.db.execute("SELECT status FROM work_items WHERE id=?",(self.iid,)).fetchone()[0],"DONE")
                self.assertEqual(self.db.execute("SELECT count(*) FROM decisions WHERE item=? AND action='project_review'",
                                                 (self.iid,)).fetchone()[0],1)
            finally:
                finish_report.set()
                report_finished.wait(2)

    def test_csv_revisions_survive_reruns_and_detect_concurrent_edits(self):
        from game_loop_studio.runner import handoff_brief

        path = self.home / "核实.csv"
        path.write_text("编号,核实\nA01,待核实\n", "utf-8")
        a = review_materials.MaterialTable(path)
        b = review_materials.MaterialTable(path)
        for table in (a, b):
            table.edit(table.sheets[0], 1, 1, "通过")
        saved = review_materials.save(self.db, self.iid, self.decision, [a])
        with self.assertRaisesRegex(ValueError, "更新的补录"):
            review_materials.save(self.db, self.iid, self.decision, [b])
        self.assertIn("A01,通过", Path(saved[str(path.resolve())]).read_text("utf-8-sig"))
        item_control.control(self.db, self.iid, "repair", notes="按核实表重新复核", decision_id=self.decision)
        self.assertEqual(review_materials.submitted(self.db, self.iid), saved)
        job = scheduler.claim(self.db, item_id=self.iid)
        self.assertEqual(job["item"]["review_materials"], saved)
        self.assertIn("核实.csv", handoff_brief(job["item"]))
        with self.assertRaisesRegex(ValueError, "事项已变更"):
            review_materials.save(self.db, self.iid, self.decision, [b])

    def test_review_and_final_confirmation_record_distinct_decisions(self):
        self.db.execute("UPDATE work_items SET metadata=json_set(metadata,'$.confirm',?) WHERE id=?",
                        ("确认正式报价", self.iid))
        item_control.control(self.db, self.iid, "project_review", notes="项目方已核对报价", decision_id=self.decision)
        self.assertFalse(self.signoff.exists())
        self.assertFalse(scheduler.dependencies_ready(self.db, self.next_item))
        self.assertIsNone(scheduler.claim(self.db, item_id=self.iid))
        final = self.db.execute("SELECT id,reason FROM decisions WHERE item=? AND resolved IS NULL",
                                (self.iid,)).fetchone()
        self.assertEqual(final["reason"], "STAGE_NEED_HUMAN")
        item_control.control(self.db, self.iid, "approve", notes="确认正式报价为 1 元", decision_id=final["id"])
        self.assertIn("确认正式报价为 1 元", self.signoff.read_text("utf-8"))
        self.assertTrue(scheduler.dependencies_ready(self.db, self.next_item))

    def test_revision_path_alias_does_not_look_like_a_new_edit(self):
        source = str(self.quote.resolve())
        first = review_materials.MaterialTable(self.quote)
        first.edit("报价", 1, 1, "2")
        v1 = Path(review_materials.save(self.db, self.iid, self.decision, [first])[source])
        # Equivalent database spelling from a previous session, without requiring 8.3 support on the test disk.
        alias = v1.parent / ".." / v1.parent.name / v1.name
        self.assertNotEqual(alias, v1)
        self.assertEqual(alias.resolve(strict=True), v1)
        self.db.execute("UPDATE decision_materials SET path=? WHERE decision=? AND source=?",
                        (str(alias), self.decision, source))
        second = review_materials.MaterialTable(self.quote, alias)
        second.edit("报价", 1, 1, "3")
        v2 = Path(review_materials.save(self.db, self.iid, self.decision, [second])[source])
        self.assertNotEqual(v1, v2)
        self.assertEqual(review_materials.MaterialTable(self.quote, v2).value("报价", 1, 1), "3")
        first.edit("报价", 1, 1, "4")
        with self.assertRaisesRegex(ValueError, "更新的补录"):
            review_materials.save(self.db, self.iid, self.decision, [first])

    def test_done_item_archive_shows_accepted_snapshot_versions_and_signed_decision(self):
        from PySide6.QtCore import Qt
        from game_loop_studio.review_archive import ArchiveDialog
        from game_loop_studio.ui import Window

        quote = self.quote.parent / "T05-1_quote.csv"
        quote.write_text("编号,正式报价,商务核实\nA01,1,通过\n", "utf-8")
        metadata = json.loads(self.db.execute("SELECT metadata FROM work_items WHERE id=?", (self.iid,)).fetchone()[0])
        metadata["outputs"].insert(0, quote.name)
        self.db.execute("UPDATE work_items SET metadata=? WHERE id=?", (json.dumps(metadata), self.iid))
        source = str(self.quote.resolve())
        first = review_materials.MaterialTable(self.quote)
        first.edit("报价", 1, 1, "2")
        v1 = review_materials.save(self.db, self.iid, self.decision, [first])[source]
        second = review_materials.MaterialTable(self.quote, v1)
        second.edit("报价", 1, 1, "1")
        v2 = review_materials.save(self.db, self.iid, self.decision, [second])[source]
        addition = self.home / "未采用.csv"
        addition.write_text("编号,单价\nA01,3\n", "utf-8")
        draft = review_materials.save(self.db, self.iid, self.decision, additions=[addition])[str(addition.resolve())]
        review_materials.withdraw(self.db, self.iid, self.decision, draft)
        item_control.control(self.db, self.iid, "project_review", notes="项目方确认报价和商务核实", decision_id=self.decision)
        quote.unlink()

        window = Window(self.home)
        self.addCleanup(window.close)
        window.pid = self.pid
        window.refresh()
        window.select_row(window.board, self.iid)
        self.assertFalse(window.archive_button.isHidden())

        def inspect(dialog):
            files = dialog.files.evidence
            self.assertIn("报价与商务核实", files.choose.currentText())
            self.assertIn("签收时保存的内容", files.info.text())
            model = files.preview.itemAt(0).widget().grid.model()
            self.assertEqual(model.data(model.index(1, 1), Qt.ItemDataRole.DisplayRole), "1")
            self.assertFalse(model.flags(model.index(1, 1)) & Qt.ItemFlag.ItemIsEditable)
            self.assertIn("项目方确认报价和商务核实", dialog.decisions.toPlainText())
            self.assertIn("signoff.md", dialog.signoffs.evidence.choose.currentText())
            versions = dialog.versions.evidence.choose
            self.assertIn("旧版本", versions.itemText(versions.findData(v1)))
            self.assertIn("已随决定提交", versions.itemText(versions.findData(v2)))
            self.assertIn("已撤销", versions.itemText(versions.findData(draft)))

        with patch.object(ArchiveDialog, "exec", inspect):
            window.archive_button.click()
        window.select_row(window.board, self.next_item)
        self.assertTrue(window.archive_button.isHidden())

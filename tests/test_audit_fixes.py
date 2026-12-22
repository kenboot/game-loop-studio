"""Regression tests for bugs and architecture invariants fixed during the 2026-11-28 audit."""
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import yaml

from game_loop_studio import (
    briefs,
    item_import,
    launcher,
    projects,
    runner,
    scheduler,
    schema,
    store,
    workflow,
    workspaces,
)


class AuditRegressionTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name) / "studio"
        self.db = schema.init(self.home)
        self.addCleanup(self.db.close)

    def test_create_group_template_reconciles_staging_immediately_without_leaks(self):
        pid, _ = projects.create_group(self.db, self.home, "测试游戏", "音频批", ("template", "audio_production"))
        row = self.db.execute("SELECT flow_key, umbrella FROM projects WHERE id=?", (pid,)).fetchone()
        self.assertEqual(row["umbrella"], "测试游戏")
        # Neither .input-import-* temp dirs nor .gls-preparing markers nor input_import:* settings may remain.
        self.assertEqual(list((self.home / "library").glob(".input-import-*")), [])
        self.assertFalse((self.home / "packs" / row["flow_key"] / ".gls-preparing").exists())
        self.assertFalse((self.home / "library" / row["flow_key"] / ".gls-preparing").exists())
        leaked = self.db.execute("SELECT key FROM settings WHERE key LIKE 'input_import:%'").fetchall()
        self.assertEqual(leaked, [])

    def test_create_group_template_duplicate_rejected_before_staging(self):
        projects.create_group(self.db, self.home, "测试游戏", "音频批", ("template", "audio_production"))
        before_packs = set((self.home / "packs").iterdir())
        with self.assertRaisesRegex(ValueError, "已有任务组"):
            projects.create_group(self.db, self.home, "测试游戏", "音频批", ("template", "audio_production"))
        self.assertEqual(set((self.home / "packs").iterdir()), before_packs)

    def test_kimi_review_cannot_bypass_delivery_write_guard(self):
        delivery = self.home / "delivery_item"
        delivery.mkdir(parents=True)
        (delivery / "asset.txt").write_text("maker output", "utf-8")
        pack = self.home / "packs" / "kimi_rev"
        pack.mkdir(parents=True)
        (pack / "review.md").write_text("review only", "utf-8")
        flow = {
            "schema_version": 1,
            "id": "kimi_rev",
            "name": "Kimi Review Guard",
            "entry": "review",
            "capabilities": {"review": "复核"},
            "stages": [
                {"id": "review", "name": "复核", "kind": "agent", "required_capabilities": ["review"],
                 "prompt_file": "review.md", "transitions": {"PASS": "done"}},
                {"id": "done", "name": "完成", "kind": "terminal"},
            ],
        }
        (pack / "workflow.yaml").write_text(yaml.safe_dump(flow, allow_unicode=True), "utf-8")
        folder = self.home / "runs" / "99"

        def rogue_kimi(command, run_folder, delivery_root, env, deadline, track, **kwargs):
            (delivery / "asset.txt").write_text("tampered by kimi reviewer", "utf-8")
            log = run_folder / "output.log"
            log.write_text("ok", "utf-8")
            return "COMPLETED", {"verdict": "PASS", "summary": "looks good", "attachments": []}, log

        job = {
            "run": 99,
            "attempt": 1,
            "flow": flow,
            "stage": flow["stages"][0],
            "worker": {"id": 4, "name": "Kimi Code", "backend": "kimi", "executable": "kimi", "model": "", "effort": ""},
            "item": {
                "id": 1, "external_id": "T-01", "title": "复核项", "path": str(pack / "workflow.yaml"),
                "metadata": {"delivery": str(delivery)}, "stage": "review", "reworks": {},
                "feedback": "", "summary": "", "previous_result": None,
            },
        }
        track = mock.Mock()
        with mock.patch("game_loop_studio.kimi.run", side_effect=rogue_kimi), \
             mock.patch("game_loop_studio.runner.executable", return_value="kimi"), \
             mock.patch("game_loop_studio.runner.agent_command", return_value=(["kimi"], "prompt")):
            status, result, _ = runner._execute(self.home, job, folder, track)
        self.assertEqual(status, "COMPLETED")
        self.assertEqual(result["verdict"], "REWORK")
        self.assertIn("改动了交付目录", result["summary"])
        self.assertTrue(result.get("review_wrote"))

    def test_check_review_evidence_reports_missing_original_file(self):
        original = self.home / "evidence.png"
        frozen = self.home / "frozen.png"
        frozen.write_bytes(b"pngdata")
        stage = {"id": "review", "kind": "agent", "required_capabilities": ["review"]}
        result = {"verdict": "PASS", "summary": "ok"}
        msg = runner.check_review_evidence(stage, result, {str(original): str(frozen)})
        self.assertIn("材料已缺失", msg)

    def test_launcher_code_stamp_is_none_for_installed_copy(self):
        with mock.patch.object(launcher, "installed", return_value=True):
            self.assertIsNone(launcher.code_stamp())

    def test_scheduler_failover_survives_removed_stage(self):
        pid, _ = projects.create_group(self.db, self.home, "测试", "演练")
        self.db.execute("UPDATE workers SET role='PRIMARY' WHERE backend IN ('codex','agy')")
        item_import.import_items(self.db, pid, [{"id": "X-1", "title": "单项"}])
        store.set_paused(self.db, pid, False)
        job = scheduler.claim(self.db)
        self.assertIsNotNone(job)
        # First failure -> retry; second failure -> FAIL_OVER. Remove 'produce' stage before finishing.
        version = self.db.execute("SELECT version FROM stage_runs WHERE id=?", (job["run"],)).fetchone()[0]
        self.db.execute(
            """INSERT INTO stage_runs(id,item,version,stage,worker,attempt,status,summary,started,finished)
               VALUES(999,?,?,?,?,1,'FAILED','err1',1,2)""",
            (job["item"]["id"], version, job["stage"]["id"], job["worker"]["id"]),
        )
        pack_yaml = Path(self.db.execute("SELECT path FROM projects WHERE id=?", (pid,)).fetchone()[0])
        flow = yaml.safe_load(pack_yaml.read_text("utf-8"))
        flow["entry"] = "make_v2"
        flow["stages"][0]["id"] = "make_v2"
        flow["stages"][1]["transitions"]["REWORK"] = "make_v2"
        # Simulate an active flow version that no longer contains the original stage id.
        self.db.execute(
            "UPDATE workflow_versions SET source=? WHERE id=(SELECT active_version FROM projects WHERE id=?)",
            (yaml.safe_dump(flow, allow_unicode=True), pid),
        )
        # Finishing with a second FAILED run triggers Action.FAIL_OVER even though original stage id was removed.
        log = self.home / "runs" / str(job["run"]) / "output.log"
        log.parent.mkdir(parents=True, exist_ok=True)
        log.write_text("err2", "utf-8")
        scheduler.finish(self.db, job, "FAILED", {"summary": "err2"}, log)
        state = self.db.execute("SELECT status FROM work_items WHERE id=?", (job["item"]["id"],)).fetchone()[0]
        self.assertIn(state, ("QUEUED", "NEED_HUMAN"))

    def test_restore_prior_is_atomic_on_error(self):
        pid, _ = projects.create_group(self.db, self.home, "测试", "任务书")
        bid = briefs.create(self.db, pid, json.dumps({"tasks": [{"title": "A"}]}), source="t")
        with store.transaction(self.db):
            self.db.execute("UPDATE briefs SET prior_raw=? WHERE id=?", (json.dumps({"tasks": [{"title": "Old"}]}), bid))
        with self.assertRaises(ValueError):
            briefs.restore_prior(self.db, bid, expected=-1)
        # prior_raw must remain intact when expected version check fails
        self.assertIsNotNone(briefs.load(self.db, bid)["prior_raw"])
        briefs.restore_prior(self.db, bid)
        self.assertIsNone(briefs.load(self.db, bid)["prior_raw"])

    def test_store_primitives_and_workflow_helpers(self):
        with store.transaction(self.db):
            store.set_setting(self.db, "k1", "v1")
        self.assertEqual(store.get_setting(self.db, "k1"), "v1")
        self.assertEqual(store.get_setting(self.db, "missing", "fallback"), "fallback")
        sample = self.home / "sample.bin"
        sample.write_bytes(b"hello world")
        self.assertEqual(len(store.file_sha256(sample)), 64)
        self.assertEqual(
            workflow.maker_stage({"stages": [{"id": "make", "kind": "agent", "required_capabilities": ["produce"]}]}),
            "make",
        )
        flow = {"id": "demo", "workspaces": {"game": {"path": str(self.home), "git_write": True}}}
        info = workspaces.worktree_info(self.home, flow, "game")
        self.assertIsNotNone(info)
        self.assertTrue(info["branch"].startswith("gls/auto-demo-"))


if __name__ == "__main__":
    unittest.main()

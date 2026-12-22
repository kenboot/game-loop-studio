"""Public distribution, onboarding and upgrade guarantees."""
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
from game_loop_studio import doctor, packs, projects, schema


class ReleaseTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name) / "独立目录 with spaces"

    def test_doctor_does_not_open_selected_database(self):
        self.home.mkdir()
        database = self.home / "studio.db"
        database.write_bytes(b"Do not open this user database")
        result = subprocess.run([sys.executable, "-m", "game_loop_studio", "--data-dir", str(self.home), "doctor"],
                                capture_output=True, timeout=90, encoding="utf-8", errors="replace")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("3/3", result.stdout)
        self.assertNotIn(str(self.home), result.stdout)
        self.assertEqual(database.read_bytes(), b"Do not open this user database")
        self.assertEqual(list(self.home.iterdir()), [database])

    def test_listing_templates_does_not_create_a_data_folder(self):
        from game_loop_studio import cli
        with patch("builtins.print") as emit:
            self.assertEqual(cli.main(["--data-dir", str(self.home), "templates"]), 0)
        self.assertEqual(emit.call_count, len(packs.PUBLIC_TEMPLATES))
        self.assertFalse(self.home.exists())

    def test_templates_are_complete_and_copies_are_independent(self):
        self.assertEqual(doctor.check_templates(), len(packs.PUBLIC_TEMPLATES))
        self.assertEqual({p["key"] for p in projects.templates()}, set(packs.PUBLIC_TEMPLATES))
        first = next(p for p in projects.templates() if p["inputs"])
        first["inputs"].clear()
        self.assertTrue(next(p for p in projects.templates() if p["key"] == first["key"])["inputs"])
        source = "schema_version: 1\nname: before\n"
        self.assertEqual(projects._template_source(source)["name"], "before")
        self.assertEqual(projects._template_source(source.replace("before", "after"))["name"], "after")

    def test_old_database_gets_an_optional_receipt_marker(self):
        with closing(schema.init(self.home)) as db:
            pid = packs.demo(db, self.home)
            db.execute("ALTER TABLE decisions DROP COLUMN last_completed_run")
            db.execute("PRAGMA user_version=1")
            db.commit()
        with closing(schema.init(self.home)) as db:
            self.assertIn("last_completed_run", {r[1] for r in db.execute("PRAGMA table_info(decisions)")})
            self.assertEqual(db.execute("SELECT count(*) FROM work_items WHERE project=?", (pid,)).fetchone()[0], 3)
            self.assertIsNone(db.execute("PRAGMA foreign_key_check").fetchone())

    def test_welcome_opens_demo_without_model_login_or_automatic_dispatch(self):
        from PySide6.QtWidgets import QApplication
        from game_loop_studio import setup_ui, ui
        app = QApplication.instance() or QApplication([])
        window = ui.Window(self.home)
        window.force_close = True
        self.addCleanup(window.close)
        with patch.object(setup_ui.accounts, "test") as login, patch.object(window, "start_dispatcher") as dispatch:
            wizard = setup_ui.SetupWizard(window)
            window.search.setText("not a demo")
            wizard.demo_button.click()
            app.processEvents()
            login.assert_not_called()
            dispatch.assert_not_called()
        from game_loop_studio import updates
        self.assertFalse(window.release_check_on.isChecked())
        window.release_check_on.click()
        self.assertEqual(updates.setting(window.db, updates.URL), updates.OFFICIAL_URL)
        window.release_check_on.click()
        self.assertFalse(updates.setting(window.db, updates.URL))
        self.assertEqual(window.board.rowCount(), 3)
        self.assertEqual(window.tabs.currentIndex(), 0)
        self.assertIn("已暂停", window.project.currentText())
        window.db.execute("UPDATE projects SET paused=0")
        window.update_archive_controls()
        self.assertIn("进行中", window.project.currentText())
        self.assertEqual(window.db.execute("SELECT count(*) FROM stage_runs").fetchone()[0], 0)
        label, _, hint = ui.dispatch_status(False, True, False, idle=True, needs_human=True)
        self.assertIn("待你处理", label)
        self.assertNotIn("工作都已结束", hint)

    def test_first_run_retries_only_dll_loading_before_opening_any_windows(self):
        from game_loop_studio import startup
        entry = object()
        busy = ImportError("DLL load failed while importing QtWidgets: another process is using this file")
        with patch.object(startup, "_import_desktop", side_effect=[busy, busy, entry]) as loader, \
             patch.object(startup.time, "sleep") as delay:
            self.assertIs(startup.desktop_entry(), entry)
            self.assertEqual((loader.call_count, delay.call_count), (3, 2))
        with patch.object(startup, "_import_desktop", side_effect=busy) as loader, \
             patch.object(startup.time, "sleep") as delay:
            with self.assertRaisesRegex(ImportError, "QtWidgets"):
                startup.desktop_entry()
            self.assertEqual((loader.call_count, delay.call_count), (6, 5))
        with patch.object(startup, "_import_desktop", side_effect=ModuleNotFoundError("missing")) as loader:
            with self.assertRaisesRegex(ModuleNotFoundError, "missing"):
                startup.desktop_entry()
            loader.assert_called_once()

    def test_wheel_and_installer_include_only_explicit_public_files(self):
        import tomllib
        from game_loop_studio import packaging
        root = Path(__file__).resolve().parents[1]
        manifest = tomllib.loads((root / "pyproject.toml").read_text("utf-8"))["tool"]["setuptools"]
        names = manifest["package-data"]["workflow_packs"]
        self.assertEqual(len(names), len(set(names)))
        self.assertFalse(any("*" in name or ".." in Path(name).parts for name in names))
        self.assertEqual({Path(name).parts[0] for name in names}, {"local_demo", *packs.PUBLIC_TEMPLATES})
        packaging.copy_app(self.home)
        folder = self.home / "workflow_packs"
        self.assertEqual({p.relative_to(folder).as_posix() for p in folder.rglob("*") if p.is_file()},
                         {"__init__.py", *names})

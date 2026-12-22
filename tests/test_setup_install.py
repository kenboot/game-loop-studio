import os
import struct
import subprocess
import sys
import tempfile
import time
import unittest
import zipfile
from pathlib import Path
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM","offscreen")

from game_loop_studio import launcher,packaging,schema,store

ROOT = Path(__file__).resolve().parents[1]


def gui_subsystem(path):
    data = Path(path).read_bytes()
    pe = struct.unpack("<I",data[0x3c:0x40])[0]
    return struct.unpack("<H",data[pe+24+68:pe+24+70])[0]==2


class InstallerTest(unittest.TestCase):
    def setUp(self):
        (ROOT/".test-runs").mkdir(exist_ok=True)
        self.tmp = tempfile.TemporaryDirectory(dir=ROOT/".test-runs")
        self.addCleanup(self.cleanup_build)

    def cleanup_build(self):
        # A scanner may briefly hold newly created DLLs open on Windows.
        for attempt in range(8):
            try:
                self.tmp.cleanup()
                return
            except PermissionError as exc:
                if getattr(exc, "winerror", None) != 32 or attempt == 7:
                    raise
                time.sleep(0.15 * (attempt + 1))

    def test_version_comes_from_pyproject(self):
        self.assertRegex(packaging.version(),r"^\d+\.\d+\.\d+$")

    @unittest.skipUnless(os.name=="nt" and launcher.csc(),"needs the Windows .NET Framework compiler")
    def test_launcher_and_uninstaller_compile_as_windowless_programs(self):
        folder = Path(self.tmp.name)
        icon = folder/"app.ico"
        icon.write_bytes(launcher.icon_bytes())
        refs = ("System.IO.Compression.dll","System.Drawing.dll","System.Windows.Forms.dll")
        app = packaging.compile_cs(packaging.LAUNCHER_CS.replace("%VERSION%","1.2.3"),folder/"Game Loop Studio.exe",icon)
        uninstall = packaging.compile_cs(packaging.SETUP_CS.replace("%VERSION%","1.2.3"),folder/"uninstall.exe",icon,refs=refs)
        self.assertTrue(gui_subsystem(app))
        self.assertTrue(gui_subsystem(uninstall))

    def test_payload_never_ships_generated_bytecode_or_local_data(self):
        folder = Path(self.tmp.name) / "stage"
        cache = folder / "Lib" / "__pycache__"
        cache.mkdir(parents=True)
        (cache / "module.pyc").write_bytes(b"private build path")
        (folder / "app.py").write_text("", "utf-8")
        bundle = folder.parent / "payload.zip"
        self.assertEqual(packaging.zip_folder(folder, bundle), 1)
        with zipfile.ZipFile(bundle) as archive:
            self.assertEqual(archive.namelist(), ["app.py"])
        (folder / "studio.db").touch()
        with self.assertRaisesRegex(ValueError, "studio.db"):
            packaging.zip_folder(folder, bundle)

    def test_runtime_keeps_only_the_qt_parts_in_use(self):
        site = Path(self.tmp.name)/"site"
        packaging.copy_dependencies(site)
        qt = site/"PySide6"
        for name in ("QtCore.pyd","QtGui.pyd","QtWidgets.pyd","QtSvg.pyd","Qt6Core.dll","Qt6Widgets.dll","__init__.py"):
            self.assertTrue((qt/name).is_file(),name)
        self.assertTrue((qt/"plugins"/"platforms"/"qwindows.dll").is_file())
        self.assertFalse((qt/"Qt6WebEngineCore.dll").exists())
        self.assertFalse((qt/"plugins"/"sqldrivers").exists())
        for name in ("yaml","psutil","shiboken6"):
            self.assertTrue((site/name).is_dir(),name)

    def test_installed_copy_is_recognised(self):
        runtime = Path(self.tmp.name)/"Game Loop Studio"/"runtime"
        runtime.mkdir(parents=True)
        (runtime.parent/launcher.EXE_NAME).write_bytes(b"")
        (runtime.parent/"game-loop-studio.cmd").write_text("")
        with mock.patch.object(sys,"executable",str(runtime/"pythonw.exe")):
            self.assertTrue(launcher.installed())
            from game_loop_studio import guide
            self.assertIn("game-loop-studio.cmd",guide.command_prefix())
        self.assertFalse(launcher.installed())

    @unittest.skipUnless(os.name=="nt" and launcher.csc(),"需要 .NET Framework C# 编译器")
    def test_install_upgrade_rollback_and_remove_only_owned_files(self):
        base=Path(self.tmp.name)
        icon=base/"app.ico"
        icon.write_bytes(launcher.icon_bytes())
        refs=("System.IO.Compression.dll","System.Drawing.dll","System.Windows.Forms.dll")
        source=packaging.SETUP_CS.replace("%VERSION%","1.2.3")
        uninstaller=packaging.compile_cs(source,base/"uninstall.exe",icon,refs=refs)

        def installer(version,files):
            archive=base/f"{version}.zip"
            with zipfile.ZipFile(archive,"w") as z:
                z.writestr("Game Loop Studio.exe","test launcher")
                z.write(uninstaller,"uninstall.exe")
                for name,content in files.items():
                    z.writestr(name,content)
            return packaging.compile_cs(source,base/f"setup-{version}.exe",icon,refs=refs,resources=((archive,"payload.zip"),))

        v1=installer(1,{"runtime/first":"original A","runtime/second":"original B","runtime/obsolete":"old"})
        v2=installer(2,{"runtime/first":"new A","runtime/second":"new B"})
        def install(exe,root):
            return subprocess.run([exe,"/silent",f"/dir={root}","/noshortcuts","/noregistry"],
                                  cwd=base,capture_output=True,timeout=30).returncode

        legacy=base/"legacy"
        (legacy/"runtime").mkdir(parents=True)
        (legacy/"Game Loop Studio.exe").write_text("older version")
        (legacy/"runtime"/"private").write_text("owned by user")
        self.assertNotEqual(install(v1,legacy),0)
        self.assertEqual((legacy/"runtime"/"private").read_text(),"owned by user")
        self.assertEqual((legacy/"Game Loop Studio.exe").read_text(),"older version")

        target=base/"new installation"
        self.assertEqual(install(v1,target),0)
        runtime=target/"runtime"
        (runtime/"my work").write_text("extra data")
        (runtime/"obsolete").write_text("user's edited copy")
        with (runtime/"second").open("rb"):
            self.assertNotEqual(install(v2,target),0)
        self.assertEqual((runtime/"first").read_text(),"original A")
        self.assertEqual((runtime/"second").read_text(),"original B")
        (runtime/"second").write_text("custom B")
        self.assertNotEqual(install(v2,target),0)
        self.assertEqual((runtime/"second").read_text(),"custom B")
        (runtime/"second").write_text("original B")
        self.assertEqual(install(v2,target),0)
        self.assertEqual((runtime/"first").read_text(),"new A")
        self.assertEqual((runtime/"obsolete").read_text(),"user's edited copy")
        (runtime/"second").write_text("changed after upgrade")
        result=subprocess.run([target/"uninstall.exe","/silent"],cwd=base,capture_output=True,timeout=30)
        self.assertEqual(result.returncode,0)
        deadline=time.monotonic()+60
        markers=(target/"uninstall.exe",target/".game-loop-studio.install")
        while any(p.exists() for p in markers) and time.monotonic()<deadline:
            time.sleep(.1)
        self.assertEqual({p.name for p in target.rglob("*") if p.is_file()},{"my work","second","obsolete"})


class WizardTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from PySide6.QtWidgets import QApplication
        cls.app = QApplication.instance() or QApplication([])

    def test_shown_on_fresh_data_only(self):
        from game_loop_studio import setup_ui
        with tempfile.TemporaryDirectory(dir=ROOT/".test-runs") as name:
            db = schema.init(Path(name))
            try:
                self.assertTrue(setup_ui.needed(db))
                db.execute("UPDATE workers SET role='PRIMARY' WHERE backend='codex'")
                self.assertFalse(setup_ui.needed(db))                 # an existing set-up is left alone
                self.assertEqual(db.execute("SELECT value FROM settings WHERE key='onboarded'").fetchone()[0],"existing")
            finally:
                db.close()

    def test_walkthrough_reports_each_worker(self):
        from game_loop_studio import accounts,setup_ui
        from game_loop_studio.ui import Window
        verdicts = {"codex":("login","登录检查通过，尚未验证模型调用",""),"kimi":accounts.classify("AUTH_ERROR","Not logged in")}
        def fake_test(home,worker_id,call=True):
            from contextlib import closing
            with closing(store.connect(home)) as db:
                backend = db.execute("SELECT backend FROM workers WHERE id=?",(worker_id,)).fetchone()[0]
            return [("登录",backend=="codex","已用 ChatGPT 账号登录" if backend=="codex" else "未登录")],verdicts[backend]
        def found(backend,override=""):
            return None if backend=="agy" else sys.executable
        with tempfile.TemporaryDirectory(dir=ROOT/".test-runs") as name:
            w = Window(Path(name))
            try:
                w.error = self.fail
                with mock.patch.object(setup_ui.accounts,"test",side_effect=fake_test), \
                        mock.patch.object(setup_ui,"executable",side_effect=found):
                    wizard = setup_ui.SetupWizard(w)
                    self.assertTrue(all(card.future is None for card in wizard.cards))
                    wizard.rail.setCurrentRow(2)
                    end = time.monotonic()+10
                    while time.monotonic()<end and any(c.future is not None for c in wizard.cards):
                        self.app.processEvents()
                        time.sleep(0.02)
                    wizard.poll()
                cards = {c.backend:c for c in wizard.cards}
                self.assertIn("没有在这台电脑上找到",cards["agy"].state.text())
                self.assertIn("安装方法",cards["agy"].advice.text())
                self.assertFalse(cards["agy"].check_button.isHidden())
                self.assertFalse(cards["codex"].locate_button.isHidden())
                self.assertIn("登录检查通过",cards["codex"].advice.text())
                self.assertIn("下一步：点「登录 / 重新登录」",cards["kimi"].advice.text())
                cards["codex"].enable.setChecked(True)
                self.assertEqual(w.db.execute("SELECT role FROM workers WHERE backend='codex'").fetchone()[0],"PRIMARY")
                wizard.rail.setCurrentRow(1)
                self.assertIn("数据目录",wizard.env_list.text())
                wizard.rail.setCurrentRow(4)
                summary = wizard.summary_text.text()
                self.assertIn("Codex：已确认登录，尚未测试模型调用",summary)
                self.assertIn("Kimi Code：需要登录",summary)
                self.assertIn("Antigravity：未安装",summary)
                checked=([("真实调用",True,"模拟应答")],("ok","连接正常，账号可以接单",""))
                with mock.patch.object(setup_ui.accounts,"test",return_value=checked), \
                        mock.patch.object(setup_ui,"executable",side_effect=found):
                    cards["codex"].test_button.click()
                    cards["codex"].future.result(timeout=5)
                    wizard.poll()
                self.assertIn("Codex：连接正常，已启用",wizard.summary_text.text())
                wizard.open_guide.setChecked(False)
                wizard.next.click()
                self.assertEqual(w.db.execute("SELECT value FROM settings WHERE key='onboarded'").fetchone()[0],"done")
            finally:
                w.close()


if __name__ == "__main__":
    unittest.main()

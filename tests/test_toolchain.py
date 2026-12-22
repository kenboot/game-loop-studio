"""Managed command-line programs: the workbench installs the pinned build itself, checks it is the official file,
and workers use that one instead of whatever this computer happens to have."""
import hashlib
import io
import os
import shutil
import tarfile
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from game_loop_studio import runner, toolchain

ROOT = Path(__file__).resolve().parents[1]


def fake_release(folder, exe_bytes=b"MZ fake codex"):
    path = folder/"codex-npm-win32-x64-test.tgz"
    with tarfile.open(path,"w:gz") as bundle:
        for name,data in (("package/package.json",b"{}"),
                          ("package/vendor/x86_64-pc-windows-msvc/codex/codex.exe",exe_bytes),
                          ("package/vendor/x86_64-pc-windows-msvc/codex/codex-command-runner.exe",b"MZ helper")):
            info = tarfile.TarInfo(name)
            info.size = len(data)
            bundle.addfile(info,io.BytesIO(data))
    return path


class ToolchainTest(unittest.TestCase):
    def setUp(self):
        (ROOT/".test-runs").mkdir(exist_ok=True)
        tmp = tempfile.TemporaryDirectory(dir=ROOT/".test-runs")
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        self.release = fake_release(self.base)
        data = self.release.read_bytes()
        asset = {"file":self.release.name,"size":len(data),"sha256":hashlib.sha256(data).hexdigest(),
                 "url":"https://example.invalid/never-downloaded","exe":"codex.exe"}
        manifest = {"codex":{"name":"Codex CLI","version":"9.9.9","platforms":{"win-x64":asset}}}
        for patcher in (mock.patch.dict(os.environ,{"GLS_TOOLS_DIR":str(self.base/"tools")}),
                        mock.patch.object(toolchain,"MANIFEST",manifest),
                        mock.patch.object(toolchain,"platform_key",return_value="win-x64"),
                        mock.patch.object(toolchain,"download",side_effect=AssertionError("must not download"))):
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_installs_the_verified_official_file(self):
        self.assertIsNone(toolchain.installed("codex"))
        found = toolchain.install("codex",self.release)
        self.assertEqual(found["version"],"9.9.9")
        exe = Path(found["exe"])
        self.assertTrue(exe.is_file())
        self.assertEqual(exe.parent.parent.name,"x86_64-pc-windows-msvc")
        self.assertTrue((exe.parent/"codex-command-runner.exe").is_file())    # helpers stay next to it
        self.assertTrue(exe.is_relative_to(self.base/"tools"/"codex"/"9.9.9"))
        self.assertEqual(toolchain.install("codex",self.release),found)        # already there: nothing to do
        self.assertIn("已安装",toolchain.status()[0])

    def test_rejects_anything_but_the_official_file(self):
        forged = fake_release(self.base/"forged" if (self.base/"forged").mkdir() is None else self.base,b"MZ tampered!")
        with self.assertRaisesRegex(ValueError,"指纹|大小"):
            toolchain.install("codex",forged)
        padded = self.base/"padded.tgz"
        padded.write_bytes(self.release.read_bytes()+b"x")
        with self.assertRaisesRegex(ValueError,"大小"):
            toolchain.install("codex",padded)
        with self.assertRaisesRegex(ValueError,"不托管"):
            toolchain.install("unknown-cli",self.release)
        self.assertIsNone(toolchain.installed("codex"))
        self.assertFalse(any(p.name.startswith(".gls-") for p in (self.base/"tools").iterdir()))   # no staging left

    def test_workers_use_the_managed_program(self):
        elsewhere = self.base/"elsewhere"/"codex.exe"
        elsewhere.parent.mkdir()
        elsewhere.write_bytes(b"MZ")
        with mock.patch.object(runner.shutil,"which",lambda name:str(elsewhere) if name in ("codex","codex.exe") else None):
            self.assertEqual(runner.executable("codex"),str(elsewhere))           # nothing managed yet
            toolchain.set_managed_only(True)
            self.assertIsNone(runner.executable("codex"))                         # managed only: never pick up others
            found = toolchain.install("codex",self.release)
            self.assertEqual(runner.executable("codex"),found["exe"])
            toolchain.set_managed_only(False)
            self.assertEqual(runner.executable("codex"),found["exe"])             # managed comes first anyway
            self.assertEqual(runner.executable("codex",str(elsewhere)),str(elsewhere))   # an explicit path still wins

    def test_single_program_file_with_sha512(self):
        program = self.base/"cli_windows_x64.exe"
        program.write_bytes(b"MZ single-file cli")
        data = program.read_bytes()
        asset = {"file":program.name,"size":len(data),"sha512":hashlib.sha512(data).hexdigest(),
                 "url":"https://example.invalid/never","exe":"agy.exe"}
        with mock.patch.dict(toolchain.MANIFEST,{"agy":{"name":"Antigravity CLI","version":"1.0.0","platforms":{"win-x64":asset}}}):
            found = toolchain.install("agy",program)
            self.assertEqual(Path(found["exe"]).name,"agy.exe")
            self.assertEqual(Path(found["exe"]).read_bytes(),data)
            self.assertEqual(found["sha512"],asset["sha512"])
            toolchain.set_managed_only(False)
            self.assertEqual(runner.executable("agy"),found["exe"])
            tampered = self.base/"other.exe"
            tampered.write_bytes(b"MZ single-file cl!")     # same size, different bytes
            shutil.rmtree(toolchain.folder("agy"))
            with self.assertRaisesRegex(ValueError,"指纹"):
                toolchain.install("agy",tampered)

    def test_pinned_programs_never_update_themselves_mid_job(self):
        self.assertEqual(runner.worker_environment("agy").get("AGY_CLI_DISABLE_AUTO_UPDATE"),"1")
        self.assertEqual(runner.worker_environment("kimi",{"KIMI_CODE_HOME":"x"}).get("KIMI_CODE_NO_AUTO_UPDATE"),"1")
        self.assertNotIn("KIMI_CODE_NO_AUTO_UPDATE",runner.worker_environment("codex"))


class RealManifestTest(unittest.TestCase):
    def test_shipped_pins(self):
        hosts = {"codex":"github.com/openai/codex/releases/download/",
                 "agy":"storage.googleapis.com/antigravity-public/antigravity-cli/",
                 "kimi":"cdn.kimi.com/kimi-code/binaries/"}
        self.assertEqual(set(toolchain.MANIFEST),set(hosts))
        for backend,entry in toolchain.MANIFEST.items():
            self.assertRegex(entry["version"],r"^\d+\.\d+\.\d+$")
            self.assertEqual(set(entry["platforms"]),{"win-x64","win-arm64"},backend)
            for asset in entry["platforms"].values():
                self.assertIn(hosts[backend],asset["url"])
                self.assertIn(entry["version"],asset["url"])
                self.assertTrue(asset["url"].endswith("/"+asset["file"]),asset["url"])
                self.assertGreater(asset["size"],1_000_000)
                algorithm,value = toolchain.checksum(asset)
                self.assertRegex(value,r"^[0-9a-f]{%d}$" % {"sha256":64,"sha512":128}[algorithm])
                self.assertTrue(asset["exe"].endswith(".exe"))


if __name__ == "__main__":
    unittest.main()

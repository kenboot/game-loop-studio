import os
import shutil
import struct
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from game_loop_studio import launcher

ROOT = Path(__file__).resolve().parents[1]


class LauncherTest(unittest.TestCase):
    def test_child_processes_never_need_a_console(self):
        with tempfile.TemporaryDirectory() as name:
            folder = Path(name)
            for exe in ("python.exe","pythonw.exe"):
                (folder/exe).write_bytes(b"")
            with mock.patch.object(sys,"executable",str(folder/"pythonw.exe")):
                self.assertEqual(Path(launcher.console_python()).name,"python.exe")
            with mock.patch.object(sys,"executable",str(folder/"python.exe")):
                self.assertEqual(Path(launcher.console_python()).name,"python.exe")
                if os.name=="nt":
                    self.assertEqual(Path(launcher.windowless_python()).name,"pythonw.exe")
        from game_loop_studio.runner import executable
        self.assertTrue(Path(executable("script")).name.lower().startswith("python"))

    def test_icon_is_a_multi_size_ico(self):
        data = launcher.icon_bytes()
        reserved,kind,count = struct.unpack("<HHH",data[:6])
        self.assertEqual((reserved,kind,count),(0,1,7))
        size,offset = struct.unpack("<II",data[6+8:6+16])
        self.assertEqual(data[offset:offset+8],b"\x89PNG\r\n\x1a\n")

    @unittest.skipUnless(os.name=="nt" and launcher.csc(),"needs the Windows .NET Framework compiler")
    def test_build_produces_a_windows_gui_exe(self):
        (ROOT/".test-runs").mkdir(exist_ok=True)
        with tempfile.TemporaryDirectory(dir=ROOT/".test-runs") as name:
            root = Path(name)
            shutil.copy(ROOT/"start.cmd",root/"start.cmd")
            target = launcher.build(root)
            data = target.read_bytes()
            pe = struct.unpack("<I",data[0x3c:0x40])[0]
            subsystem = struct.unpack("<H",data[pe+24+68:pe+24+70])[0]
            self.assertEqual(subsystem,2,"must be a GUI-subsystem exe so Windows opens no console")
        with tempfile.TemporaryDirectory() as name:
            with self.assertRaises(ValueError):
                launcher.build(name)

    def test_cli_command_is_listed(self):
        result = subprocess.run([sys.executable,"-m","game_loop_studio","make-launcher","--help"],
                                capture_output=True,text=True,encoding="utf-8",timeout=60)
        self.assertEqual(result.returncode,0,result.stderr)
        self.assertIn("--desktop",result.stdout)


if __name__ == "__main__":
    unittest.main()

"""Exercise an official build without creating shortcuts or registering an application."""
import argparse
import hashlib
import os
from pathlib import Path
import subprocess
import tempfile
import time

GUI_CHECK = """
import os
from pathlib import Path
from PySide6.QtWidgets import QApplication
from game_loop_studio.ui import Window
from game_loop_studio.setup_ui import SetupWizard
app = QApplication([])
app.setStyle('Fusion')
window = Window(Path(os.environ["GLS_DATA_DIR"]))
try:
    wizard = SetupWizard(window)
    wizard.demo_button.click()
    window.show()
    app.processEvents()
    if window.tabs.currentIndex() or window.grab().isNull():
        raise RuntimeError('Task board did not render')
    if window.db.execute("SELECT count(*) FROM work_items").fetchone()[0] != 3:
        raise RuntimeError('Demo should have three items')
finally:
    window.force_close = True
    window.close()
"""


def require(condition, detail):
    if not condition:
        raise RuntimeError(detail)


def exercise(setup):
    with tempfile.TemporaryDirectory(prefix="gls-install-") as tmp:
        root = Path(tmp)
        app = root / "安装目录 Game Loop"
        data = root / "独立数据"
        data.mkdir()
        env = {**os.environ, "GLS_DATA_DIR": str(data), "QT_QPA_PLATFORM": "offscreen",
               "PYTHONPATH": str(root), "PYTHONHOME": str(root)}
        # Loading from the current directory or PYTHONPATH would break this test.
        (root / "yaml.py").write_text("raise RuntimeError('untrusted working directory')", "utf-8")

        def run(*args):
            process = subprocess.run(args, cwd=root, env=env, timeout=150, capture_output=True,
                                     creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            if process.returncode:
                raw = process.stdout + process.stderr
                try:
                    detail = raw.decode("utf-8")
                except UnicodeDecodeError:
                    detail = raw.decode("mbcs", errors="replace")
                raise RuntimeError(f"{args[0].name} failed ({process.returncode})\n{detail}")

        flags = ("/silent", "/noshortcuts", "/noregistry", f"/dir={app}")
        run(setup, *flags)
        python = app / "runtime" / "python.exe"
        require((app / "LICENSE").is_file(), "License missing")
        require((app / "licenses" / "lgpl-3.0.txt").is_file(), "Qt license missing")
        require((app / "Check-Installation.cmd").is_file(), "Self-check missing")
        require(not list(app.rglob("*.db")), "Installation must not ship databases")
        require(not list(app.rglob("*.pyc")), "Installation must not ship bytecode")
        run(app / "game-loop-studio.cmd", "doctor")
        require(not list(data.iterdir()), "Doctor wrote outside its temporary directory")
        run(python, "-B", "-c", GUI_CHECK)
        run(python, "-B", "-m", "game_loop_studio", "certify")
        database = data / "studio.db"
        before = hashlib.sha256(database.read_bytes()).digest()
        extra = app / "unmanaged.txt"
        extra.write_text("user file", "utf-8")
        run(setup, *flags)
        require(extra.read_text("utf-8") == "user file", "Upgrade removed a user file")
        run(app / "uninstall.exe", "/silent")
        deadline = time.monotonic() + 30
        while (app / "uninstall.exe").exists() and time.monotonic() < deadline:
            time.sleep(0.2)
        require(not python.exists() and not (app / "uninstall.exe").exists(), "Incomplete uninstall")
        require(extra.read_text("utf-8") == "user file", "Uninstall removed a user file")
        require(hashlib.sha256(database.read_bytes()).digest() == before, "Database changed")
        print("OK: install, doctor, UI, replay, upgrade, uninstall and data retention")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("setup", type=Path)
    exercise(parser.parse_args().setup.resolve(strict=True))

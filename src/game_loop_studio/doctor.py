"""Offline installation check. Never open the user's database or their workflow copies."""
import os
import platform
import sqlite3
import subprocess
import sys
import tempfile
from contextlib import closing
from pathlib import Path

from . import item_control, launcher, packs, projects, reporting, schema, store, version, workflow


def _child(args, folder, *, timeout=60, offscreen=False):
    env = {**os.environ, "GLS_DATA_DIR": str(folder), "GLS_ACTIVE_HOME": str(folder),
           "PYTHONIOENCODING": "utf-8"}
    if offscreen:
        env["QT_QPA_PLATFORM"] = "offscreen"
    result = subprocess.run([launcher.console_python(), "-B", *args], env=env, timeout=timeout,
                            capture_output=True, text=True, encoding="utf-8", errors="replace",
                            creationflags=launcher.NO_WINDOW)
    if result.returncode:
        detail = (result.stderr or result.stdout).strip().splitlines()
        raise RuntimeError(detail[-1][-250:] if detail else f"进程退出码 {result.returncode}")
    return result.stdout.strip()


def check_templates():
    templates = projects.templates()
    keys = {entry["key"] for entry in templates}
    missing = set(packs.PUBLIC_TEMPLATES) - keys
    if missing:
        raise RuntimeError("缺少模板 " + ", ".join(sorted(missing)))
    for entry in templates:
        folder = entry["folder"]
        workflow.validate((folder / "workflow.yaml").read_text("utf-8-sig"), folder)
        if not (folder / "example_brief.json").is_file():
            raise RuntimeError(f"{entry['key']} 缺少示例任务书")
    return len(templates)


def check_demo(home):
    # A pristine database seeds just the script worker. Fail closed if that ever changes.
    with closing(schema.init(home)) as db:
        pid = packs.demo(db, home)
        flow = db.execute("SELECT path FROM projects WHERE id=?", (pid,)).fetchone()
        source = Path(flow[0])
        spec = workflow.validate(source.read_text("utf-8-sig"), source.parent)
        if any(stage["kind"] not in {"script", "human_gate", "terminal"} for stage in spec["stages"]):
            raise RuntimeError("演练包含外部工人，已停止")
        if db.execute("SELECT 1 FROM workers WHERE role != 'DISABLED' AND backend != 'script'").fetchone():
            raise RuntimeError("临时库出现已启用的模型工人，已停止")
        store.set_paused(db, pid, False)
        _child(["-m", "game_loop_studio", "--data-dir", str(home), "daemon", "--drain"], home)
        rows = db.execute("SELECT id,status FROM work_items ORDER BY external_id").fetchall()
        if [r["status"] for r in rows] != ["DONE", "DONE", "NEED_HUMAN"]:
            raise RuntimeError("未到达预期签收点，检查本地脚本权限和磁盘空间")
        revisions = db.execute("SELECT count(*) FROM stage_runs WHERE verdict='REWORK'").fetchone()[0]
        if revisions != 1:
            raise RuntimeError("演练返修记录异常")
        item_control.control(db, rows[-1]["id"], "approve")
        if db.execute("SELECT count(*) FROM work_items WHERE status='DONE'").fetchone()[0] != 3:
            raise RuntimeError("模拟签收未完成")
        report = reporting.make_digest(db, home, pid)
        if "DEMO-02" not in report.read_text("utf-8") or db.execute("PRAGMA foreign_key_check").fetchone():
            raise RuntimeError("汇报或数据库关联异常")


def run(log=print):
    log(f"Game Loop Studio {version()} · Python {platform.python_version()} · "
        f"{platform.system()} {platform.machine()} · SQLite {sqlite3.sqlite_version}")
    step = "临时目录"
    try:
        with tempfile.TemporaryDirectory(prefix="gls-check-") as folder:
            home = Path(folder) / "demo"
            step = "运行库与 Qt 离屏窗口"
            info = _child(["-c", """
from game_loop_studio.startup import desktop_entry
desktop_entry()
import PySide6, yaml, psutil, openpyxl
from PySide6.QtWidgets import QApplication, QWidget
from PySide6.QtSvg import QSvgRenderer
app = QApplication([])
widget = QWidget()
widget.resize(100, 50)
if widget.grab().isNull():
    raise RuntimeError("Qt rendering failed")
print("PySide6", PySide6.__version__, "PyYAML", yaml.__version__, "psutil", psutil.__version__,
      "openpyxl", openpyxl.__version__)
"""], home, offscreen=True)
            log(f"[OK] {step} · {info}")
            step = "内置模板"
            log(f"[OK] {step} · {check_templates()} 套")
            step = "本地演练"
            check_demo(home)
            log("[OK] 本地演练 · 完成 3/3，返修 1 次，模拟签收并生成汇报")
            step = "清理临时目录"
    except (OSError, ValueError, KeyError, RuntimeError, ImportError, sqlite3.Error, subprocess.SubprocessError) as exc:
        log(f"[ERROR] {step} · {exc}")
        log("请检查可写的临时目录与剩余空间。安装版可重新安装，源码版可重新运行 start.cmd。")
        return 1
    log("自检通过。未访问你的项目或调用模型。模型登录、联网与实机验收需单独验证。")
    return 0

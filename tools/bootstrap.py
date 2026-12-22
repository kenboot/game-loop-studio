"""Provision a checkout in its own venv. Only the Python standard library is required."""
import os
import platform
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
ENV = ROOT / ".venv"
PY = ENV / "Scripts" / "python.exe"
PYW = ENV / "Scripts" / "pythonw.exe"
LOCK = ROOT / "requirements.txt"


def valid_python():
    return (sys.platform == "win32" and platform.python_implementation() == "CPython"
            and (3, 12) <= sys.version_info < (3, 15) and sys.maxsize > 2**32
            and platform.machine().lower() in {"amd64", "x86_64"}
            and getattr(sys, "_is_gil_enabled", lambda: True)())


def ready():
    from importlib import metadata
    for line in LOCK.read_text("utf-8-sig").splitlines():
        if not line.strip() or line.startswith("#"):
            continue
        name, pin = line.split("==")
        try:
            if metadata.version(name) != pin:
                return False
        except metadata.PackageNotFoundError:
            return False
    return PY.with_name("game-loop-studio.exe").is_file()


def main():
    if not valid_python():
        raise RuntimeError("请安装 Windows x64 的标准 CPython 3.12、3.13 或 3.14，或使用自带环境的安装版。")
    os.chdir(ROOT)
    for name in ("PYTHONHOME", "PYTHONPATH", "PYTHONUSERBASE", "PYTHONSTARTUP"):
        os.environ.pop(name, None)
    os.environ.update(PYTHONNOUSERSITE="1", PYTHONUTF8="1", PIP_DISABLE_PIP_VERSION_CHECK="1")
    if Path(sys.executable).absolute() != PY:
        if not PY.is_file():
            print("正在创建项目专用的 Python 环境…", flush=True)
            subprocess.run([sys.executable, "-I", "-m", "venv", str(ENV)], check=True)
        return subprocess.call([str(PY), "-I", __file__, *sys.argv[1:]])

    if not (ENV / "pyvenv.cfg").is_file() or sys.prefix == sys.base_prefix:
        raise RuntimeError(".venv 不是有效的项目虚拟环境。")
    repair = "--repair" in sys.argv[1:]
    if repair or not ready():
        print("正在安装锁定版本的依赖，首次下载约 85 MB…", flush=True)
        pip = [str(PY), "-I", "-m", "pip", "install"]
        subprocess.run([*pip, "--only-binary=:all:", *(["--force-reinstall"] if repair else []),
                        "-r", str(LOCK)], check=True)
        subprocess.run([*pip, "--no-deps", "-e", "."], check=True)
        subprocess.run([str(PY), "-I", "-m", "pip", "check"], check=True)
    subprocess.run([str(PY), "-I", "-c",
                    "from game_loop_studio.startup import desktop_entry; desktop_entry(); import yaml, psutil, openpyxl, workflow_packs"], check=True)
    target = ROOT / "Game Loop Studio.exe"
    if (not target.exists() or repair or
            any(path.stat().st_mtime > target.stat().st_mtime
                for path in (ROOT / "pyproject.toml", ROOT / "src/game_loop_studio/launcher.py"))):
        if subprocess.call([str(PY), "-m", "game_loop_studio", "make-launcher"]):
            print("未生成独立启动器，仍可用 start.cmd 启动。", flush=True)
    if "--doctor" in sys.argv:
        return subprocess.call([str(PY), "-m", "game_loop_studio", "doctor"])
    args = [a for a in sys.argv[1:] if a != "--repair"]
    subprocess.Popen([str(PYW), "-m", "game_loop_studio", *args, "gui"], cwd=ROOT)
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
        print(f"启动未完成 · {exc}", file=sys.stderr)
        raise SystemExit(1)

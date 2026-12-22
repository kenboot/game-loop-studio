"""Windows 启动程序：在仓库根目录生成「Game Loop Studio.exe」，双击即打开工作台，不留命令行窗口。

启动程序本身只是一个很小的 .NET 窗口程序（用系统自带的 csc 编译，无需另装工具）：
它用虚拟环境里的 pythonw.exe 打开工作台；若环境缺失或启动失败，就改为运行 start.cmd，
让安装进度与错误信息显示出来。工作台里的后台调度和脚本工人同样以无窗口方式运行。"""
import os
import struct
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
EXE_NAME = "Game Loop Studio.exe"
NO_WINDOW = getattr(subprocess,"CREATE_NO_WINDOW",0)


def installed():
    """True when running from an installed copy (runtime folder next to Game Loop Studio.exe), not the source tree."""
    runtime = Path(sys.executable).resolve().parent
    return runtime.name.lower()=="runtime" and (runtime.parent/EXE_NAME).is_file()


def console_python():
    """python.exe for child scripts: pythonw has no usable stdio when its output is piped."""
    current = Path(sys.executable)
    if current.name.lower()=="pythonw.exe" and current.with_name("python.exe").is_file():
        return str(current.with_name("python.exe"))
    return sys.executable


def code_stamp():
    """When this program's own files last changed (ns), or None in a packaged build, whose files never change in place.

    The dispatcher and the window load the code once; comparing this with what each one started on tells whether
    they still run an older version than the one on disk."""
    if installed() or getattr(sys,"frozen",False):
        return None
    root = Path(__file__).resolve().parent
    try:
        return max(p.stat().st_mtime_ns for p in root.rglob("*")
                   if p.suffix in (".py",".md",".sql",".json") and "__pycache__" not in p.parts)
    except (OSError,ValueError):
        return None


def relaunch_command():
    """(program, arguments) that start this same window again."""
    args = sys.argv[1:]
    if getattr(sys,"frozen",False):
        return sys.executable,args
    return windowless_python(),["-m","game_loop_studio",*args]


def windowless_python():
    """pythonw.exe for background processes, so Windows never opens a console window for them."""
    current = Path(sys.executable)
    if os.name=="nt" and current.with_name("pythonw.exe").is_file():
        return str(current.with_name("pythonw.exe"))
    return sys.executable


CS_SOURCE = r'''using System;
using System.Diagnostics;
using System.IO;
using System.Reflection;
using System.Windows.Forms;

[assembly: AssemblyTitle("Game Loop Studio")]
[assembly: AssemblyProduct("Game Loop Studio")]
[assembly: AssemblyDescription("Game Loop Studio 游戏开发工作台")]
[assembly: AssemblyVersion("%VERSION%.0")]

static class Launcher
{
    [STAThread]
    static int Main(string[] args)
    {
        string root = AppDomain.CurrentDomain.BaseDirectory.TrimEnd('\\');
        string pythonw = Path.Combine(root, @".venv\Scripts\pythonw.exe");
        string setup = Path.Combine(root, "start.cmd");
        string extra = Join(args);
        if (File.Exists(pythonw))
        {
            ProcessStartInfo info = new ProcessStartInfo(pythonw, "-m game_loop_studio " + extra + " gui");
            info.WorkingDirectory = root;
            info.UseShellExecute = false;
            info.EnvironmentVariables.Remove("PYTHONHOME");
            info.EnvironmentVariables["PYTHONNOUSERSITE"] = "1";
            info.EnvironmentVariables["PYTHONUTF8"] = "1";
            info.EnvironmentVariables["PYTHONPATH"] = Path.Combine(root, "src") + ";" + root;
            try
            {
                Process app = Process.Start(info);
                // Still running after a few seconds means the workbench is up; a quick failure falls back to start.cmd.
                if (!app.WaitForExit(10000) || app.ExitCode == 0)
                    return 0;
            }
            catch (Exception) { }
        }
        if (!File.Exists(setup))
        {
            MessageBox.Show("没有找到 start.cmd。请把 Game Loop Studio.exe 放在仓库根目录。", "Game Loop Studio",
                MessageBoxButtons.OK, MessageBoxIcon.Error);
            return 1;
        }
        // First run or broken environment: show start.cmd so installation progress and errors are visible.
        ProcessStartInfo repair = new ProcessStartInfo(Environment.GetEnvironmentVariable("ComSpec") ?? "cmd.exe",
            "/c \"\"" + setup + "\" " + extra + "\"");
        repair.WorkingDirectory = root;
        repair.UseShellExecute = true;
        Process.Start(repair);
        return 0;
    }

    static string Join(string[] args)
    {
        string[] parts = new string[args.Length];
        for (int i = 0; i < args.Length; i++)
            parts[i] = args[i].IndexOfAny(new char[] { ' ', '\t', '"' }) >= 0 ? "\"" + args[i].Replace("\"", "\\\"") + "\"" : args[i];
        return string.Join(" ", parts);
    }
}
'''


def csc():
    windir = Path(os.environ.get("WINDIR","C:/Windows"))
    for framework in ("Framework64","Framework"):
        found = sorted((windir/"Microsoft.NET"/framework).glob("v4*/csc.exe"))
        if found:
            return found[-1]
    return None


def icon_bytes(sizes=(16,24,32,48,64,128,256)):
    """A Windows .ico with PNG frames of the app logo."""
    from PySide6.QtCore import QBuffer,QIODevice
    from .theme import logo_image
    frames = []
    for size in sizes:
        buffer = QBuffer()
        buffer.open(QIODevice.OpenModeFlag.WriteOnly)
        logo_image(size).save(buffer,"PNG")
        frames.append((size,bytes(buffer.data())))
    header = struct.pack("<HHH",0,1,len(frames))
    offset = 6+16*len(frames)
    entries,payload = b"",b""
    for size,data in frames:
        entries += struct.pack("<BBBBHHII",size%256,size%256,0,0,1,32,len(data),offset+len(payload))
        payload += data
    return header+entries+payload


def build(root=ROOT):
    """Compile the launcher into <repo>/Game Loop Studio.exe and return its path."""
    root = Path(root)
    if os.name!="nt":
        raise ValueError("启动程序只在 Windows 上生成")
    if not (root/"start.cmd").is_file():
        raise ValueError(f"{root} 不是 Game Loop Studio 仓库根目录（缺少 start.cmd）")
    compiler = csc()
    if not compiler:
        raise ValueError("没有找到系统自带的 C# 编译器（.NET Framework 4），仍可双击 start.cmd 启动")
    work = root/"build"/"launcher"
    work.mkdir(parents=True,exist_ok=True)
    import re
    ver = "0.1.0"
    try:
        match = re.search(r'^version\s*=\s*"([^"]+)"',(root/"pyproject.toml").read_text("utf-8"),re.M)
        if match:
            ver = match.group(1)
    except OSError:
        pass
    (work/"launcher.cs").write_text(CS_SOURCE.replace("%VERSION%",ver),"utf-8-sig")
    (work/"app.ico").write_bytes(icon_bytes())
    target = root/EXE_NAME
    result = subprocess.run([str(compiler),"/nologo","/optimize","/target:winexe",f"/win32icon:{work/'app.ico'}",
                             f"/out:{target}",str(work/"launcher.cs")],capture_output=True,text=True,
                            encoding="utf-8",errors="replace",creationflags=NO_WINDOW,timeout=120)
    if result.returncode or not target.is_file():
        raise ValueError("生成启动程序失败：\n"+(result.stdout+result.stderr).strip())
    return target


def desktop_shortcut(target):
    """Put a 'Game Loop Studio' shortcut on the current user's desktop (OneDrive-redirected desktops included)."""
    target = Path(target)
    quoted = lambda path:str(path).replace("'","''")
    script = ("[Console]::OutputEncoding=[Text.Encoding]::UTF8;$d=[Environment]::GetFolderPath('Desktop');"
              "$s=(New-Object -ComObject WScript.Shell).CreateShortcut((Join-Path $d 'Game Loop Studio.lnk'));"
              f"$s.TargetPath='{quoted(target)}';$s.WorkingDirectory='{quoted(target.parent)}';$s.IconLocation='{quoted(target)},0';"
              "$s.Description='Game Loop Studio 游戏开发工作台';$s.Save();Join-Path $d 'Game Loop Studio.lnk'")
    result = subprocess.run(["powershell","-NoProfile","-NonInteractive","-Command",script],capture_output=True,
                            text=True,encoding="utf-8",errors="replace",creationflags=NO_WINDOW,timeout=60)
    if result.returncode:
        raise ValueError("创建桌面快捷方式失败："+result.stderr.strip())
    return result.stdout.strip()

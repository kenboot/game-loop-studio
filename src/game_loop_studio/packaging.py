"""生成 Windows 安装包：一个 Setup.exe，新电脑上双击即可安装，无需先装 Python。

安装包内容（build/installer/Game Loop Studio/）：
  runtime/                 精简的 Python 运行环境 + PySide6（只含用到的 Qt 模块）+ PyYAML + psutil + 本程序
  Game Loop Studio.exe     启动程序：无窗口打开工作台，数据放在 %LOCALAPPDATA%\\Game Loop Studio\\data
  game-loop-studio.cmd     命令行入口，供外部 Agent 和脚本使用
  uninstall.exe            卸载程序（也登记在 Windows「应用和功能」里）

Setup.exe 默认装到 %LOCALAPPDATA%\\Programs\\Game Loop Studio，不需要管理员权限；可选桌面快捷方式。
静默参数：/silent /dir=<目录> /noshortcuts /noregistry；卸载：uninstall.exe [/silent] [/purge]。
安装与卸载程序都用系统自带的 .NET Framework C# 编译器生成。"""
from importlib import metadata
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import tomllib
import zipfile
from pathlib import Path

from .launcher import NO_WINDOW,ROOT,csc,icon_bytes
from .packs import PUBLIC_TEMPLATES

APP = "Game Loop Studio"

QT_MODULES = ("QtCore","QtGui","QtWidgets","QtSvg")
QT_DLLS = ("Qt6Core.dll","Qt6Gui.dll","Qt6Widgets.dll","Qt6Svg.dll","pyside6.abi3.dll","concrt140.dll",
           "msvcp140.dll","msvcp140_1.dll","msvcp140_2.dll","msvcp140_codecvt_ids.dll","vcruntime140.dll","vcruntime140_1.dll")
QT_PLUGINS = {"platforms":("qwindows.dll","qoffscreen.dll","qminimal.dll"),"imageformats":("qgif.dll","qico.dll","qjpeg.dll","qsvg.dll","qwebp.dll","qtiff.dll"),
              "iconengines":("qsvgicon.dll",),"styles":("qmodernwindowsstyle.dll",)}
STDLIB_SKIP = {"site-packages","test","tests","idlelib","tkinter","turtledemo","ensurepip","__pycache__","lib2to3","pydoc_data"}
PACKAGES = ("yaml","_yaml","psutil","shiboken6","openpyxl","et_xmlfile")


def version():
    try:
        text = (ROOT/"pyproject.toml").read_text("utf-8")
        return re.search(r'^version\s*=\s*"([^"]+)"',text,re.M).group(1)
    except (OSError,AttributeError):
        return "0.0.0"


def _copytree(source, target, skip=()):
    shutil.copytree(source,target,ignore=shutil.ignore_patterns("__pycache__","*.pyc",*skip),dirs_exist_ok=True)


def copy_python(runtime):
    """The interpreter and standard library this build runs on, minus tests, IDLE and Tk."""
    base = Path(sys.base_prefix)
    runtime.mkdir(parents=True,exist_ok=True)
    tag = f"python{sys.version_info.major}{sys.version_info.minor}"
    for name in ("python.exe", "pythonw.exe", "python3.dll", tag + ".dll", "LICENSE.txt",
                 "vcruntime140.dll", "vcruntime140_1.dll"):
        shutil.copy2(base / name, runtime / name)
    # Keep the installation isolated even when invoked from a folder containing
    # Python modules, a pre-existing PYTHONPATH or a user's site-packages.
    (runtime / (tag + "._pth")).write_text(".\nDLLs\nLib\nLib/site-packages\n", encoding="ascii")
    dlls = base/"DLLs"
    if dlls.is_dir():
        (runtime / "DLLs").mkdir(exist_ok=True)
        for module in dlls.iterdir():
            if (module.suffix.lower() in {".dll", ".pyd"}
                    and not module.name.lower().startswith(("_test", "_ctypes_test", "tk", "tcl", "_tkinter"))):
                shutil.copy2(module, runtime / "DLLs" / module.name)
    lib = runtime/"Lib"
    lib.mkdir(exist_ok=True)
    for entry in os.scandir(base/"Lib"):
        if entry.name in STDLIB_SKIP or entry.name in {"sitecustomize.py", "usercustomize.py"}:
            continue
        if not entry.is_dir() and not entry.name.endswith(".py"):
            continue
        if entry.is_dir():
            _copytree(entry.path,lib/entry.name,("test","tests"))
        else:
            shutil.copy2(entry.path,lib/entry.name)


def copy_dependencies(site):
    """Only the parts of PySide6 the workbench uses; the full wheel is several hundred MB."""
    source = Path(sys.prefix)/"Lib"/"site-packages"
    site.mkdir(parents=True,exist_ok=True)
    for name in PACKAGES:
        path = source/name
        if not path.is_dir():
            raise ValueError(f"缺少 {name}，请按 requirements.txt 安装完整依赖")
        _copytree(path,site/name,("tests", "test", "*.log", ".env*"))
    qt = source/"PySide6"
    target = site/"PySide6"
    target.mkdir(exist_ok=True)
    for entry in os.scandir(qt):
        name = entry.name
        if entry.is_file() and (name.endswith(".py") or name in QT_DLLS or name=="qt.conf"
                                or any(name==m+".pyd" for m in QT_MODULES)):
            shutil.copy2(entry.path,target/name)
    if (qt/"support").is_dir():
        _copytree(qt/"support",target/"support")
    for folder,keep in QT_PLUGINS.items():
        src = qt/"plugins"/folder
        if not src.is_dir():
            continue
        (target/"plugins"/folder).mkdir(parents=True,exist_ok=True)
        for entry in os.scandir(src):
            if keep is None or entry.name in keep:
                shutil.copy2(entry.path,target/"plugins"/folder/entry.name)
    zh = qt/"translations"/"qtbase_zh_CN.qm"
    if zh.is_file():
        (target/"translations").mkdir(exist_ok=True)
        shutil.copy2(zh,target/"translations"/zh.name)


def copy_app(site):
    module = ROOT / "src" / "game_loop_studio"
    manifest = tomllib.loads((ROOT / "pyproject.toml").read_text("utf-8"))["tool"]["setuptools"]["package-data"]
    for pattern in ("*.py", *manifest["game_loop_studio"]):
        for path in module.glob(pattern):
            _copy_source(module, path, site / "game_loop_studio")
    # An installed build has no pyproject.toml and no package metadata: record its version next to the code, or
    # the update check would compare against "0" and always offer an update.
    (site/"game_loop_studio"/"VERSION").write_text(version()+"\n","utf-8")
    packs = ROOT / "workflow_packs"
    target = site / "workflow_packs"
    _copy_source(packs, packs / "__init__.py", target)
    allowed = {"local_demo", *PUBLIC_TEMPLATES}
    entries = manifest["workflow_packs"]
    missing = {f"{name}/workflow.yaml" for name in allowed} - set(entries)
    if missing:
        raise ValueError("发布清单缺少流程文件 " + ", ".join(sorted(missing)))
    for relative in entries:
        path = Path(relative)
        if path.is_absolute() or ".." in path.parts or not path.parts or path.parts[0] not in allowed:
            raise ValueError(f"流程文件不在公开清单内：{relative}")
        _copy_source(packs, packs / path, target)


def _copy_source(base, path, target):
    if path.resolve() != path.absolute() or not path.is_file():
        raise ValueError(f"源文件不存在或经过链接，已停止打包：{path}")
    dest = target / path.relative_to(base)
    dest.parent.mkdir(exist_ok=True, parents=True)
    shutil.copy2(path, dest)


def copy_notices(stage):
    for name in ("LICENSE", "THIRD_PARTY_NOTICES.md", "requirements.txt"):
        shutil.copy2(ROOT / name, stage / name)
    for notice in ("lgpl-3.0.txt", "gpl-3.0.txt", "Qt-Third-Party.txt"):
        _copy_source(ROOT, ROOT / "licenses" / notice, stage)
    for line in (ROOT / "requirements.txt").read_text("utf-8").splitlines():
        if not line.strip() or line.startswith("#"):
            continue
        package, pin = line.split("==")
        dist = metadata.distribution(package)
        if dist.version != pin:
            raise ValueError(f"{package} {dist.version} 与发布版本 {pin} 不符，请按 requirements.txt 安装")
        if package in {"PySide6-Essentials", "shiboken6"}:
            continue  # Covered by the shared LGPL and GPL texts.
        notices = [p for p in dist.files or [] if p.name.lower().startswith(("licence", "license", "copying"))]
        if not notices:
            raise ValueError(f"{package} 未找到许可证")
        for path in notices:
            shutil.copy2(dist.locate_file(path), stage / "licenses" / (package + "-" + path.name))


def _with_retry(action):
    """Allow transient Windows file sharing violations after scanning / execution."""
    for n in range(10):
        try:
            return action()
        except OSError as exc:
            if n == 9 or getattr(exc, "winerror", None) not in (32, 33):
                raise
            time.sleep(0.1 * (n + 1))


def verify_runtime(stage):
    """Run the actual bundled interpreter without access to the developer environment."""
    python = stage / "runtime" / "python.exe"
    command = [str(python), "-B", "-m", "game_loop_studio", "doctor"]
    check = _with_retry(lambda: subprocess.run(
        command, cwd=stage, capture_output=True, text=True, encoding="utf-8",
        errors="replace", timeout=100, creationflags=NO_WINDOW))
    if check.returncode:
        raise ValueError("安装包运行环境自检失败\n" + (check.stdout + check.stderr)[-1600:])
    return check.stdout.strip()


LAUNCHER_CS = r'''using System;
using System.Diagnostics;
using System.IO;
using System.Reflection;
using System.Text;
using System.Windows.Forms;

[assembly: AssemblyTitle("Game Loop Studio")]
[assembly: AssemblyProduct("Game Loop Studio")]
[assembly: AssemblyVersion("%VERSION%.0")]

static class Launcher
{
    [STAThread]
    static int Main(string[] args)
    {
        string root = AppDomain.CurrentDomain.BaseDirectory.TrimEnd('\\');
        string pythonw = Path.Combine(root, @"runtime\pythonw.exe");
        if (!File.Exists(pythonw))
        {
            MessageBox.Show("安装不完整：缺少运行环境 runtime。请重新运行安装程序修复。", "Game Loop Studio",
                MessageBoxButtons.OK, MessageBoxIcon.Error);
            return 1;
        }
        string data = Environment.GetEnvironmentVariable("GLS_DATA_DIR");
        if (string.IsNullOrEmpty(data))
            data = Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData), "Game Loop Studio", "data");
        Directory.CreateDirectory(data);
        ProcessStartInfo info = new ProcessStartInfo(pythonw, "-B -m game_loop_studio " + Join(args) + " gui");
        info.UseShellExecute = false;
        info.WorkingDirectory = data;
        info.RedirectStandardError = true;
        info.EnvironmentVariables["GLS_DATA_DIR"] = data;
        info.EnvironmentVariables.Remove("PYTHONHOME");
        info.EnvironmentVariables.Remove("PYTHONPATH");
        StringBuilder errors = new StringBuilder();
        Process app;
        try
        {
            app = Process.Start(info);
            app.ErrorDataReceived += delegate(object s, DataReceivedEventArgs e) { if (e.Data != null) lock (errors) errors.AppendLine(e.Data); };
            app.BeginErrorReadLine();
        }
        catch (Exception exc)
        {
            MessageBox.Show("无法启动 Game Loop Studio：" + exc.Message, "Game Loop Studio", MessageBoxButtons.OK, MessageBoxIcon.Error);
            return 1;
        }
        if (!app.WaitForExit(15000) || app.ExitCode == 0)
            return 0;
        string detail;
        lock (errors) detail = errors.ToString();
        if (detail.Length > 1200) detail = "…" + detail.Substring(detail.Length - 1200);
        MessageBox.Show("Game Loop Studio 没能启动（代码 " + app.ExitCode + "）。\n\n" + detail +
            "\n详细记录：" + Path.Combine(data, "gui.log") + "\n\n可以重新运行安装程序修复。", "Game Loop Studio",
            MessageBoxButtons.OK, MessageBoxIcon.Error);
        return 1;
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

SETUP_CS = r'''using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.Drawing;
using System.IO;
using System.IO.Compression;
using System.Reflection;
using System.Security.Cryptography;
using System.Text;
using System.Threading;
using System.Windows.Forms;
using Microsoft.Win32;

[assembly: AssemblyTitle("Game Loop Studio 安装程序")]
[assembly: AssemblyProduct("Game Loop Studio")]
[assembly: AssemblyVersion("%VERSION%.0")]

static class Setup
{
    public const string App = "Game Loop Studio";
    public const string Version = "%VERSION%";
    const string UninstallKey = @"Software\Microsoft\Windows\CurrentVersion\Uninstall\GameLoopStudio";

    [STAThread]
    static int Main(string[] args)
    {
        Application.EnableVisualStyles();
        bool silent = Has(args, "/silent");
        if (Has(args, "/uninstall") || Payload() == null)
        {
            try { return Uninstall(silent, Path.GetDirectoryName(Application.ExecutablePath), Has(args, "/purge")); }
            catch (Exception e)
            {
                if (!silent) MessageBox.Show("卸载没有完成：" + e.Message, App, MessageBoxButtons.OK, MessageBoxIcon.Error);
                Console.Error.WriteLine(e.Message); return 1;
            }
        }
        string requested = Arg(args, "/dir=");
        string dir = requested ?? DefaultDir();
        if (silent)
        {
            try { Install(dir, !Has(args, "/noshortcuts"), false, !Has(args, "/noregistry"), null); return 0; }
            catch (Exception e) { Console.Error.WriteLine(e.Message); return 1; }
        }
        string previous = null;
        if (requested == null)
        {
            using (RegistryKey key = Registry.CurrentUser.OpenSubKey(UninstallKey))
            {
                string location = key == null ? null : key.GetValue("InstallLocation") as string;
                if (!string.IsNullOrEmpty(location) && Directory.Exists(location)) dir = location;
            }
        }
        if (requested == null && InstallFiles.Legacy(dir))
        {
            previous = dir;
            dir = InstallFiles.UpgradeLocation(dir, Version);
        }
        Application.Run(new SetupForm(dir, previous));
        return 0;
    }

    static bool Has(string[] args, string flag)
    {
        foreach (string a in args) if (string.Equals(a, flag, StringComparison.OrdinalIgnoreCase)) return true;
        return false;
    }

    static string Arg(string[] args, string prefix)
    {
        foreach (string a in args) if (a.StartsWith(prefix, StringComparison.OrdinalIgnoreCase)) return a.Substring(prefix.Length).Trim('"');
        return null;
    }

    public static Stream Payload() { return Assembly.GetExecutingAssembly().GetManifestResourceStream("payload.zip"); }
    public static string LocalAppData() { return Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData); }
    public static string DefaultDir() { return Path.Combine(LocalAppData(), "Programs", App); }
    public static string DataDir() { return Path.Combine(LocalAppData(), App, "data"); }
    static string StartMenuLink() { return Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.Programs), App + ".lnk"); }
    static string DesktopLink() { return Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.DesktopDirectory), App + ".lnk"); }

    public static void Install(string dir, bool startMenu, bool desktop, bool registry, Action<int, string> progress)
    {
        dir = InstallFiles.Root(dir);
        int flags = (startMenu ? 1 : 0) | (desktop ? 2 : 0) | (registry ? 4 : 0);
        using (InstallFiles.Lock(dir))
        using (Stream stream = Payload())
        using (ZipArchive zip = new ZipArchive(stream, ZipArchiveMode.Read))
        {
            InstallFiles.Upgrade(dir, zip, flags, delegate { Register(dir, startMenu, desktop, registry); }, progress);
        }
        if (progress != null) progress(100, "安装完成");
    }

    static void Register(string dir, bool startMenu, bool desktop, bool registry)
    {
        string exe = Path.Combine(dir, App + ".exe");
        if (startMenu) Shortcut(StartMenuLink(), exe, dir);
        if (desktop) Shortcut(DesktopLink(), exe, dir);
        if (registry)
        {
            using (RegistryKey key = Registry.CurrentUser.CreateSubKey(UninstallKey))
            {
                key.SetValue("DisplayName", App);
                key.SetValue("DisplayVersion", Version);
                key.SetValue("Publisher", App);
                key.SetValue("InstallLocation", dir);
                key.SetValue("DisplayIcon", exe + ",0");
                key.SetValue("UninstallString", "\"" + Path.Combine(dir, "uninstall.exe") + "\"");
                key.SetValue("QuietUninstallString", "\"" + Path.Combine(dir, "uninstall.exe") + "\" /silent");
                key.SetValue("NoModify", 1, RegistryValueKind.DWord);
                key.SetValue("NoRepair", 1, RegistryValueKind.DWord);
            }
        }
    }

    static void Shortcut(string link, string target, string dir)
    {
        Type type = Type.GetTypeFromProgID("WScript.Shell");
        object shell = Activator.CreateInstance(type);
        object sc = type.InvokeMember("CreateShortcut", BindingFlags.InvokeMethod, null, shell, new object[] { link });
        Type st = sc.GetType();
        st.InvokeMember("TargetPath", BindingFlags.SetProperty, null, sc, new object[] { target });
        st.InvokeMember("WorkingDirectory", BindingFlags.SetProperty, null, sc, new object[] { dir });
        st.InvokeMember("IconLocation", BindingFlags.SetProperty, null, sc, new object[] { target + ",0" });
        st.InvokeMember("Description", BindingFlags.SetProperty, null, sc, new object[] { "Game Loop Studio 游戏开发工作台" });
        st.InvokeMember("Save", BindingFlags.InvokeMethod, null, sc, null);
    }

    static int Uninstall(bool silent, string dir, bool purge)
    {
        dir = InstallFiles.Root(dir);
        using (InstallFiles.Lock(dir))
        {
        InstallFiles.Inventory files = InstallFiles.Read(dir);
        if (!silent)
        {
            if (MessageBox.Show("卸载 Game Loop Studio？\n\n项目、任务和账号登录等工作数据保存在\n" + DataDir() +
                "\n默认保留，重新安装后可以继续使用。", "卸载 " + App, MessageBoxButtons.YesNo, MessageBoxIcon.Question) != DialogResult.Yes)
                return 1;
            purge = MessageBox.Show("同时删除工作数据吗？\n\n包括项目、任务、汇报和工人账号登录文件夹。这一步无法撤销。", "删除工作数据？",
                MessageBoxButtons.YesNo, MessageBoxIcon.Warning, MessageBoxDefaultButton.Button2) == DialogResult.Yes;
        }
        InstallFiles.Remove(dir, files);
        if ((files.Flags & 1) != 0) RemoveLink(StartMenuLink(), dir);
        if ((files.Flags & 2) != 0) RemoveLink(DesktopLink(), dir);
        // Start-with-Windows entry the workbench may have added for this copy.
        const string runKey = @"Software\Microsoft\Windows\CurrentVersion\Run";
        string startup = null;
        try
        {
            using (RegistryKey run = Registry.CurrentUser.OpenSubKey(runKey))
                startup = run == null ? null : run.GetValue(App) as string;
        }
        catch (System.Security.SecurityException) { Console.Error.WriteLine("无法读取可选的登录启动项。"); }
        catch (UnauthorizedAccessException) { Console.Error.WriteLine("无法读取可选的登录启动项。"); }
        string launcher = "\"" + Path.Combine(dir, "Game Loop Studio.exe") + "\"";
        if (startup != null && (string.Equals(startup, launcher, StringComparison.OrdinalIgnoreCase) ||
                                 startup.StartsWith(launcher + " ", StringComparison.OrdinalIgnoreCase)))
        {
            using (RegistryKey run = Registry.CurrentUser.OpenSubKey(runKey, true))
                if (run != null && string.Equals(run.GetValue(App) as string, startup, StringComparison.Ordinal))
                    run.DeleteValue(App, false);
        }
        if ((files.Flags & 4) != 0)
        {
            string location;
            using (RegistryKey key = Registry.CurrentUser.OpenSubKey(UninstallKey))
                location = key == null ? null : key.GetValue("InstallLocation") as string;
            if (string.Equals(dir, location, StringComparison.OrdinalIgnoreCase))
                Registry.CurrentUser.DeleteSubKeyTree(UninstallKey, false);
        }
        if (purge && Directory.Exists(DataDir())) InstallFiles.PurgeData(DataDir());
        }
        if (!silent) MessageBox.Show("Game Loop Studio 已卸载。" + (purge ? "" : "\n工作数据仍保留在 " + DataDir()), App,
            MessageBoxButtons.OK, MessageBoxIcon.Information);
        return 0;
    }

    static void RemoveLink(string link, string dir)
    {
        if (!File.Exists(link)) return;
        Type type = Type.GetTypeFromProgID("WScript.Shell");
        object shell = Activator.CreateInstance(type);
        object sc = type.InvokeMember("CreateShortcut", BindingFlags.InvokeMethod, null, shell, new object[] { link });
        string target = sc.GetType().InvokeMember("TargetPath", BindingFlags.GetProperty, null, sc, null) as string;
        if (string.Equals(target, Path.Combine(dir, App + ".exe"), StringComparison.OrdinalIgnoreCase))
            File.Delete(link);
    }
}

class SetupForm : Form
{
    static readonly Color Paper = Color.FromArgb(0xF7, 0xF5, 0xEF), Ink = Color.FromArgb(0x2A, 0x28, 0x24);
    static readonly Color Muted = Color.FromArgb(0x8A, 0x84, 0x78), Clay = Color.FromArgb(0xC9, 0x64, 0x42);
    TextBox path; CheckBox desktop, launch; ProgressBar bar; Label status; Button go, cancel, browse;
    bool finished, installing;

    protected override void OnFormClosing(FormClosingEventArgs e)
    {
        // Closing mid-copy would leave files without shortcuts or an Apps entry.
        if (installing && e.CloseReason == CloseReason.UserClosing)
        {
            e.Cancel = true;
            status.Text = "正在安装，请稍候；完成前不能关闭窗口。";
            return;
        }
        base.OnFormClosing(e);
    }

    public SetupForm(string dir, string previous)
    {
        Text = "安装 Game Loop Studio";
        ClientSize = new Size(620, 430);
        FormBorderStyle = FormBorderStyle.FixedDialog;
        MaximizeBox = false;
        StartPosition = FormStartPosition.CenterScreen;
        BackColor = Paper;
        Font = new Font("Microsoft YaHei UI", 9.5f);
        try { Icon = Icon.ExtractAssociatedIcon(Application.ExecutablePath); } catch (Exception) { }
        Panel band = new Panel(); band.BackColor = Clay; band.SetBounds(0, 0, 6, 430); Controls.Add(band);
        Label title = new Label(); title.Text = "Game Loop Studio"; title.Font = new Font("Microsoft YaHei UI", 18f, FontStyle.Bold);
        title.ForeColor = Ink; title.AutoSize = true; title.Location = new Point(34, 26); Controls.Add(title);
        Label body = new Label();
        body.Text = "游戏开发工作台：多名 AI 工人串联完成「制作 → 检查 → 返修 → 验收」，需要你拍板时集中处理。\n" +
                    "安装包已包含运行环境，无需另装 Python。安装后首次打开会有向导，带你检查环境并接入模型工人。";
        body.ForeColor = Muted; body.SetBounds(36, 76, 560, 66); Controls.Add(body);
        Label where = new Label(); where.Text = "安装位置"; where.ForeColor = Ink; where.SetBounds(36, 150, 200, 22); Controls.Add(where);
        path = new TextBox(); path.Text = dir; path.SetBounds(36, 174, 460, 26); Controls.Add(path);
        browse = Flat("浏览…", false); browse.SetBounds(506, 172, 80, 30); browse.Click += Browse; Controls.Add(browse);
        Label data = new Label();
        data.Text = (previous == null ? "工作数据保存在 " + Setup.DataDir() + "\n与程序分开存放，升级或卸载时默认保留。"
            : "已为新版选择独立位置，旧版保留在 " + previous + "\n继续使用原工作数据 " + Setup.DataDir());
        data.ForeColor = Muted; data.SetBounds(36, 208, 560, 42); Controls.Add(data);
        desktop = new CheckBox(); desktop.Text = "在桌面创建快捷方式（开始菜单始终会创建）"; desktop.Checked = true;
        desktop.SetBounds(36, 256, 520, 24); desktop.ForeColor = Ink; Controls.Add(desktop);
        bar = new ProgressBar(); bar.SetBounds(36, 298, 550, 10); bar.Visible = false; Controls.Add(bar);
        status = new Label(); status.ForeColor = Muted; status.SetBounds(36, 314, 550, 44); Controls.Add(status);
        launch = new CheckBox(); launch.Text = "现在打开 Game Loop Studio"; launch.Checked = true; launch.Visible = false;
        launch.SetBounds(36, 372, 300, 24); launch.ForeColor = Ink; Controls.Add(launch);
        cancel = Flat("取消", false); cancel.SetBounds(396, 376, 90, 34); cancel.Click += delegate { Close(); }; Controls.Add(cancel);
        go = Flat("安装", true); go.SetBounds(496, 376, 90, 34); go.Click += Go; Controls.Add(go);
        AcceptButton = go;
    }

    Button Flat(string text, bool primary)
    {
        Button b = new Button(); b.Text = text; b.FlatStyle = FlatStyle.Flat;
        b.BackColor = primary ? Clay : Color.White; b.ForeColor = primary ? Color.White : Ink;
        b.FlatAppearance.BorderColor = primary ? Clay : Color.FromArgb(0xD7, 0xD0, 0xC2);
        b.Cursor = Cursors.Hand; return b;
    }

    void Browse(object sender, EventArgs e)
    {
        using (FolderBrowserDialog d = new FolderBrowserDialog())
        {
            d.Description = "选择安装位置（会在其中放入程序与运行环境）";
            if (d.ShowDialog(this) == DialogResult.OK) path.Text = Path.Combine(d.SelectedPath, Setup.App);
        }
    }

    void Go(object sender, EventArgs e)
    {
        if (finished)
        {
            if (launch.Checked)
                try { Process.Start(Path.Combine(path.Text, Setup.App + ".exe")); } catch (Exception) { }
            Close();
            return;
        }
        string dir = path.Text.Trim();
        go.Enabled = cancel.Enabled = browse.Enabled = path.Enabled = desktop.Enabled = false;
        bar.Visible = true;
        bool wantDesktop = desktop.Checked;
        installing = true;
        Thread worker = new Thread(delegate()
        {
            try
            {
                Setup.Install(dir, true, wantDesktop, true, delegate(int pct, string what)
                {
                    BeginInvoke((MethodInvoker)delegate { bar.Value = Math.Min(100, pct); status.Text = what; });
                });
                BeginInvoke((MethodInvoker)delegate
                {
                    installing = false;
                    finished = true;
                    status.Text = "安装完成。开始菜单" + (wantDesktop ? "和桌面" : "") + "已有 Game Loop Studio。卸载可在 Windows「设置 → 应用」中进行。";
                    launch.Visible = true; go.Text = "完成"; go.Enabled = true; cancel.Visible = false;
                });
            }
            catch (Exception exc)
            {
                BeginInvoke((MethodInvoker)delegate
                {
                    installing = false;
                    bar.Visible = false;
                    status.Text = "安装没有完成：" + exc.Message;
                    go.Enabled = cancel.Enabled = browse.Enabled = path.Enabled = desktop.Enabled = true;
                    go.Text = "重试";
                });
            }
        });
        // Shortcuts go through the WScript.Shell COM object, which wants a single-threaded apartment.
        worker.SetApartmentState(ApartmentState.STA);
        worker.IsBackground = false;
        worker.Start();
    }
}
''' + Path(__file__).with_name("install_files.cs").read_text("utf-8")


def compile_cs(source, target, icon, *, resources=(), refs=()):
    compiler = csc()
    if not compiler:
        raise ValueError("没有找到系统自带的 C# 编译器（.NET Framework 4）")
    work = target.parent/(target.stem+".build")
    work.mkdir(parents=True,exist_ok=True)
    cs = work/"main.cs"
    cs.write_text(source,"utf-8-sig")
    args = [str(compiler),"/nologo","/optimize","/target:winexe",f"/win32icon:{icon}",f"/out:{target}"]
    args += [f"/r:{r}" for r in refs]+[f"/resource:{path},{name}" for path,name in resources]+[str(cs)]
    result = subprocess.run(args,capture_output=True,text=True,encoding="utf-8",errors="replace",
                            creationflags=NO_WINDOW,timeout=600)
    shutil.rmtree(work,ignore_errors=True)
    if result.returncode or not target.is_file():
        raise ValueError("编译失败：\n"+(result.stdout+result.stderr).strip()[-3000:])
    return target


def zip_folder(folder, target, log=print):
    # Running the staged interpreter can generate bytecode with absolute build paths.
    # A later run regenerates that bytecode, invalidating the installer's ownership hash.
    files = sorted(p for p in folder.rglob("*") if p.is_file()
                   and "__pycache__" not in p.relative_to(folder).parts
                   and p.suffix.lower() not in {".pyc", ".pyo"})
    for path in files:
        if (path.is_symlink() or path.suffix.lower() in {".db", ".sqlite", ".sqlite3", ".log", ".pem", ".key"}
                or path.name.lower().startswith(".env") or not path.resolve().is_relative_to(folder.resolve())):
            raise ValueError(f"发现不能随程序分发的文件：{path.relative_to(folder)}")
    with zipfile.ZipFile(target,"w",zipfile.ZIP_DEFLATED,compresslevel=6) as archive:
        for n,path in enumerate(files,1):
            archive.write(path,path.relative_to(folder).as_posix())
            if n%2000==0:
                log(f"  已压缩 {n}/{len(files)} 个文件")
    return len(files)


def build(out=None, log=print, certified=True):
    """Build the installer and return its path. Every template with a certification sample must pass its replay
    first: a release never ships a template that does not run through."""
    if os.name!="nt":
        raise ValueError("安装包只能在 Windows 上生成")
    if not (ROOT/"src"/"game_loop_studio").is_dir():
        raise ValueError("请在源码仓库中生成安装包")
    if certified:
        from . import certify
        log("0/6 模板认证回放…")
        results = certify.certify_all(progress=log)
        log(certify.text(results))
        failed = [r["template"] for r in results if not r["passed"]]
        if failed:
            raise ValueError("这些模板没有通过认证回放，不能发布："+"、".join(failed))
    ver = version()
    output = Path(out or ROOT/"build"/"installer").resolve()
    output.mkdir(parents=True,exist_ok=True)
    target = output/f"{APP} Setup {ver}.exe"
    scratch = tempfile.TemporaryDirectory(prefix=".gls-build-",dir=output)
    try:
        work = Path(scratch.name)
        count = _build_payload(work,ver,log)
        _with_retry(lambda: (work/"setup.exe").replace(target))
    finally:
        try:
            _with_retry(scratch.cleanup)
        except OSError as error:
            log(f"临时构建目录仍被占用，可稍后清理 {scratch.name}（{error}）")
    log(f"完成：{target}（{target.stat().st_size/1024**2:.0f} MB，{count} 个文件）")
    return target


def _build_payload(work, ver, log):
    stage = work/APP
    stage.mkdir()
    icon = work/"app.ico"
    icon.write_bytes(icon_bytes())
    runtime = stage/"runtime"
    log("1/6 复制 Python 运行环境…")
    copy_python(runtime)
    site = runtime/"Lib"/"site-packages"
    log("2/6 复制界面与依赖库（只含用到的 Qt 模块）…")
    copy_dependencies(site)
    log("3/6 复制程序与流程包…")
    copy_app(site)
    copy_notices(stage)
    log("4/6 生成启动程序、命令行入口与卸载程序…")
    compile_cs(LAUNCHER_CS.replace("%VERSION%",ver),stage/f"{APP}.exe",icon)
    (stage/"game-loop-studio.cmd").write_text(
        "@echo off\r\nif not defined GLS_DATA_DIR set \"GLS_DATA_DIR=%LOCALAPPDATA%\\Game Loop Studio\\data\"\r\n"
        "\"%~dp0runtime\\python.exe\" -B -m game_loop_studio %*\r\n","utf-8",newline="")
    setup_source = SETUP_CS.replace("%VERSION%",ver)
    refs = ("System.IO.Compression.dll","System.Drawing.dll","System.Windows.Forms.dll")
    compile_cs(setup_source,stage/"uninstall.exe",icon,refs=refs)
    (stage / "Check-Installation.cmd").write_text(
        '@echo off\r\ncall "%~dp0game-loop-studio.cmd" doctor\r\nset "rc=%errorlevel%"\r\npause\r\nexit /b %rc%\r\n',
        encoding="ascii", newline="")
    log(verify_runtime(stage))
    log("5/6 打包压缩…")
    payload = work/"payload.zip"
    count = zip_folder(stage,payload,log)
    log("6/6 生成安装程序…")
    compile_cs(setup_source,work/"setup.exe",icon,resources=((payload,"payload.zip"),),refs=refs)
    return count

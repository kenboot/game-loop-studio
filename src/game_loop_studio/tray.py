"""在后台安静运行：系统托盘图标、关窗时的去留、只开一个工作台、开机自启动。

托盘图标一直在：悬停看当前任务组的派单状态，右键可以暂停 / 继续派单、打开工作台或安全退出。
有事要你处理时图标带一个提醒点；窗口收起时，任务书规划完成、后台意外停止等消息改用系统通知。"""
import os
import sys
import time
from pathlib import Path

from PySide6.QtCore import QPointF,Qt
from PySide6.QtGui import QColor,QIcon,QPainter,QPixmap
from PySide6.QtWidgets import QCheckBox,QMenu,QMessageBox,QSystemTrayIcon

from . import theme
from .store import get_setting, set_setting as put

APP = "Game Loop Studio"
RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
CLOSE_MODES = (("ask","每次询问"),("tray","收到系统托盘，后台继续派单"),("stop","退出：停止新派单，等运行中的任务结束"))


def setting(db, key, default=None):
    return get_setting(db,key,default)


# ---- one workbench per data folder ----

class Instance:
    """Holds a lock on <data>/gui.lock while the workbench runs; a second launch asks this one to show itself."""

    def __init__(self, home):
        self.home = Path(home)
        self.signal = self.home/"gui.show"
        self.handle = None
        self.seen = self.stamp()

    def claim(self):
        self.home.mkdir(parents=True,exist_ok=True)
        handle = open(self.home/"gui.lock","a+")
        try:
            handle.seek(0)
            if os.name=="nt":
                import msvcrt
                msvcrt.locking(handle.fileno(),msvcrt.LK_NBLCK,1)
            else:
                import fcntl
                fcntl.flock(handle.fileno(),fcntl.LOCK_EX|fcntl.LOCK_NB)
        except OSError:
            handle.close()
            return False
        self.handle = handle
        return True

    def wake_other(self, restart=False):
        """Ask the running window to show itself, or (restart) to restart on the newer code."""
        self.signal.write_text(("restart " if restart else "")+str(time.time()),"utf-8")

    def restart_asked(self):
        try:
            return self.signal.read_text("utf-8").startswith("restart")
        except OSError:
            return False

    def release(self):
        """Let go of the lock so a restarted window can take it."""
        if self.handle is not None:
            self.handle.close()
            self.handle = None

    def stamp(self):
        try:
            return self.signal.stat().st_mtime_ns
        except OSError:
            return None

    def woken(self):
        now = self.stamp()
        if now==self.seen:
            return False
        self.seen = now
        return now is not None


# ---- start with Windows ----

def _read_run():
    import winreg
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER,RUN_KEY) as key:
            return winreg.QueryValueEx(key,APP)[0]
    except OSError:
        return None


def _write_run(command):
    import winreg
    with winreg.CreateKey(winreg.HKEY_CURRENT_USER,RUN_KEY) as key:
        if command is None:
            try:
                winreg.DeleteValue(key,APP)
            except FileNotFoundError:
                pass
        else:
            winreg.SetValueEx(key,APP,0,winreg.REG_SZ,command)


def launcher_path():
    """The Game Loop Studio.exe that opens this copy: next to runtime\\ when installed, else in the repository root."""
    from .launcher import EXE_NAME,ROOT,installed
    if installed():
        return Path(sys.executable).resolve().parent.parent/EXE_NAME
    target = ROOT/EXE_NAME
    return target if target.is_file() else None


def autostart_command(home):
    exe = launcher_path()
    if exe is None:
        raise ValueError("还没有启动程序：先在「设置 → 应用 → 启动程序」生成 Game Loop Studio.exe，再开启开机自启动")
    return f'"{exe}" --data-dir "{Path(home).resolve()}" --hidden'


def autostart_supported():
    return sys.platform=="win32"


def resume_on_login(db):
    return setting(db,"resume_on_login","1")=="1"


def autostart_state(home):
    """(on, note): on when Windows starts this copy at sign-in; note explains a mismatch."""
    if not autostart_supported():
        return False,"只在 Windows 上可用"
    current = _read_run()
    if not current:
        return False,"登录 Windows 后不会自动打开"
    try:
        mine = autostart_command(home)
    except ValueError:
        mine = None
    if current==mine:
        return True,"登录 Windows 后打开这份工作台。是否恢复派单由下方设置决定。"
    return True,f"已开启，但指向另一份副本：{current}。重新勾选可改为这一份"


def set_autostart(home, on):
    if not autostart_supported():
        raise ValueError("开机自启动只在 Windows 上可用")
    _write_run(autostart_command(home) if on else None)
    return "已开启开机自启动：登录 Windows 后收在托盘运行" if on else "已关闭开机自启动"


# ---- the tray icon ----

def badge(base, color):
    """The app icon with a small reminder dot in its corner."""
    size = 64
    pix = QPixmap(size,size)
    pix.fill(Qt.GlobalColor.transparent)
    painter = QPainter(pix)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    painter.drawPixmap(0,0,base.pixmap(size,size))
    if color:
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor("white"))
        painter.drawEllipse(QPointF(size-15,size-15),15,15)
        painter.setBrush(QColor(color))
        painter.drawEllipse(QPointF(size-15,size-15),11,11)
    painter.end()
    return QIcon(pix)


class Tray:
    """Everything the workbench does from the notification area."""

    def __init__(self, window):
        self.w = window
        self.icon = None
        self.state = None
        self.click_action = None
        self.hint_shown = setting(window.db,"tray_hint_shown")=="1"
        if not QSystemTrayIcon.isSystemTrayAvailable():
            return
        self.icon = QSystemTrayIcon(window)
        menu = QMenu(window)
        self.status_action = menu.addAction("")
        self.status_action.setEnabled(False)
        menu.addSeparator()
        menu.addAction("打开工作台",window.restore_window)
        self.toggle_action = menu.addAction("暂停派单",lambda:window.do(window.toggle)())
        self.retry_action = menu.addAction("重试恢复已开启组派单",lambda:window.do(window.resume_enabled_groups)())
        self.retry_action.setVisible(False)
        self.batch_action = menu.addAction("集中处理待办",self.open_batch)
        menu.addSeparator()
        self.keep_action = menu.addAction("关闭窗口时收到托盘",self.toggle_keep)
        self.keep_action.setCheckable(True)
        menu.addAction("安全停止并退出",window.quit_from_tray)
        self.menu = menu
        menu.aboutToShow.connect(self.sync_menu)
        self.icon.setContextMenu(menu)
        self.icon.messageClicked.connect(window.open_tray_call)
        self.icon.activated.connect(self.activated)
        self.retheme()
        self.icon.setToolTip(APP)
        self.icon.show()

    @property
    def available(self):
        return self.icon is not None

    def activated(self, reason):
        if reason in (QSystemTrayIcon.ActivationReason.Trigger,QSystemTrayIcon.ActivationReason.DoubleClick):
            self.w.restore_window()

    def open_batch(self):
        self.w.restore_window()
        self.w.do(self.w.start_batch)()

    def toggle_keep(self):
        mode = "tray" if self.keep_action.isChecked() else "stop"
        self.w.set_close_mode(mode)

    def sync_menu(self):
        self.keep_action.setChecked(self.w.close_mode.currentData()=="tray")

    def show_retry(self,visible):
        if self.icon is not None:
            self.retry_action.setVisible(visible)
            self.retry_action.setStatusTip(self.w.resume_error)

    def retheme(self):
        if self.icon is None:
            return
        attention = bool(self.state and self.state.get("attention"))
        self.icon.setIcon(badge(self.w.windowIcon(),theme.T["warn"] if attention else None))

    def update(self, *, title, label, button, running, candidates, attention):
        """Called whenever the board refreshes; only touches the icon when something it shows changed."""
        state = dict(title=title,label=label,button=button,running=running,candidates=candidates,attention=attention)
        if self.icon is None or state==self.state:
            return
        changed_attention = bool(attention)!=bool(self.state and self.state.get("attention"))
        self.state = state
        lines = [APP,f"{title}：{label}",f"执行中 {running} 项 · 候选 {candidates} 项"]
        if attention:
            lines.append(f"待你处理 {attention} 项")
        self.icon.setToolTip("\n".join(lines)[:127])
        self.status_action.setText(f"{title} · {label}")
        self.toggle_action.setText(button)
        self.toggle_action.setEnabled(button!="正在启动…")
        self.batch_action.setText(f"集中处理待办（{attention} 项）" if attention else "集中处理待办")
        self.batch_action.setEnabled(bool(attention))
        if changed_attention:
            self.retheme()

    def message(self, title, text, warn=False, *, action=None):
        """A system notification, only while the window is out of sight (otherwise the in-window toast says it)."""
        if self.icon is None or self.w.isVisible() and not self.w.isMinimized():
            return False
        kind = QSystemTrayIcon.MessageIcon.Warning if warn else QSystemTrayIcon.MessageIcon.Information
        # Qt only signals that a notification was clicked. Keep the latest visible notification's action.
        self.click_action = action
        self.icon.showMessage(title,text,kind,8000)
        return True

    def first_hide(self):
        if self.hint_shown or self.icon is None:
            return
        self.hint_shown = True
        put(self.w.db,"tray_hint_shown","1")
        self.message("工作台收到托盘了","有事要你处理时会在这里通知。单击图标打开，右键可以查看派单状态或退出。")


def ask_close(window):
    """First close: tray or quit, optionally remembered. Returns 'tray', 'stop' or None (cancelled)."""
    box = QMessageBox(window)
    box.setWindowTitle("关闭工作台")
    box.setIcon(QMessageBox.Icon.Question)
    box.setText("关闭窗口后，要让工作台在后台继续运行吗？")
    box.setInformativeText("收到托盘：窗口隐藏，已开启的任务组继续派单，需要你处理时弹出通知。\n"
                           "退出：停止新的派单，正在运行的任务做完后后台自动退出。")
    keep = box.addButton("收到托盘",QMessageBox.ButtonRole.AcceptRole)
    leave = box.addButton("退出工作台",QMessageBox.ButtonRole.DestructiveRole)
    box.addButton("取消",QMessageBox.ButtonRole.RejectRole)
    box.setDefaultButton(keep)
    remember = QCheckBox("记住我的选择（可在 设置 → 应用 → 运行行为 修改）")
    remember.setChecked(True)
    box.setCheckBox(remember)
    box.exec()
    choice = {keep:"tray",leave:"stop"}.get(box.clickedButton())
    if choice and remember.isChecked():
        window.set_close_mode(choice)
    return choice

import html
import json
import sqlite3
import os
import sys
import time
import psutil
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path

from PySide6.QtCore import QProcess,QTimer,QUrl,Qt
from PySide6.QtGui import QDesktopServices,QFont,QFontDatabase,QIcon,QPixmap
from PySide6.QtWidgets import (QPushButton,QApplication,QCheckBox,QComboBox,QDialog,QDialogButtonBox,QFileDialog,
    QFormLayout,QFrame,QHBoxLayout,QInputDialog,QLabel,QLineEdit,QMainWindow,QMenu,QMessageBox,
    QPlainTextEdit,QSizePolicy,QSplitter,QTabWidget,QTextBrowser,QToolButton,QVBoxLayout,QWidget)

from . import brief_ui,briefs,cleanup_ui,flows,group_settings_ui,insights,item_control,motion,packs,projects,reporting,schema,store,survey_ui,theme
from .launcher import windowless_python
from .nav import NavBar,expert_mode
from .theme import T,icon,logo_image,pixmap
from .store import daemon_online as online, exclusive, set_setting as put
from .designer import Designer
from .health import checks,group_light,light,preflight,read_checks,save_checks
from .group_policy import prompt_context
from .diagnosis import (DECISION_REASONS,coverage,human_call,integration_gaps,needs_action,open_decisions,project_actions,
    stage_candidates)
from .usage import byte_size,daily_usage,elapsed
from .dependencies import prerequisite_states
from .scheduler import project_queue,worker_roster
from .assignments import assignment_text,availability,capacity_text,cooldown_reason,is_review,review_order,review_rank
from .widgets import STATUS,bar,button,evidence_dialog,fill,heading,light_icon,note_dialog,selected,table,tint
from .worker_ui import edit_worker,edit_profile,new_worker
from .model_profiles import LEVELS,latest_receipt
from .workflow import entry,stages,validate

EMPTY_BOARD = "还没有工作项\n粘贴需求或导入任务，确认任务书后即可开始派单"


def dispatch_status(paused,alive,starting,idle=False,*,draining=False,needs_human=False):
    """Header, primary action and explanation for the actual dispatch state.

    `idle`: the group has nothing queued, running or waiting. Dispatch is still on (new work starts by itself), but
    "派单中" would read as work under way; an idle dispatcher only polls the local database and calls no model."""
    if starting and not alive:
        return "后台正在启动","正在启动…","正在等待后台调度就绪"
    if alive and draining:
        return ("更新中 · 等待回件","开始派单" if paused else "暂停派单",
                "运行中的工单继续回件，回件后换新版调度并恢复已开启的任务组")
    if paused:
        return "本组已暂停","开始派单","本组自动派单已暂停" + ("，后台调度在线" if alive else "，点击「开始派单」会启动后台")
    if not alive:
        return "后台调度已停止","启动调度","后台调度已停止，点击「启动调度」可恢复已开启任务组的派单"
    if idle and needs_human:
        return "调度在线 · 待你处理","暂停派单","本组正在等你处理待办，处理后自动继续派单"
    if idle:
        return "调度在线 · 本组无待派工作","暂停派单","当前没有可派工作，没有在调用模型；新工作项到来时自动开始派单"
    return "调度在线 · 派单中","暂停派单","本组自动派单已开启"

SHORT_STATUS = (("待你处理","待你处理"),("启动","启动中"),("暂停","已暂停"),("停止","已停止"),("无待派","无待派"),("派单中","派单中"))


def short_status(text):
    return next((short for word,short in SHORT_STATUS if word in text),text[:4])


def app_pixmap(size=64):
    pix = QPixmap.fromImage(logo_image(size*2))
    pix.setDevicePixelRatio(2)
    return pix


def app_icon():
    return QIcon(app_pixmap())


class MetricCard(QFrame):
    """A headline number; clicking it opens the matching view of the board."""

    def __init__(self, label, icon_name, tone, on_click):
        super().__init__()
        self.setObjectName("metric")
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.on_click = on_click
        line = QHBoxLayout(self)
        line.setContentsMargins(14,10,16,10)
        line.setSpacing(12)
        self.icon_name,self.tone = icon_name,tone
        self.badge = QLabel()
        self.badge.setFixedSize(36,36)
        self.badge.setAlignment(Qt.AlignmentFlag.AlignCenter)
        line.addWidget(self.badge)
        caption = QLabel(label)
        caption.setObjectName("metricLabel")
        line.addWidget(caption)
        line.addStretch()
        self.dot = motion.StatusDot(T[tone],16)
        self.dot.hide()
        line.addWidget(self.dot)
        self.value = motion.CountLabel("0")
        self.value.setObjectName("number")
        line.addWidget(self.value)
        self.setAccessibleName(label)
        self.setToolTip("点击查看"+label)
        self.retheme()

    def retheme(self):
        self.badge.setPixmap(pixmap(self.icon_name,T[self.tone],20,2.0))
        self.badge.setStyleSheet(f"background:{T[self.tone+'_s']};border-radius:10px")
        self.dot.set_state(T[self.tone],self.dot._live,1600)

    def mouseReleaseEvent(self, event):
        if event.button()==Qt.MouseButton.LeftButton and self.rect().contains(event.position().toPoint()):
            self.on_click()
        super().mouseReleaseEvent(event)


def clock_text(stamp):
    return datetime.fromtimestamp(stamp).strftime("%m-%d %H:%M:%S") if stamp else "—"


class Window(QMainWindow):
    def __init__(self,home):
        super().__init__()
        self.home,self.db = Path(home),schema.init(home)
        os.environ["GLS_ACTIVE_HOME"] = str(self.home.resolve())  # adapter lookups use this data folder
        from . import adapters
        adapters.load(self.home,refresh=True)
        if not self.db.execute("SELECT 1 FROM projects").fetchone():
            packs.demo(self.db,self.home)
        self.pid = None
        self.notice_until = 0
        self.starting = 0
        self.starting_project = None
        self.resume_error = ""
        self.watermark = -1
        self.execution_watermark = None
        self.standalone_calls = ()
        self.closing = False
        self.ticking = False
        self.last_clock_second = 0
        self.queue_refresh_due = 0
        self.last_dispatch_state = None
        self.live_rows = {}
        self.net_sample = None
        self.health_result = None
        self.health_future = None
        self.health_pool = ThreadPoolExecutor(max_workers=1)
        self.attachments,self.decision_attachments = [],[]
        self.setWindowTitle("Game Loop Studio · 游戏开发工作台")
        self.resize(1280,820)
        self.setMinimumSize(860,600)
        self.setWindowIcon(app_icon())
        saved = self.db.execute("SELECT value FROM settings WHERE key='ui_theme'").fetchone()
        theme.set_theme(saved[0] if saved else theme.DEFAULT)
        app = QApplication.instance()
        if app:
            theme.apply(app)
        self.setWindowIcon(app_icon())
        self.force_close = False
        self.restarting = False
        self.quit_on_close = False      # set by launch(): the app keeps running while only the tray icon is left
        self.instance = None
        self.was_alive = None
        self.launched_daemon = False
        self.daemon_restarts = []
        from .tray import Tray
        self.tray_ui = Tray(self)
        self.tray = self.tray_ui.icon
        self.setAcceptDrops(True)        # drop .md / .txt / .json … files anywhere to import them as briefs
        chrome_row = self.db.execute("SELECT value FROM settings WHERE key='window_chrome'").fetchone()
        self.chrome_mode = chrome_row[0] if chrome_row else "custom"
        motion_row = self.db.execute("SELECT value FROM settings WHERE key='ui_motion'").fetchone()
        motion.set_enabled(not motion_row or motion_row[0]!="0")
        root = QWidget()
        root.setObjectName("root")
        self.setCentralWidget(root)
        outer = QHBoxLayout(root)
        outer.setContentsMargins(0,0,0,0)
        outer.setSpacing(0)
        content = QWidget()
        content.setObjectName("content")
        outer.addWidget(content,1)
        column = QVBoxLayout(content)
        column.setContentsMargins(0,0,0,0)
        column.setSpacing(0)
        # Top bar: project selectors and status on the left, window buttons in the corner. Its empty space is the
        # title bar of the window when the custom frame is on.
        self.topbar = QWidget()
        self.topbar.setObjectName("topbar")
        top = QHBoxLayout(self.topbar)
        top.setContentsMargins(22,0,0,0)
        top.setSpacing(0)
        self.topbar_left = QWidget()
        top.addWidget(self.topbar_left,1)
        self.window_slot = QVBoxLayout()
        self.window_slot.setContentsMargins(10,0,0,0)
        top.addLayout(self.window_slot)
        column.addWidget(self.topbar)
        body = QWidget()
        column.addWidget(body,1)
        shell = QVBoxLayout(body)
        shell.setContentsMargins(22,4,22,8)
        shell.setSpacing(12)
        # Two levels: the project (e.g. a game) and its task group (one flow + one task board).
        self.umbrella = QComboBox()
        self.umbrella.setMinimumWidth(150)
        self.umbrella.setAccessibleName("当前项目")
        self.umbrella.setToolTip("项目：一款游戏或一部作品，下面可以有多个任务组")
        self.project = QComboBox()
        self.project.setMinimumWidth(208)
        self.project.setAccessibleName("当前任务组")
        self.project.setToolTip("任务组：项目里的一批工作，有自己的流程、任务板和派单开关")
        # Shown only when the current group is finished (归档) or already archived (取消归档).
        self.archive_button = button("归档",self.do(self.toggle_archive))
        self.archive_button.setObjectName("chip")
        self.archive_button.hide()
        self.run_button = button("开始派单",self.do(self.toggle),True)
        self.run_button.setMinimumWidth(96)
        self.daemon_label = QLabel()
        self.daemon_label.setObjectName("statusText")
        self.daemon_dot = motion.StatusDot()
        status = QFrame()
        status.setObjectName("statusChip")
        chip = QHBoxLayout(status)
        chip.setContentsMargins(7,3,13,3)
        chip.setSpacing(3)
        chip.addWidget(self.daemon_dot)
        chip.addWidget(self.daemon_label)
        self.lamps = {}
        for category in ("本地","网络","订阅"):
            lamp = button(category,lambda:self.tabs.setCurrentIndex(4))
            lamp.setObjectName("chip")
            lamp.setCursor(Qt.CursorShape.PointingHandCursor)
            lamp.setIcon(light_icon("gray"))
            lamp.setToolTip(category+" · 尚无检测结果")
            self.lamps[category] = lamp
        self.project_menu=QToolButton()
        self.project_menu.setText("管理")
        self.project_menu.setToolTip("新建项目或任务组、调整归属、导入流程包和任务")
        self.project_menu.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
        menu=QMenu(self.project_menu)
        for label,action in ((x if x else (None,None)) for x in (("新建任务组…",self.new_group),("从模板新建任务组…",self.create_from_template),
                             ("新建项目…",self.create_project),None,
                             ("任务组设定（交付方式、完成标准、规则）…",lambda:group_settings_ui.edit(self)),
                             ("重命名当前任务组…",self.rename_group),("把当前任务组移到其他项目…",self.move_group),
                             ("删除当前任务组…",self.delete_group),("重命名当前项目…",self.rename_project),None,
                             ("归档当前任务组…",self.toggle_archive),
                             ("导入流程包为任务组…",self.import_flow),("新建任务书（粘贴）…",lambda:brief_ui.new_brief(self)),
                             ("导入任务书文件（md / txt / json / yaml / csv）…",self.import_json),("任务书写法与示例",self.import_guide),None,
                             ("交付报告…",lambda:self.open_handoff(self.pid)),("清理磁盘空间…",lambda:cleanup_ui.run(self)),None,
                             ("首次使用向导…",self.open_setup),("使用指南（F1）",self.open_guide))):
            if not label:
                menu.addSeparator()
                continue
            added = menu.addAction(label,self.do(action))
            if action==self.toggle_archive:
                self.archive_action = added
                self.show_archived_action = menu.addAction("显示已归档的任务组")
                self.show_archived_action.setCheckable(True)
                shown = self.db.execute("SELECT value FROM settings WHERE key='show_archived_groups'").fetchone()
                self.show_archived_action.setChecked(bool(shown) and shown[0]=="1")
                self.show_archived_action.toggled.connect(self.set_show_archived)
        menu.aboutToShow.connect(self.update_archive_controls)
        self.project_menu.setMenu(menu)
        project_label = QLabel("项目")
        project_label.setObjectName("muted")
        group_label = QLabel("任务组")
        group_label.setObjectName("muted")
        crumb = QLabel("›")
        crumb.setObjectName("muted")
        self.topbar_labels = (project_label,group_label)
        self.status_chip = status
        self.daemon_text = ""
        for lamp in self.lamps.values():
            lamp.setProperty("label",lamp.text())
        left = bar(project_label,self.umbrella,crumb,group_label,self.project,self.archive_button,self.project_menu,None,
                   *self.lamps.values(),status,self.run_button)
        left.setContentsMargins(0,12,0,6)
        left.setSpacing(8)
        self.topbar_left.setLayout(left)
        self.metrics = {}
        self.metric_cards = {}
        metric_row = QHBoxLayout()
        metric_row.setContentsMargins(0,0,0,0)
        metric_row.setSpacing(12)
        for key,label,icon_name,tone in (("queued","候选队列","board","info"),("running","本组运行中","health","accent"),
                                         ("decision","需你决定","bell","warn"),("done","已完成","check","ok")):
            card = MetricCard(label,icon_name,tone if tone!="accent" else "ok",lambda k=key:self.show_state(k))
            metric_row.addWidget(card)
            self.metric_cards[key] = card
            self.metrics[key] = card.value
        self.metric_bar=QWidget()
        self.metric_bar.setLayout(metric_row)
        shell.addWidget(self.metric_bar)
        self.tabs = QTabWidget()
        self.tabs.setObjectName("pages")
        self.tabs.setDocumentMode(True)
        self.tabs.tabBar().hide()
        shell.addWidget(self.tabs,1)
        self.task_page()
        self.decision_page()
        self.designer = Designer(self.db,self.error)
        self.tabs.addTab(self.designer,"流程编排")
        self.workers_page()
        self.health_page()
        self.settings_page()
        self.nav = NavBar(self.tabs,app_pixmap(30))
        outer.insertWidget(0,self.nav)
        self.nav.show_expert(expert_mode(self.db))
        # The global assistant: first thing in the sidebar, slides in from the right.
        from .assistant_ui import AssistantPanel
        self.assistant = AssistantPanel(self)
        outer.addWidget(self.assistant)
        self.assistant_button = QPushButton("  问 Loop 助手")
        self.assistant_button.setIcon(icon("spark",T["on_accent"],18))
        self.assistant_button.setObjectName("assistantButton")
        self.assistant_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.assistant_button.setToolTip("全局助手：帮你排查卡住的流程、解读决定、检查配置（Ctrl+K）")
        self.assistant_button.clicked.connect(self.assistant.toggle)
        self.nav.layout().insertWidget(1,self.assistant_button)
        self.nav.layout().insertSpacing(2,8)
        plain_compact = self.nav.set_compact
        def compact(state,manual=False):
            plain_compact(state,manual)
            self.assistant_button.setText("" if self.nav.compact else "  问 Loop 助手")
        self.nav.set_compact = compact
        self.brand = self.nav.brand
        from . import chrome
        self.chrome = chrome.install(self,lambda:(self.topbar,self.topbar_left,self.nav.head),
                                     custom=self.chrome_mode=="custom")
        self.window_controls = None
        if self.chrome:
            self.window_controls = chrome.WindowControls(self)
            self.chrome.controls = self.window_controls
            self.window_slot.addWidget(self.window_controls,0,Qt.AlignmentFlag.AlignTop)
            self.window_slot.addStretch()
        self.toast = motion.Toast(self)
        self.other_groups = QToolButton()
        self.other_groups.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
        self.other_groups.setMenu(QMenu(self.other_groups))
        self.other_groups.setToolTip("选择其他已开启任务组，直接处理等待中的事项")
        self.statusBar().addPermanentWidget(self.other_groups)
        self.other_groups.hide()
        self.other_group_entries = []
        self.project.currentIndexChanged.connect(self.change_project)
        self.umbrella.currentIndexChanged.connect(lambda *_:(self.fill_groups(),self.change_project()))
        self.tabs.currentChanged.connect(self.tab_changed)
        self.tabs.currentChanged.connect(lambda *_:QTimer.singleShot(0,self.fit_header))
        self.tabs.currentChanged.connect(lambda i:motion.fade_in(self.tabs.widget(i)))
        try:
            from PySide6.QtGui import QGuiApplication
            QGuiApplication.styleHints().colorSchemeChanged.connect(
                lambda *_:self.retheme(theme.AUTO) if theme.chosen==theme.AUTO else None)
        except (AttributeError,RuntimeError):
            pass
        self.project_list()
        self.timer = QTimer(self)
        self.timer.timeout.connect(self.tick)
        self.timer.start(500)
        self.update_timer = QTimer(self)
        self.update_timer.setSingleShot(True)
        self.update_timer.timeout.connect(self.check_updates)
        self.update_timer.start(8000)
        from PySide6.QtGui import QKeySequence,QShortcut
        self.help_shortcut = QShortcut(QKeySequence("F1"),self)
        self.help_shortcut.activated.connect(lambda:self.open_guide())
        self.assistant_shortcut = QShortcut(QKeySequence("Ctrl+K"),self)
        self.assistant_shortcut.activated.connect(self.assistant.toggle)
        self.find_shortcut = QShortcut(QKeySequence.StandardKey.Find,self)
        self.find_shortcut.activated.connect(self.focus_search)
        self.refresh_shortcut = QShortcut(QKeySequence("F5"),self)
        self.refresh_shortcut.activated.connect(lambda:(self.refresh(),self.notice("已刷新",2000)))
        self.tick()

    def do(self,fn,done=None,*,refresh=True):
        """Run a UI action; report its outcome in the status bar, or its error in a dialog."""
        def wrapped():
            if self.closing:
                return
            try:
                message = fn()
                if self.closing:
                    return
                if refresh:
                    self.refresh()
                message = message if isinstance(message,str) else done
                if message:
                    self.notice(message)
            except (OSError,ValueError,KeyError,TypeError,sqlite3.Error) as exc:
                self.error(str(exc))
        return wrapped

    def notice(self,message,ms=8000,mark="✓ ",action=None):
        self.notice_until = time.monotonic()+ms/1000
        self.statusBar().showMessage(message,ms)
        toast = getattr(self,"toast",None)
        if toast and self.isVisible():
            toast.pop(message,ms,mark,action)

    def track_planning(self,future,brief):
        """Report an AI planning run when it ends, even if its window was closed meanwhile."""
        self.planning_jobs = [*getattr(self,"planning_jobs",[]),(future,brief["id"],brief["created"],brief["title"])]

    def check_planning(self):
        for job in list(getattr(self,"planning_jobs",[])):
            future,bid,created,title = job
            if not future.done():
                continue
            self.planning_jobs.remove(job)
            try:
                ok,message = future.result()
            except (ValueError,OSError) as exc:
                ok,message = False,str(exc)
            open_brief = lambda bid=bid,created=created:self.open_planned_brief(bid,created)
            self.notice(f"任务书「{title}」：{message}",10000,"✓ " if ok else "⚠ ",self.do(open_brief))
            self.tray_ui.message("任务书规划完成" if ok else "任务书规划没有完成",f"「{title}」：{message}",not ok,action=open_brief)
            self.refresh()

    def open_planned_brief(self,bid,created):
        row = self.db.execute("SELECT project FROM briefs WHERE id=? AND created=?",(bid,created)).fetchone()
        if row:
            return self.open_group_call(row["project"],("brief",bid))
        self.tabs.setCurrentIndex(0)
        return "这份任务书已移除，已返回任务板"

    def show_state(self,key):
        """Open the board filtered to what a headline number counts."""
        if key=="decision":
            self.tabs.setCurrentIndex(1)
            return
        self.tabs.setCurrentIndex(0)
        self.search.clear()
        self.filter.setCurrentIndex(max(0,self.filter.findData({"queued":"QUEUED","running":"RUNNING","done":"DONE"}[key])))

    def error(self,message):
        """Every failure offers the assistant: one click hands it the message and what was on screen."""
        box = QMessageBox(self)
        box.setIcon(QMessageBox.Icon.Warning)
        box.setWindowTitle("Game Loop Studio")
        box.setText(message)
        ask = box.addButton("问 Loop 助手",QMessageBox.ButtonRole.ActionRole) if getattr(self,"assistant",None) else None
        box.addButton("好",QMessageBox.ButtonRole.AcceptRole)
        box.exec()
        if ask is not None and box.clickedButton() is ask:
            self.assistant.open_with("我刚遇到这个错误，是怎么回事？该怎么解决？",
                                     "错误信息：\n"+message+"\n\n"+self.assistant_focus())

    def assistant_focus(self):
        """What the operator is looking at, handed to the assistant as context."""
        tab = self.tabs.currentIndex()
        if tab==1 and self.decision_id:
            row = self.decision_rows.get(selected(self.queue))
            if row and row["decision_id"]==self.decision_id:
                return (f"「需你决定」当前选中 {row['external_id']} · {row['title']}（决定 #{self.decision_id}）\n"
                        f"证据索引：stage_runs.item={row['item_id']}，见 result.attachments 和 log\n"
                        f"待回答的问题：{row['question']}\n材料路径：\n"+"\n".join(self.decision_attachments)
                        +"\n\n"+self.question.toPlainText())
        if tab==0 and selected(self.board):
            return "任务板当前选中的工作项：\n"+self.detail.toPlainText()
        return f"当前页面：{self.tabs.tabText(tab)}"

    def page(self,name):
        widget = QWidget()
        layout = QVBoxLayout(widget)
        layout.setContentsMargins(2,4,2,4)
        layout.setSpacing(12)
        self.tabs.addTab(widget,name)
        return layout

    def task_page(self):
        layout = self.page("任务板")
        self.search = QLineEdit()
        self.search.setPlaceholderText("搜索编号、名称或分组（Ctrl+F）")
        self.search.setMaximumWidth(265)
        self.search.setClearButtonEnabled(True)
        self.filter = QComboBox()
        self.filter.addItem("全部状态","")
        for k in ("QUEUED","RUNNING","WAITING_DEPS","NEED_HUMAN","BLOCKED","DONE","FROZEN"):
            self.filter.addItem("候选队列" if k=="QUEUED" else STATUS[k],k)
        self.brief_button = button("任务书",self.do(lambda:brief_ui.choose(self)))
        self.brief_button.setToolTip("待确认的任务书：导入、粘贴或外部 Agent 投递的任务，确认后才进入队列")
        self.board_heading = heading("任务板")
        self.board_heading.setToolTip("当前任务组的工作项。切换任务组请用顶部的「任务组」")
        self.search.setMinimumWidth(130)
        self.paste_button = button("粘贴需求",self.do(lambda:brief_ui.new_brief(self)))
        self.import_button = button("导入任务书",self.do(self.import_json))
        self.import_button.setToolTip("导入 .md / .txt / .json / .yaml / .csv 任务书文件，也可以直接把文件拖进窗口；"
                                      "窗口较窄时收进顶部「管理」菜单")
        self.board_header = QWidget()
        header = bar(self.board_heading,None,self.search,self.filter,self.brief_button,
            self.paste_button,self.import_button,button("新建工作项",self.do(self.add_item,refresh=False),True))
        header.setContentsMargins(0,0,0,0)
        self.board_header.setLayout(header)
        layout.addWidget(self.board_header)
        self.queue_hint = QLabel()
        self.queue_hint.setWordWrap(True)
        self.queue_hint.setObjectName("muted")
        self.clear_filters = button("清除筛选",self.reset_board_filters)
        self.clear_filters.hide()
        hint_row = QHBoxLayout()
        hint_row.addWidget(self.queue_hint,1)
        hint_row.addWidget(self.clear_filters,0,Qt.AlignmentFlag.AlignTop)
        layout.addLayout(hint_row)
        self.actions = []
        self.action_panel = QFrame()
        self.action_panel.setObjectName("actionPanel")
        self.action_panel.hide()
        panel = QVBoxLayout(self.action_panel)
        panel.setContentsMargins(10,5,10,6)
        panel.setSpacing(2)
        self.action_count = QLabel()
        from .widgets import ElidedComboBox
        self.action_choice = ElidedComboBox(minimum=10)
        self.action_choice.setAccessibleName("本任务组待办，按处理顺序排列")
        self.action_choice.setSizePolicy(QSizePolicy.Policy.Ignored,QSizePolicy.Policy.Fixed)
        self.action_choice.currentIndexChanged.connect(self.show_action)
        self.action_button = button("查看并处理",self.do(self.open_current_action))
        # Human work is called for in batches; this button walks through the whole batch in one sitting.
        self.batch_button = button("开始集中处理",self.do(self.start_batch),True)
        self.batch_button.hide()
        row = QHBoxLayout()
        row.addWidget(self.action_count)
        row.addWidget(self.action_choice,1)
        row.addWidget(self.action_button)
        row.addWidget(self.batch_button)
        panel.addLayout(row)
        self.call_reason = QLabel()
        self.call_reason.setObjectName("muted")
        self.call_reason.setWordWrap(True)
        self.call_reason.setTextFormat(Qt.TextFormat.PlainText)
        panel.addWidget(self.call_reason)
        self.action_detail = QLabel()
        self.action_detail.setTextFormat(Qt.TextFormat.PlainText)
        self.action_detail.setWordWrap(True)
        panel.addWidget(self.action_detail)
        self.call = None
        self.call_ready = {}
        self.batch = None
        layout.addWidget(self.action_panel)
        split = QSplitter()
        self.board = table(["候选顺位","优先级","编号","工作项","当前阶段","状态","执行人","本轮用时"],
            EMPTY_BOARD)
        self.board.horizontalHeader().setStretchLastSection(False)
        from PySide6.QtWidgets import QHeaderView
        self.board.horizontalHeader().setSectionResizeMode(3,QHeaderView.ResizeMode.Stretch)
        self.board.horizontalHeaderItem(0).setToolTip("本任务组的检查顺序。多个任务组同时开启时共享优先规则，工人或资源忙碌时先派后面的可执行项。")
        self.board.horizontalHeaderItem(1).setToolTip("数字越小越先，默认 100。同级按首次创建顺序。")
        split.addWidget(self.board)
        side = QWidget()
        box = QVBoxLayout(side)
        box.setContentsMargins(8,0,0,0)
        self.review_button=button("验收指派",lambda:self.open_review_settings(self.current_review))
        self.current_review=None
        detail_title = QLabel("工作项详情")
        detail_title.setObjectName("section")
        box.addLayout(bar(detail_title,None,self.review_button))
        self.detail = QTextBrowser()
        self.detail.setOpenLinks(False)
        self.detail.anchorClicked.connect(self.follow_project_link)
        box.addWidget(self.detail)
        self.archive_button = button("查看验收归档",self.do(self.open_review_archive,refresh=False),True)
        self.archive_button.hide()
        box.addWidget(self.archive_button)
        self.files_button = button("打开交付文件与日志",self.do(lambda:self.open_evidence(self.attachments)))
        box.addWidget(self.files_button)
        self.priority_button = button("调整优先级",self.do(self.edit_priority))
        more = QToolButton()
        more.setText("工作项操作")
        more.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
        menu = QMenu(more)
        self.item_commands = {}
        for key,label,action in (("pin","指定工人",self.pin_item),("freeze","冻结",lambda:self.item_action("freeze")),
                ("remove","移出本批（重复或不再需要）",lambda:self.item_action("remove")),
                ("retry","恢复 / 重试",lambda:self.item_action("retry")),("return","跳转阶段",lambda:self.return_item(False)),
                ("republish","重新发布已核验原件",self.republish_item),
                ("note","补充说明（之后各阶段都会读到）",self.note_item),("cancel","中止正在执行的这一轮",self.cancel_item)):
            self.item_commands[key] = menu.addAction(label,self.do(action))
        self.raw_item_action = menu.addAction("查看全部工作项资料",self.do(self.show_item_metadata))
        more.setMenu(menu)
        box.addLayout(bar(self.priority_button,None,more))
        split.addWidget(side)
        split.setSizes([790,320])
        split.setStretchFactor(0,3)
        split.setStretchFactor(1,1)
        side.setMinimumWidth(230)
        layout.addWidget(split,1)
        self.search.textChanged.connect(self.refresh_board)
        self.filter.currentIndexChanged.connect(self.refresh_board)
        self.board.itemSelectionChanged.connect(self.show_detail)

    def decision_page(self):
        layout = self.page("需你决定")
        self.batch_label = QLabel()
        self.batch_label.setObjectName("muted")
        self.batch_label.hide()
        layout.addLayout(bar(heading("本组需你决定"),self.batch_label,None))
        self.queue = table(["编号","工作项","原因","工人的结论 / 待决定事项"],"本组没有待决定事项")
        layout.addWidget(self.queue,1)
        self.question = QTextBrowser()
        self.question.setOpenLinks(False)
        layout.addWidget(self.question,2)
        self.queue.itemSelectionChanged.connect(self.show_question)
        self.decision_id = None
        self.decision_action = None
        self.decision_republish_run = None
        self.last_decision_click = 0
        def submit(fn):
            # Refresh can select the next item between the two clicks of a double click.
            def handle():
                if time.monotonic()-self.last_decision_click < QApplication.doubleClickInterval()/1000:
                    return
                message = fn()
                if message:
                    self.last_decision_click = time.monotonic()
                    if self.batch:
                        # In a batch, move straight on to the next item instead of returning to the board.
                        self.batch["done"] += 1
                        message = self.advance_batch() or message
                return message
            return self.do(handle)
        self.review_files_button = button("核对与处理",submit(self.review_decision),True)
        self.review_files_button.setToolTip("在同一窗口核对工单和附件、补录表格或文件，并提交处理决定")
        self.freeze_button = button("冻结",submit(lambda:self.item_action("freeze",True)))
        self.rerun_button = button("指定工人重跑",submit(lambda:self.pin_item(True)))
        self.return_button = button("附意见打回",submit(lambda:self.return_item(True)))
        self.accept_button = button("按人工判断通过",submit(lambda:self.item_action("accept",True)))
        self.accept_button.setToolTip("工人请你判断时，由你直接给出本阶段结论，记为通过并进入下一阶段")
        self.approve_button = button("批准进入下一阶段",submit(lambda:self.item_action(self.decision_action,True)))
        self.ask_decision = button("问 Loop 助手",lambda:self.assistant.open_with("帮我分析这个决定：为什么停在这里？我该怎么处理？"))
        self.ask_decision.setToolTip("把这个决定的全部内容交给全局助手，让它帮你分析")
        layout.addLayout(bar(self.review_files_button,self.ask_decision,None,self.freeze_button,self.rerun_button,self.return_button,
            self.accept_button,self.approve_button))

    def workers_page(self):
        layout = self.page("工人与额度")
        self.account_button = button("账号与连接",self.do(self.open_accounts),True)
        self.account_button.setToolTip("换账号或额度池（OAuth 登录 / API Key），并一键测试连接是否可用")
        layout.addLayout(bar(heading("工人与额度"),None,button("新增工人",self.do(lambda:new_worker(self))),
            button("编辑工人",self.do(self.edit_selected)),self.account_button,button("解除冷却",self.do(self.clear_worker)),
            button("登录后恢复",self.do(self.restore_auth))))
        self.workers = table(["工人","后端 / 模型","角色","全局并发","今日次数 / 上限","今日 tokens","能力","状态"],"还没有工人\n点「新增工人」接入本地脚本或模型 CLI")
        layout.addWidget(self.workers,2)
        self.usage_detail = QLabel()
        self.usage_detail.setTextFormat(Qt.TextFormat.PlainText)
        self.usage_detail.setWordWrap(True)
        self.usage_detail.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        layout.addWidget(self.usage_detail)
        self.quota_button = button("打开官方额度面板",self.do(self.open_quota_panel))
        layout.addLayout(bar(button("刷新服务商额度",lambda:self.check_health(False,True)),self.quota_button,None))
        self.workers.itemSelectionChanged.connect(self.show_usage)
        events_title = QLabel("最近调度事件")
        events_title.setObjectName("section")
        layout.addWidget(events_title)
        self.logs = QTextBrowser()
        layout.addWidget(self.logs,1)

    def health_page(self):
        layout = self.page("环境检测")
        layout.addLayout(bar(heading("环境检测"),None,button("复制诊断摘要",self.copy_health),
            button("刷新本地",lambda:self.check_health(False)),button("刷新服务商额度",lambda:self.check_health(False,True)),
            button("检测网络",lambda:self.check_health(True),True)))
        self.health_table = table(["类别","检测项","状态","详情"])
        layout.addWidget(self.health_table)
        self.net_label = QLabel()
        layout.addWidget(self.net_label)

    def settings_page(self):
        from .settings_ui import SettingsPanel
        from .report_ui import setup_reader
        self.settings=SettingsPanel(self)
        self.tabs.addTab(self.settings,"设置")
        self.designer.configure_review=self.open_review_settings
        self.designer.create_group=lambda source:self.do(lambda:self.new_group(source))()
        self.designer.import_brief=self.do(self.import_json)
        self.designer.home=self.home
        self.designer.flow_replaced=self.designer_flow_replaced
        layout=self.page("工作汇报")
        setup_reader(self,layout)
        self.insights_page()
        from .guide_ui import GuidePanel
        self.guide = GuidePanel(self)
        self.tabs.addTab(self.guide,"使用指南")
        # The customer pages go last so the index of every earlier page stays what the rest of the window expects.
        from .customer_ui import RequestPanel,ResultsPanel
        self.request_panel = RequestPanel(self)
        self.tabs.addTab(self.request_panel,"输入需求")
        self.results_panel = ResultsPanel(self)
        self.tabs.addTab(self.results_panel,"结果与意见")
        from .handoff_ui import HandoffPanel
        self.handoff_panel = HandoffPanel(self)
        self.tabs.addTab(self.handoff_panel,"交付报告")

    def open_results(self):
        self.tabs.setCurrentWidget(self.results_panel)

    def check_updates(self):
        """Ask the update channel once, off the UI thread; a newer release shows as a notice."""
        from . import updates
        if not updates.setting(self.db,updates.URL):
            return
        def ask():
            from contextlib import closing
            from .store import connect
            with closing(connect(self.home)) as db:
                return updates.check(db)
        future = self.health_pool.submit(ask)
        def done():
            if not future.done():
                self.update_timer.start(1000)
                return
            try:
                found = future.result()
            except (OSError,ValueError) as exc:
                self.statusBar().showMessage(f"检查更新没有完成：{exc}",8000)
                return
            if found:
                self.notice(f"有新版本 {found['version']}：到「设置 → 应用 → 运行行为 → 版本更新」打开发布页，退出后运行安装包升级",
                            20000,"↑ ")
        self.update_timer.timeout.disconnect(self.check_updates)
        self.update_timer.timeout.connect(done)
        self.update_timer.start(1000)

    def insights_page(self):
        from .report_ui import reader
        layout = self.page("复盘与绩效")
        self.learned = QCheckBox("按历史表现优先派单")
        self.learned.setToolTip("开启后，同等配置的工人里优先派给这一阶段交付通过率高、失败少、评分高的工人")
        row = self.db.execute("SELECT value FROM settings WHERE key='learned_routing'").fetchone()
        self.learned.setChecked(bool(row and row[0]=="1"))
        def toggle(on):
            put(self.db,"learned_routing",int(on))
            self.notice("已开启按历史表现派单" if on else "已关闭按历史表现派单，恢复按配置和轮流派单")
        self.learned.toggled.connect(toggle)
        self.survey_button = button("填写追踪调查",self.do(self.open_surveys))
        self.insight_scope = QComboBox()
        for key,label in insights.SCOPES.items():
            self.insight_scope.addItem(label,key)
        self.insight_scope.setToolTip("报告统计哪些运行：全部、只看已完成的工作项，或最近一段时间")
        self.insight_scope.currentIndexChanged.connect(lambda *_:self.refresh_insights())
        scope_label = QLabel("范围")
        scope_label.setObjectName("muted")
        self.recount_button = button("重新统计",self.do(self.recount_insights),True)
        self.recount_button.setToolTip("从运行记录、决定和调查重新计算全部数字，并清空派单评分缓存")
        layout.addLayout(bar(heading("复盘与绩效"),None,button("管理经验",self.do(self.manage_lessons)),
                             self.survey_button,self.recount_button))
        options = bar(scope_label,self.insight_scope,None,self.learned)
        options.setSpacing(10)
        layout.addLayout(options)
        self.insights_view = reader(self.follow_project_link)
        layout.addWidget(self.insights_view,1)

    def refresh_insights(self):
        from .report_ui import report_html
        if not self.pid:
            return None
        pending = len(insights.pending_surveys(self.db,self.pid))
        self.survey_button.setText(f"填写追踪调查 · {pending}" if pending else "填写追踪调查")
        self.survey_button.setEnabled(bool(pending))
        position = self.insights_view.verticalScrollBar().value()
        body = (f"# {self.project_title()} · 复盘与绩效\n\n"
                +insights.report_markdown(self.db,self.pid,self.insight_scope.currentData() or "all"))
        self.insights_view.setHtml(report_html(body))
        self.insights_view.verticalScrollBar().setValue(position)
        return None

    def recount_insights(self):
        insights.reset_cache()
        insights.create_due(self.db)
        self.refresh_insights()
        motion.fade_in(self.insights_view)
        return f"已重新统计「{self.project_title()}」 · {self.insight_scope.currentText()} · {datetime.now():%H:%M:%S}"

    def open_surveys(self):
        rows = insights.pending_surveys(self.db,self.pid)
        if not rows:
            return "当前没有待填写的追踪调查"
        message = survey_ui.review(self,rows[0]["id"])
        self.refresh_insights()
        return message

    def manage_lessons(self):
        rows = self.db.execute("SELECT id,stage,text,active,source FROM lessons WHERE project=? ORDER BY id DESC",(self.pid,)).fetchall()
        if not rows:
            return "还没有采纳的经验。追踪调查里勾选改进建议，或在调查中补充经验。"
        from PySide6.QtWidgets import QListWidget,QListWidgetItem
        names = stages(flows.project_flow(self.db,self.pid))
        dlg = QDialog(self)
        dlg.setWindowTitle("已采纳的经验")
        dlg.resize(640,420)
        layout = QVBoxLayout(dlg)
        layout.addWidget(QLabel("勾选的经验会写入对应阶段的提示词；取消勾选即停用。"))
        listing = QListWidget()
        for r in rows:
            item = QListWidgetItem(f"「{names.get(r['stage'],{}).get('name',r['stage'])}」{r['text']}")
            item.setData(Qt.ItemDataRole.UserRole,r["id"])
            item.setFlags(item.flags()|Qt.ItemFlag.ItemIsUserCheckable)
            item.setCheckState(Qt.CheckState.Checked if r["active"] else Qt.CheckState.Unchecked)
            listing.addItem(item)
        layout.addWidget(listing,1)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Save|QDialogButtonBox.StandardButton.Cancel)
        buttons.accepted.connect(dlg.accept)
        buttons.rejected.connect(dlg.reject)
        layout.addWidget(buttons)
        if not dlg.exec():
            return None
        with store.transaction(self.db):
            for n in range(listing.count()):
                item = listing.item(n)
                self.db.execute("UPDATE lessons SET active=? WHERE id=?",
                    (int(item.checkState()==Qt.CheckState.Checked),item.data(Qt.ItemDataRole.UserRole)))
        self.refresh_insights()
        active = sum(listing.item(n).checkState()==Qt.CheckState.Checked for n in range(listing.count()))
        return f"已保存：{active} 条经验生效"

    def open_review_settings(self,stage=None):
        self.tabs.setCurrentWidget(self.settings)
        self.settings.tree.setCurrentItem(self.settings.pages["验收指派"])
        index=self.settings.stage.findData(stage)
        if index>=0:
            self.settings.stage.setCurrentIndex(index)

    def project_list(self,choose=None):
        """Fill the project and task group selectors and open `choose` (or the last task group used)."""
        previous = self.db.execute("SELECT value FROM settings WHERE key='board_project'").fetchone()
        target = choose or self.pid or (int(previous[0]) if previous and previous[0].isdigit() else None)
        rows = self.db.execute("SELECT id,umbrella,archived FROM projects ORDER BY id").fetchall()
        visible = self.visible_groups(rows,target)
        owner = next((r["umbrella"] for r in rows if r["id"]==target and r["id"] in visible),
                     next((r["umbrella"] for r in rows if r["id"] in visible),None))
        self.umbrella.blockSignals(True)
        self.umbrella.clear()
        for name in dict.fromkeys(r["umbrella"] for r in rows if r["id"] in visible):
            count = sum(r["umbrella"]==name for r in rows)
            archived = sum(r["umbrella"]==name and bool(r["archived"]) for r in rows)
            self.umbrella.addItem(name,name)
            self.umbrella.setItemData(self.umbrella.count()-1,f"{name} · {count} 个任务组"
                                      +(f"，其中 {archived} 个已归档" if archived else ""),Qt.ItemDataRole.ToolTipRole)
        self.umbrella.setCurrentIndex(max(0,self.umbrella.findData(owner)))
        self.umbrella.blockSignals(False)
        self.fill_groups(target)
        self.change_project()

    def showing_archived(self):
        action = getattr(self,"show_archived_action",None)
        return bool(action and action.isChecked())

    def visible_groups(self,rows,keep=None):
        """Ids shown in the selectors: archived groups stay hidden unless asked for, or open right now."""
        shown = {r["id"] for r in rows if not r["archived"] or self.showing_archived() or r["id"] in (keep,self.pid)}
        return shown or {r["id"] for r in rows}   # never leave the selector empty

    def set_show_archived(self,on):
        put(self.db,"show_archived_groups","1" if on else "0")
        self.project_list(self.pid)

    def fill_groups(self,choose=None):
        umbrella = self.umbrella.currentData()
        self.project.blockSignals(True)
        self.project.clear()
        rows = self.db.execute("SELECT id,name,archived FROM projects WHERE umbrella=? ORDER BY id",(umbrella,)).fetchall()
        visible = self.visible_groups(rows,choose)
        groups = [p for p in rows if p["id"] in visible]
        names = Counter(store.group_label(p["name"]) for p in groups)
        for p in groups:
            label = store.group_label(p["name"])
            state = projects.group_state(self.db,p["id"])
            text = f"{label}（#{p['id']}）" if names[label]>1 else label
            self.project.addItem(light_icon(state["color"]),f"{text} · {state['label']}",p["id"])
            self.project.setItemData(self.project.count()-1,f"{p['name']}\n{state['label']}：{state['detail']}",
                                     Qt.ItemDataRole.ToolTipRole)
        remembered = self.db.execute("SELECT value FROM settings WHERE key=?",("group_of:"+str(umbrella),)).fetchone()
        index = self.project.findData(choose)
        if index<0 and remembered and remembered[0].isdigit():
            index = self.project.findData(int(remembered[0]))
        self.project.setCurrentIndex(max(0,index))
        self.project.blockSignals(False)

    def current_group_name(self):
        row = self.db.execute("SELECT name FROM projects WHERE id=?",(self.pid,)).fetchone() if self.pid else None
        return row[0] if row else ""

    def update_group_label(self, index, state):
        """Update badges without reopening the active workflow or discarding editor state."""
        previous = self.project.itemText(index)
        label = previous.rsplit(" · ", 1)[0] + " · " + state["label"]
        tip = self.project.itemData(index, Qt.ItemDataRole.ToolTipRole) or ""
        detail = tip.split("\n", 1)[0] + "\n" + state["label"] + "：" + state["detail"]
        if label != previous:
            self.project.setItemText(index, label)
            self.project.setItemIcon(index, light_icon(state["color"]))
        if tip != detail:
            self.project.setItemData(index, detail, Qt.ItemDataRole.ToolTipRole)

    def update_archive_controls(self):
        """The archive button and menu entry follow the current group's state."""
        if not self.pid or not self.db.execute("SELECT 1 FROM projects WHERE id=?",(self.pid,)).fetchone():
            return
        state = projects.group_state(self.db,self.pid)
        if self.project.currentData() == self.pid:
            self.update_group_label(self.project.currentIndex(), state)
        archived = state["key"]=="ARCHIVED"
        blockers = [] if archived else projects.archive_blockers(state)
        self.archive_button.setText("取消归档" if archived else "归档")
        self.archive_button.setToolTip(state["detail"]+("。取消归档后回到任务组列表，派单保持暂停" if archived else
                                                       "。归档后从列表隐藏、不再派单，记录与交付都保留"))
        self.archive_button.setVisible(archived or not blockers)
        action = getattr(self,"archive_action",None)
        if action:
            action.setText("取消归档当前任务组" if archived else "归档当前任务组…")
            action.setEnabled(archived or not blockers)
            action.setToolTip("" if archived or not blockers else "还不能归档："+"；".join(blockers))
        self.run_button.setDisabled(archived or bool(self.starting))

    def toggle_archive(self):
        state = projects.group_state(self.db,self.pid)
        title = self.project_title()
        if state["key"]=="ARCHIVED":
            projects.unarchive_group(self.db,self.pid)
            self.project_list(self.pid)
            return f"已取消归档「{title}」，派单保持暂停"
        blockers = projects.archive_blockers(state)
        if blockers:
            raise ValueError(f"「{title}」还不能归档：\n· "+"\n· ".join(blockers))
        if QMessageBox.question(self,"归档任务组",
                f"归档「{title}」？\n\n{state['detail']}。\n\n归档后这个任务组从列表中隐藏、不再派单；"
                "工作项、运行记录和交付文件都保留。可在「管理 › 显示已归档的任务组」里找回并取消归档；"
                "之后给它新的任务书或工作项也会自动取消归档。")!=QMessageBox.StandardButton.Yes:
            return "已取消归档操作"
        projects.archive_group(self.db,self.pid)
        pid = self.pid
        if not self.showing_archived():
            # Move on to a group still in use: same project first, then any other.
            umbrella = self.umbrella.currentData()
            nxt = self.db.execute("""SELECT id FROM projects WHERE archived IS NULL
                ORDER BY umbrella!=?,id LIMIT 1""",(umbrella,)).fetchone()
            if nxt:
                self.pid,pid = None,nxt[0]
        self.project_list(pid)
        return f"已归档「{title}」"

    def project_title(self):
        """'纸上花园 · ICON-A' for messages; just the name when project and task group share it."""
        umbrella,group = self.umbrella.currentText(),store.group_label(self.current_group_name())
        return group if group==umbrella or not umbrella else f"{umbrella} · {group}"

    def change_project(self,*_):
        self.pid = self.project.currentData()
        if not self.pid:
            return
        if self.batch and self.batch["pid"]!=self.pid:
            self.batch = None
            self.batch_label.hide()
        put(self.db,"board_project",self.pid)
        put(self.db,"group_of:"+str(self.umbrella.currentData()),self.pid)
        self.board_heading.setText(f"{store.group_label(self.current_group_name())} · 任务板")
        self.update_archive_controls()
        self.setWindowTitle(f"{self.project_title()} · Game Loop Studio")   # what the taskbar and Alt+Tab show
        self.assistant.update_context()
        self.designer.load(self.pid)
        self.load_settings()
        self.settings.load_project()
        self.refresh()
        if self.tabs.currentWidget() is getattr(self,"guide",None):
            self.guide.show_topic(self.guide.key)  # project number, inbox and checks follow the selected project
        elif self.tabs.currentWidget() is self.insights_view.parentWidget():
            self.refresh_insights()
            self.insights_view.verticalScrollBar().setValue(0)

    def tab_changed(self,index):
        self.metric_bar.setVisible(index in (0,1))
        if index==2:
            self.designer.check_disk()
            self.designer.sync_assignments()
            sid=self.designer.selected_id()
            if sid:
                self.designer.view.ensureVisible(self.designer.nodes[sid],24,24)
        elif index==4 and self.health_result is None:
            self.check_health(False)
        elif index==5 and self.pid:
            self.refresh_profiles()
            self.settings.refresh_status()
        elif self.tabs.widget(index) is getattr(self,"guide",None):
            self.guide.show_topic(self.guide.key)
        elif self.tabs.widget(index) is self.insights_view.parentWidget():
            self.refresh_insights()
        elif self.tabs.widget(index) is self.handoff_panel:
            self.handoff_panel.load(self.pid)

    def refresh_profiles(self):
        from .briefs import planner_workers
        from .model_profiles import default_model_label
        rows=[]
        for w in sorted(planner_workers(self.db),key=lambda row: row["id"]):
            model,effort=latest_receipt(self.db,w["id"])
            rows.append((w["id"],(w["name"],w["model"] or default_model_label(w["backend"]),
                LEVELS.get(w["effort"],w["effort"]) or "跟随客户端",model or "暂无回执",
                (LEVELS.get(effort,effort)+" · "+effort) if effort else "—")))
        fill(self.profiles,rows)

    def edit_model_profile(self):
        w=self.db.execute("SELECT * FROM workers WHERE id=?",(selected(self.profiles),)).fetchone()
        if w:
            edit_profile(self,self.db,w)
            self.refresh_profiles()

    def load_settings(self):
        g = int(self.db.execute("SELECT value FROM settings WHERE key='digest_interval_minutes'").fetchone()[0])
        limit = self.db.execute("SELECT digest_minutes FROM projects WHERE id=?",(self.pid,)).fetchone()[0]
        self.global_interval.setValue(g)
        self.inherit.setChecked(limit is None)
        self.interval.setValue(g if limit is None else limit)
        self.interval.setDisabled(limit is None)
        mode = self.db.execute("SELECT value FROM settings WHERE key='close_mode'").fetchone()
        self.close_mode.blockSignals(True)
        self.close_mode.setCurrentIndex(max(0,self.close_mode.findData(mode[0] if mode else "ask")))
        self.close_mode.blockSignals(False)
        check = self.db.execute("SELECT value FROM settings WHERE key='preflight'").fetchone()
        self.preflight_on.blockSignals(True)
        self.preflight_on.setChecked(not check or check[0]=="1")
        self.preflight_on.blockSignals(False)

    def reset_board_filters(self):
        self.search.blockSignals(True)
        self.filter.blockSignals(True)
        self.search.clear()
        self.filter.setCurrentIndex(0)
        self.search.blockSignals(False)
        self.filter.blockSignals(False)
        self.refresh_board()
        self.search.setFocus()

    def refresh_board(self,*_,if_changed=False,decisions=None):
        if not self.pid:
            return
        flow = flows.project_flow(self.db,self.pid)
        by_id = stages(flow)
        state,needle = self.filter.currentData(),self.search.text().casefold()
        rows = []
        active = {r["item"]:r for r in self.db.execute("""SELECT r.item,r.started,r.dispatch_mode,w.name FROM stage_runs r
            JOIN workers w ON w.id=r.worker JOIN work_items i ON r.item=i.id WHERE i.project=? AND r.status='RUNNING'""",(self.pid,))}
        items = self.db.execute("SELECT * FROM work_items WHERE project=? ORDER BY priority,id",(self.pid,)).fetchall()
        previous = getattr(self,"board_queue",None)
        self.board_queue = project_queue(self.db,self.pid,flow,items)
        paused = self.db.execute("SELECT paused FROM projects WHERE id=?",(self.pid,)).fetchone()[0]
        next_item = next((i["external_id"] for i in items if self.board_queue.get(i["id"],(None,None,None,None))[2]),None)
        count = sum(row[0] is not None for row in self.board_queue.values())
        self.metrics["queued"].setText(str(count))
        alive = online(self.db)
        idle = bool(items) and not any(i["status"] in ("QUEUED","RUNNING","WAITING_DEPS") for i in items)
        draining = alive and store.get_setting(self.db,"restart_dispatcher")=="1"
        label,button_text,mode = dispatch_status(
            paused, alive, self.starting, idle, draining=draining,
            needs_human=bool(decisions) or any(i["status"]=="NEED_HUMAN" for i in items))
        self.daemon_text = label
        self.daemon_label.setText(label)
        self.daemon_label.setToolTip(mode)
        self.status_chip.setToolTip(f"{label}：{mode}")
        self.run_button.setText(button_text)
        self.run_button.setToolTip(mode)
        self.fit_header()
        hint = ("首个可接单项　"+next_item) if next_item else "当前没有可接手项"
        if not items:
            hint = "从任务书确认工作项后即可派单"
        elif all(i["status"]=="DONE" for i in items):
            hint = f"{len(items)} 项工作均已完成"
        elif not next_item and active:
            hint = f"{len(active)} 项执行中，回件后自动更新"
        text = f"{mode}　·　本任务组候选 {count} 项　·　{hint}"
        call = human_call(self.db,self.pid,self.board_queue,decisions,dispatch_online=alive)
        if if_changed and self.board_queue==previous and self.queue_hint.text()==text:
            self.update_call(call)
            self.tray_ui.update(title=self.project_title(),label=label,button=button_text,running=len(active),
                                candidates=count,attention=call["count"] if call else 0)
            return
        self.queue_hint.setText(text)
        pending_count = self.db.execute("""SELECT count(*) FROM briefs WHERE project=?
            AND status IN ('DRAFT','PLANNING')""",(self.pid,)).fetchone()[0]
        self.brief_button.setText(f"任务书 · {pending_count}" if pending_count else "任务书")
        self.brief_button.setEnabled(bool(pending_count))
        self.update_actions(project_actions(self.db,self.pid,by_id,items,self.board_queue,decisions))
        self.update_call(call)
        self.tray_ui.update(title=self.project_title(),label=label,button=button_text,running=len(active),
                            candidates=count,attention=call["count"] if call else 0)
        self.live_rows = {}
        def order(i):
            rank = self.board_queue.get(i["id"],(None,))[0]
            group = 0 if i["id"] in active else 1 if rank is not None else 3 if i["status"]=="DONE" else 2
            return group,i["priority"],i["id"]
        for i in sorted(items,key=order):
            pos,sid,available,reason = self.board_queue.get(i["id"],(None,i["stage"],None,""))
            shown_state = i["status"]
            if i["id"] in self.board_queue:
                if pos is not None:
                    shown_state = "QUEUED"
                elif shown_state=="WAITING_DEPS" or reason.startswith("等待前置 "):
                    shown_state = "WAITING_DEPS"
                else:
                    shown_state = ""
            if state and shown_state!=state or needle and needle not in " ".join(i[k] for k in ("external_id","title","group_name")).casefold():
                continue
            run = active.get(i["id"])
            if run:
                self.live_rows[len(rows)] = run["started"]
            label = STATUS.get(i["status"],i["status"])
            if run and run["dispatch_mode"]=="single":
                label = "单项执行中"
            elif i["id"] in self.board_queue:
                label = ("待开始" if paused else "待派单") if available else (
                    "等待输入" if reason.startswith("等待输入") else
                    ("需配置工人" if needs_action(reason) else "等待工人 / 资源") if pos else reason)
                if pos and not available and not needs_action(reason):
                    if "冷却至" in reason:
                        label = "等候冷却"
                    elif "达到每日上限" in reason and "并发已满" not in reason and "等待工作区" not in reason and "等待目录" not in reason:
                        label = "等候额度重置"
            rows.append((i["id"],(str(pos) if pos is not None else "—",i["priority"],i["external_id"],i["title"],
                                  by_id.get(sid,{}).get("name",sid),label,run["name"] if run else "—",
                                  elapsed(time.time()-run["started"]) if run else "—")))
        labels = {iid:values[5] for iid,values in rows}
        previous_labels = getattr(self,"board_labels",{})
        changed = [iid for iid,label in labels.items() if iid in previous_labels and previous_labels[iid]!=label]
        self.board_labels = labels
        filtered = bool(items and (state or needle))
        self.clear_filters.setVisible(filtered)
        self.board.empty = (f"没有匹配的工作项\n本组共有 {len(items)} 项，清除筛选可查看全部。" if filtered else EMPTY_BOARD)
        fill(self.board,rows)
        tint(self.board,5)
        motion.flash_rows(self.board,changed)
        for index,(iid,_) in enumerate(rows):
            if iid in self.board_queue and self.board_queue[iid][3]:
                self.board.item(index,5).setToolTip(self.board_queue[iid][3])
        self.show_detail()

    def update_actions(self,actions):
        if self.actions==actions:
            return
        previous = self.action_choice.currentData()
        self.actions = actions
        self.action_choice.blockSignals(True)
        self.action_choice.clear()
        for action in actions:
            self.action_choice.addItem(action.title,(action.kind,action.target))
        index = next((i for i,a in enumerate(actions) if (a.kind,a.target)==previous),0)
        self.action_choice.setCurrentIndex(index)
        self.action_choice.blockSignals(False)
        self.action_count.setText(f"待我处理 · {len(actions)}")
        if actions:
            motion.expand(self.action_panel)
        else:
            self.action_panel.hide()
        self.show_action()

    def update_call(self,call):
        self.call = call
        self.notify_group(self.pid,self.project_title(),call)
        motion.repolish(self.action_panel,ready=bool(call and call["ready"]))
        self.batch_button.setVisible(bool(call))
        if not call:
            self.call_reason.clear()
            return
        if self.batch:
            self.action_count.setText(f"集中处理中 · 已处理 {self.batch['done']} 项 · 还剩 {call['count']} 项")
        elif call["ready"]:
            self.action_count.setText(f"现在适合集中处理 · {call['count']} 项 · 约 {call['minutes']} 分钟")
            self.batch_button.setText("开始集中处理")
        else:
            self.action_count.setText(f"已积累 {call['count']} 项 · 暂不打扰")
            self.batch_button.setText("现在就处理")
        self.call_reason.setText(call["why"])

    def notify_group(self,pid,title,call):
        pending = set(call["key"]) if call and call["ready"] else set()
        if pending and not pending.intersection(self.call_ready.get(pid,())) and not (self.batch and self.batch["pid"]==pid):
            self.call_human({**call,"pid":pid,"title":title})
        self.call_ready[pid] = pending

    def refresh_other_groups(self):
        # Only project queues with pending human work need a readiness calculation.
        groups = self.db.execute("""SELECT p.id,p.name,p.umbrella FROM projects p WHERE p.paused=0 AND p.id!=?
            AND p.id IN (SELECT i.project FROM work_items i JOIN decisions d ON d.item=i.id WHERE d.resolved IS NULL
                         UNION SELECT project FROM briefs WHERE status='DRAFT'
                         UNION SELECT project FROM surveys WHERE status='PENDING') ORDER BY p.umbrella,p.id""",(self.pid,))
        entries = []
        other_decisions = 0
        alive = online(self.db)
        for group in groups:
            pid = group["id"]
            decisions = open_decisions(self.db,pid)
            queue = {}
            if alive:
                items = self.db.execute("SELECT * FROM work_items WHERE project=? AND status IN ('QUEUED','WAITING_DEPS')",(pid,))
                queue = project_queue(self.db,pid,flows.project_flow(self.db,pid),items)
            call = human_call(self.db,pid,queue,decisions,dispatch_online=alive)
            if not call:
                continue
            title = projects.full_name(group["umbrella"],store.group_label(group["name"]))
            self.notify_group(pid,title,call)
            other_decisions += len(decisions)
            entries.append((pid,title,call["count"],call["ready"],call["target"]))
        active = {pid for pid,*_ in entries}
        self.call_ready = {pid:ready for pid,ready in self.call_ready.items() if pid==self.pid or pid in active}
        local_count = len(self.decision_rows)
        self.nav.set_badge(1,local_count+other_decisions)
        self.nav.buttons[1].setToolTip(f"本组 {local_count} 项待决定，其他已开启任务组 {other_decisions} 项")
        if entries==self.other_group_entries:
            return
        self.other_group_entries = entries
        menu = self.other_groups.menu()
        menu.clear()
        for pid,title,count,ready,target in entries:
            label = "可集中处理" if ready else "待处理"
            action = menu.addAction(f"{title}（组 {pid}） · {count} 项{label}")
            action.triggered.connect(self.do(lambda p=pid,t=target:self.open_group_call(p,t)))
        self.other_groups.setText(f"其他组待处理 · {sum(row[2] for row in entries)}")
        self.other_groups.setVisible(bool(entries))

    def open_group_call(self,pid,target):
        if not self.db.execute("SELECT 1 FROM projects WHERE id=?",(pid,)).fetchone():
            return "这个任务组已移除"
        if self.pid!=pid:
            self.project_list(pid)
        return self.open_project_action(*target)

    def open_tray_call(self):
        action = self.tray_ui.click_action
        self.tray_ui.click_action = None
        self.restore_window()
        if action:
            self.do(action)()
        else:
            self.tabs.setCurrentIndex(0)

    def call_human(self,call):
        target = (call["pid"],call["target"])
        text = f"{call['title']}有 {call['count']} 项待你集中处理，约 {call['minutes']} 分钟。{call['why']}。"
        action = lambda:self.open_group_call(*target)
        self.notice(text,12000,"🔔 ",self.do(action))
        QApplication.alert(self)
        self.tray_ui.message("Game Loop Studio · 需要你集中处理",text,action=action)

    def start_batch(self):
        decisions = open_decisions(self.db,self.pid)
        if not decisions and not briefs.pending(self.db,self.pid) and not insights.pending_surveys(self.db,self.pid):
            return "当前没有需要你处理的事项"
        self.batch = {"pid":self.pid,"done":0}
        return self.advance_batch()

    def advance_batch(self):
        """Go to the next pending item of the batch; decisions first (most-blocking first), then task briefs."""
        if not self.batch or self.batch["pid"]!=self.pid:
            self.batch = None
            return None
        self.refresh()
        if self.queue.rowCount():
            self.tabs.setCurrentIndex(1)
            self.queue.selectRow(0)
            self.batch_label.setText(f"集中处理 · 已处理 {self.batch['done']} 项 · 还剩 {self.queue.rowCount()} 项决定")
            self.batch_label.show()
            return None
        for row in briefs.pending(self.db,self.pid):
            if row["status"]!="DRAFT":
                continue
            message = brief_ui.review(self,row["id"])
            if briefs.load(self.db,row["id"])["status"]=="DRAFT":
                break  # Put aside by the operator; leave the rest for later.
            self.batch["done"] += 1
            self.notice(message)
        else:
            # Follow-up surveys ride along at the end of the batch.
            for row in insights.pending_surveys(self.db,self.pid):
                message = survey_ui.review(self,row["id"])
                if self.db.execute("SELECT status FROM surveys WHERE id=?",(row["id"],)).fetchone()[0]=="PENDING":
                    break
                self.batch["done"] += 1
                self.notice(message)
        done = self.batch["done"]
        self.batch = None
        self.batch_label.hide()
        self.refresh()
        self.tabs.setCurrentIndex(0)
        return f"本批已处理 {done} 项。{self.run_button.toolTip()}"

    def show_action(self,*_):
        index = self.action_choice.currentIndex()
        if 0<=index<len(self.actions):
            action = self.actions[index]
            detail = " ".join(action.detail.splitlines())
            self.action_detail.setText(detail[:115]+("…" if len(detail)>115 else ""))
            self.action_detail.setToolTip(detail)
            self.action_choice.setToolTip(action.title)
            self.action_button.setText(action.button)

    def open_current_action(self):
        current = self.action_choice.currentData()
        if current:
            return self.open_project_action(*current)

    @staticmethod
    def select_row(view,key):
        for n in range(view.rowCount()):
            if view.item(n,0).data(Qt.ItemDataRole.UserRole)==key:
                view.selectRow(n)
                view.scrollToItem(view.item(n,0))
                return True
        return False

    def focus_item(self,iid):
        self.tabs.setCurrentIndex(0)
        if self.select_row(self.board,iid):
            return
        self.search.clear()
        self.filter.setCurrentIndex(0)
        self.refresh_board()
        self.select_row(self.board,iid)

    def open_project_action(self,kind,key):
        if kind=="decision":
            row = self.db.execute("""SELECT d.item,d.resolved FROM decisions d JOIN work_items i ON i.id=d.item
                WHERE i.project=? AND d.id=?""",(self.pid,key)).fetchone()
            if row:
                self.refresh()
                live = self.decision_rows.get(row["item"])
                if live and live["decision_id"]==key and self.select_row(self.queue,row["item"]):
                    self.tabs.setCurrentIndex(1)
                else:
                    self.focus_item(row["item"])
                    return "该决定已处理，已打开工作项的最新进展"
        elif kind=="survey":
            row = self.db.execute("SELECT status FROM surveys WHERE id=? AND project=?",(key,self.pid)).fetchone()
            if row and row["status"]=="PENDING":
                return survey_ui.review(self,key)
            return "这份追踪调查已处理"
        elif kind=="brief":
            row = self.db.execute("SELECT status FROM briefs WHERE id=? AND project=?",(key,self.pid)).fetchone()
            if row and row["status"] in ("DRAFT","PLANNING"):
                return brief_ui.review(self,key)
            self.tabs.setCurrentIndex(0)
            return "这份任务书已处理，已返回任务板"
        elif kind=="criteria":
            from . import acceptance_ui
            return acceptance_ui.edit(self)
        elif kind=="boundary":
            return group_settings_ui.edit(self,self.pid,"交付边界决定谁把成品放进游戏工程、谁验收游戏里的效果。"
                                          "和它矛盾的设置与工作项列在下面「和交付边界的矛盾」里。")
        elif kind in ("item","workers"):
            item = self.db.execute("SELECT * FROM work_items WHERE id=? AND project=?",(key,self.pid)).fetchone()
            if not item:
                return "当前任务组找不到这项工作"
            if kind=="item":
                self.focus_item(key)
            else:
                self.refresh_board()
                pending = self.board_queue.get(key)
                if not pending or pending[2] or not needs_action(pending[3]):
                    self.focus_item(key)
                    return "这项工作已无须配置工人，已打开最新进展"
                stage = stages(flows.project_flow(self.db,self.pid))[pending[1]]
                self.tabs.setCurrentIndex(3)
                candidates = stage_candidates(stage,worker_roster(self.db))
                if candidates:
                    self.select_row(self.workers,candidates[0]["id"])
                caps = "、".join(stage.get("required_capabilities",[]))
                return f"「{stage['name']}」需要{('能力 '+caps) if caps else '可用工人'}。{pending[3]}"

    def file_places(self,item,meta,runs):
        """Where this item's files live: deliverable, originals, the latest run's record, the game copy, the handoff."""
        from .handoff import checkout,project_folder
        places = []
        for key,label in (("delivery","交付成品"),("package","原稿与工单")):
            if isinstance(meta.get(key),str) and meta[key]:
                places.append((label,meta[key]))
        if runs:
            places.append((f"最近一轮记录（第 {runs[0]['id']} 次运行）",str(self.home/"runs"/str(runs[0]["id"]))))
        flow = flows.project_flow(self.db,item["project"])
        for key in (flow.get("workspaces") or {}):
            info = checkout(self.home,flow,key)
            if info and Path(info["checkout"]).is_dir():
                places.append(("游戏工程的自动化副本",info["checkout"]))
        report = project_folder(self.db,self.home,item["project"])/"handoff.md"
        if report.is_file():
            places.append(("任务组交付报告",str(report)))
        return places

    def follow_project_link(self,url):
        if url.scheme()=="file":
            QDesktopServices.openUrl(url)
            return
        parts = url.path().strip("/").split("/")
        if (url.scheme()=="gls" and url.host()=="project" and len(parts)==3 and parts[0]==str(self.pid)
                and parts[1] in ("decision","item","workers","brief","survey","criteria","boundary") and parts[2].isascii() and parts[2].isdigit()):
            self.do(lambda:self.open_project_action(parts[1],int(parts[2])))()

    def history(self,iid):
        return self.db.execute("""SELECT r.*,w.name worker_name,e.activity,e.model actual_model,e.source_dir
            FROM stage_runs r LEFT JOIN workers w ON w.id=r.worker LEFT JOIN executions e ON e.run=r.id
            WHERE r.item=? ORDER BY r.id DESC""",(iid,)).fetchall()

    def show_item_metadata(self):
        row = self.db.execute("SELECT external_id,metadata FROM work_items WHERE id=?",
                              (self.current_item(),)).fetchone()
        dlg = QDialog(self)
        dlg.setWindowTitle(row["external_id"]+" · 全部工作项资料")
        dlg.resize(620,480)
        layout = QVBoxLayout(dlg)
        view = QTextBrowser()
        view.setPlainText(json.dumps(json.loads(row["metadata"]),ensure_ascii=False,indent=2))
        layout.addWidget(view)
        layout.addWidget(button("关闭",dlg.accept))
        dlg.exec()

    def open_review_archive(self):
        from .review_archive import ArchiveDialog
        item = self.db.execute("SELECT * FROM work_items WHERE id=? AND status='DONE'",(self.current_item(),)).fetchone()
        if not item:
            raise ValueError("请选择已完成的工单")
        ArchiveDialog(self,item,self.history(item["id"]),flows.project_flow(self.db,item["project"])).exec()

    def show_detail(self):
        self.attachments = []
        self.current_review=None
        self.review_button.setEnabled(False)
        i = self.db.execute("SELECT * FROM work_items WHERE id=?",(selected(self.board),)).fetchone()
        self.priority_button.setEnabled(bool(i and i["status"]!="DONE"))
        status = i["status"] if i else None
        self.archive_button.setVisible(status=="DONE")
        decision = getattr(self,"decision_rows",{}).get(i["id"]) if i else None
        self.item_commands["pin"].setEnabled(bool(i and status!="DONE"))
        self.item_commands["freeze"].setEnabled(bool(i and not decision and status not in ("DONE","FROZEN")))
        removed = bool(i and json.loads(i["metadata"] or "{}").get("removed"))
        self.item_commands["remove"].setEnabled(bool(i and not removed))
        self.item_commands["retry"].setEnabled(status=="FROZEN")
        self.item_commands["note"].setEnabled(bool(i and status not in ("DONE","FROZEN")))
        self.item_commands["cancel"].setEnabled(status=="RUNNING")
        self.item_commands["return"].setEnabled(bool(i and status!="RUNNING" and not decision))
        self.item_commands["republish"].setEnabled(bool(i and not removed and status!="RUNNING"
                                                        and (not decision or decision["reason"] in item_control.REPAIR_REASONS)))
        self.raw_item_action.setEnabled(bool(i))
        if not i:
            self.detail.setPlainText("没有匹配的工作项。")
            self.files_button.setDisabled(True)
            return
        meta = json.loads(i["metadata"])
        fallback = {"DONE":"本件已验收。","RUNNING":"工人正在执行当前阶段。",
                    "FROZEN":"工作项已冻结。"}
        summary = i["summary"] or fallback.get(status,"")
        if decision:
            brief = " ".join(str(decision["latest_summary"] or summary).split())
            summary = (brief if len(brief)<=240 else brief[:239]+"…")+"\n完整的复核记录和处理方式在「需你决定」里。"
        elif i["feedback"] and i["feedback"]!=summary and status!="RUNNING":
            feedback = " ".join(i["feedback"].split())
            summary += "\n"+(feedback if len(feedback)<=240 else feedback[:239]+"…（完整内容见运行记录）")
        if i["id"] in self.board_queue:
            pos,sid,worker,reason = self.board_queue[i["id"]]
            place = f"候选第 {pos} 位" if pos is not None else "暂无候选顺位"
            pause = self.db.execute("SELECT paused FROM projects WHERE id=?",(i["project"],)).fetchone()[0]
            waiting = "可由 "+worker+" 接手" if worker else reason
            queue_status = f"{place}　·　优先级 {i['priority']}\n{waiting}"+("　·　任务组已暂停" if pause else "")
            summary = queue_status+("\n\n"+summary if summary else "")
        lines = [i["title"],f"{i['external_id']}   /   {i['group_name'] or '未分组'}","",summary]
        if i["pinned"]:
            lines.append("指定工人："+self.db.execute("SELECT name FROM workers WHERE id=?",(i["pinned"],)).fetchone()[0])
        flow = flows.project_flow(self.db,i["project"])
        workflow = stages(flow)
        related = []
        for dep,hold in prerequisite_states(self.db,i["id"],flow):
            milestone = dep["milestone"]
            name = "整项完成" if milestone=="DONE" else workflow.get(milestone,{}).get("name",milestone)
            label = ("前置待完成　"+hold) if hold else ("前置已满足　"+dep["external_id"])
            related.append((label+" · "+name,dep["id"]))
        successors = self.db.execute("""SELECT DISTINCT w.id,w.external_id FROM dependencies d
            JOIN work_items w ON w.id=d.item LEFT JOIN passed_stages p ON p.item=d.prerequisite AND p.stage=d.milestone
            WHERE d.prerequisite=? AND w.status IN ('QUEUED','WAITING_DEPS') AND p.item IS NULL
            ORDER BY w.priority,w.id""",(i["id"],)).fetchall() if status!="DONE" else []
        related.extend((f"等候本项　{r['external_id']}",r["id"]) for r in successors)
        runs = self.history(i["id"])
        if runs and runs[0]["status"]=="RUNNING":
            run = runs[0]
            stage = workflow.get(run["stage"],{})
            target = stage.get("transitions",{}).get("PASS")
            prior = Counter(r["status"] for r in runs[1:] if r["stage"]==run["stage"])
            history_counts = [f"已返回结论 {prior['COMPLETED']} 次"]
            if prior["LAUNCH_ERROR"]:
                history_counts.append(f"启动失败 {prior['LAUNCH_ERROR']} 次")
            other = sum(prior.values())-prior["COMPLETED"]-prior["LAUNCH_ERROR"]
            if other:
                history_counts.append(f"其他中断 {other} 次")
            lines = [i["title"],i["external_id"]+"  /  "+i["group_name"],"",
                     f"正在执行　{stage.get('name',run['stage'])} · 第 {run['attempt']} 次派单",
                     "本阶段历史　"+"，".join(history_counts),
                     f"执行人　{run['worker_name']} {run['actual_model'] or ''}",
                     f"本轮用时　{elapsed(time.time()-run['started'])}　自 {clock_text(run['started'])}",
                     "当前进展　"+(run["activity"] or "已领取，正在启动")]
            if run["dispatch_mode"]=="single":
                lines.append("派单方式　仅执行本工作项")
            if len(runs)>1:
                previous = runs[1]
                outcome = previous["verdict"] or previous["status"]
                label = "上次派单" if previous["stage"]==run["stage"] else "上一环节"
                lines.append(f"{label}　{previous['worker_name'] or '人工'} · {workflow.get(previous['stage'],{}).get('name',previous['stage'])} · {STATUS.get(outcome,outcome)}")
                if previous["status"]=="LAUNCH_ERROR" and previous["summary"]:
                    lines.append("启动失败原因　"+previous["summary"])
            if target:
                next_stage = workflow.get(target,{})
                next_label = next_stage.get("name",target)
                if next_stage.get("kind") in ("script","agent"):
                    names = self.candidates(next_stage,i["pinned"],i["metadata"])
                    next_label+=" · 候选工人 "+("、".join(names) or "暂无")
                lines.append("通过后进入　"+next_label)
        sid=i["stage"]
        seen=set()
        while sid in workflow and sid not in seen:
            seen.add(sid)
            stage=workflow[sid]
            if is_review(stage):
                self.current_review=sid
                self.review_button.setEnabled(True)
                roster=worker_roster(self.db)
                lines.extend(["","验收指派　"+stage["name"],assignment_text(stage,roster)])
                for w in roster:
                    if review_rank(stage,w) is not None and availability(w):
                        lines.append(w["name"]+" · "+availability(w))
                last=next((r for r in runs if r["stage"]==sid),None)
                if last:
                    lines.append("最近实际验收　"+last["worker_name"]+" · "+STATUS.get(last["verdict"] or last["status"],last["status"]))
                break
            sid=stage.get("transitions",{}).get("PASS")
        if meta.get("instruction"):
            lines.extend(["","执行说明",str(meta["instruction"])])
        criteria = meta.get("acceptance")
        if criteria:
            lines.extend(["","验收标准",*(f"· {value}" for value in (criteria if isinstance(criteria,list) else [criteria]))])
        if runs:
            lines.append(f"累计返修　{sum(json.loads(i['reworks']).values())} 次")
            active_seconds = sum((r["finished"] or time.time())-r["started"] for r in runs)
            lines.append("累计执行用时　"+elapsed(active_seconds))
            usage = insights.summarize(self.db,i["project"],[i["id"]])
            split = usage["times"].get(i["id"])
            if usage["tokens"] or usage["cost"]:
                lines.append(f"累计消耗　{usage['tokens']:,} tokens"+("（含估算）" if usage["estimated"] else "")
                             +f" · 估算成本 {insights.money(usage['cost'])}")
            if split:
                lines.append(f"耗时构成　执行 {split['active']:.0f} 分钟 · 排队 {split['queue']:.0f} 分钟 · 等待人工 {split['human']:.0f} 分钟")
            lines.extend(["","运行记录"])
        for r in runs:
            duration = elapsed((r["finished"] or time.time())-r["started"])
            lines.append(f"{clock_text(r['started'])}  {r['worker_name'] or '人工'} · {workflow.get(r['stage'],{}).get('name',r['stage'])} · {STATUS.get(r['verdict'] or r['status'],r['verdict'] or r['status'])} · {duration}")
            lines.append(r["summary"])
            if r["assignment"]:
                lines.append(r["assignment"])
            self.attachments.extend(json.loads(r["result"]).get("attachments",[]))
            if r["log"]:
                self.attachments.append(r["log"])
            if r["source_dir"]:
                for name in ("output.log","errors.log","preparation.log"):
                    file = Path(r["source_dir"])/name
                    if file.is_file() and file.stat().st_size:
                        self.attachments.append(str(file))
        self.attachments = list(dict.fromkeys(self.attachments))
        self.files_button.setEnabled(bool(self.attachments))
        self.files_button.setToolTip("打开此工作项的截图、检查报告和执行日志" if self.attachments else "首次产生交付文件后可打开")
        links = [f'<a href="gls://project/{self.pid}/item/{key}">{html.escape(label)}</a>' for label,key in related]
        if decision:
            links.insert(0,f'<a href="gls://project/{self.pid}/decision/{decision["decision_id"]}">查看并处理当前决定</a>')
        self.detail.setHtml(detail_html(lines,links,self.file_places(i,meta,runs)))

    def candidates(self,stage,pinned,metadata=None):
        from .scheduler import able,stage_item_pin
        roster = worker_roster(self.db)
        if is_review(stage) and review_order(stage):
            return [assignment_text(stage,roster)]
        pinned = stage_item_pin(stage,roster,pinned)
        required = set(stage.get("required_capabilities",[]))
        now = datetime.now()
        today = now.date().isoformat()
        return [w["name"] for w in roster if (pinned is None or w["id"]==pinned)
                and w["cooldown"]<=now.timestamp()
                and (not w["daily_cap"] or w["usage_day"]!=today or w["used"]<w["daily_cap"])
                and able(w,stage,metadata or {},required,pinned=pinned)]

    def show_question(self):
        from .decision_view import classify,render
        iid = selected(self.queue)
        self.decision_id = None
        self.decision_action = None
        self.decision_republish_run = None
        self.decision_attachments = []
        self.decision_review_actions = []
        self.ask_decision.setEnabled(False)
        for b in (self.review_files_button,self.approve_button,self.accept_button,self.freeze_button,self.rerun_button,self.return_button):
            b.setEnabled(False)
        self.approve_button.setText("处理当前决定")
        self.approve_button.hide()     # the main action only shows once a decision gives it a meaning
        for b in (self.accept_button,self.rerun_button,self.return_button):
            b.hide()
        if not iid:
            self.question.setPlainText("目前没有待处理的决定。自动流程会把需要人工签收、阻塞、返修超限或执行异常的项放到这里。")
            return
        row = self.db.execute("""SELECT d.id decision_id,d.question,d.reason,d.created,i.* FROM decisions d JOIN work_items i ON i.id=d.item
                               WHERE d.item=? AND d.resolved IS NULL""",(iid,)).fetchone()
        preview = getattr(self,"decision_rows",{}).get(iid)
        if not row or (preview and preview["decision_id"]!=row["decision_id"]):
            self.question.setPlainText("此决定已变更，请重新查看待决定列表。")
            return
        self.decision_id = row["decision_id"]
        self.ask_decision.setEnabled(True)
        self.freeze_button.setEnabled(True)
        reason = row["reason"]
        flow = flows.project_flow(self.db,row["project"])
        by_id = stages(flow)
        stage = by_id.get(row["stage"],{})
        name = lambda sid:by_id.get(sid,{}).get("name",sid)
        routes = stage.get("transitions",{})
        runs = self.history(iid)
        latest = runs[0] if runs else None
        worker = (latest["worker_name"] or "") if latest and latest["stage"]==row["stage"] else ""
        facts = [DECISION_REASONS.get(reason,reason),f"当前阶段「{stage.get('name',row['stage'])}」",
                 f"{clock_text(row['created'])} 起等待"]
        if preview and preview["waiting_count"]:
            facts.append(f"下游影响 {preview['waiting_count']} 个工作项正在等待本件的交付或阶段验收")
        actions = []
        review_actions = []
        if reason in item_control.QUESTION_REASONS and stage:
            self.decision_action = "answer"
            external = reason == item_control.EXTERNAL_EVIDENCE
            self.approve_button.setText("补充材料并继续复核" if external else "填写答复并继续")
            actions.append((self.approve_button.text(), "在「核对与处理」补充文件或写明签认结论，随后复核本阶段"
                            if external else f"留在「{name(row['stage'])}」，答复交给下一位执行工人"))
            review_actions.append(("answer",*actions[-1]))
            files = json.loads(latest["result"]).get("attachments",[]) if latest and latest["stage"]==row["stage"] else []
            if reason=="WORKER_QUESTION" and "PASS" in routes and not item_control.missing_delivery_for_accept(stage,by_id,row["metadata"],files):
                self.accept_button.setEnabled(True)
                actions.append(("按人工判断通过",f"以你的结论作为「{name(row['stage'])}」的结果，进入「{name(routes['PASS'])}」，"
                                "依赖本阶段的工作项随之解锁"))
                review_actions.append(("accept",*actions[-1]))
        elif reason==item_control.GROUP_REASON:
            self.decision_action = "resume_group"
            self.approve_button.setText("已修好，恢复本组派单")
            if item_control.group_delivery_stop(self.db,iid,row["stage"]):
                actions.append(("已修好，恢复本组派单","工作台先复查本组每个待制作项的交付目录，全部可写才恢复派单"))
                repair = "在「流程编排」核对制作阶段的可写工作区，并检查交付目录的写权限。"
            else:
                actions.append(("已修好，恢复本组派单","受影响的命令或工具复测通过后，解除暂停并重新排队"))
                repair = "按本轮日志，用报错工人的运行环境复测失败的命令、工具或文件访问。"
            review_actions.append(("resume_group",*actions[-1]))
            actions.append(("怎么修",repair))
        elif reason in item_control.REPAIR_REASONS and stage.get("kind") in ("script","agent"):
            self.decision_action = "repair"
            self.approve_button.setText("已处理，重跑本阶段")
            actions.append(("已处理，重跑本阶段",f"重新执行「{name(row['stage'])}」，可补充修复说明"))
            review_actions.append(("repair",*actions[-1]))
            from .publication import verified_build
            if request := verified_build(self.db,{"id":iid,"stage":row["stage"],"metadata":row["metadata"]},flow):
                self.decision_republish_run = request["build"]
                label = "重新发布已核验原件"
                effect = f"将 #{request['build']} 的原件实际写入本项正式目录并读回核对，随后按流程复验。"
                actions.append((label,effect))
                review_actions.append(("republish",label,effect))
            if item_control.project_review_available(stage,reason):
                actions.append(("项目方签收本阶段",f"记录你的验收结论，通过「{name(row['stage'])}」并沿流程进入「{name(routes['PASS'])}」"))
                review_actions.append(("project_review",*actions[-1]))
        elif reason=="STAGE_NEED_HUMAN" and "PASS" in routes:
            self.decision_action = "approve"
            self.approve_button.setText("批准进入下一阶段")
            actions.append(("批准",f"进入「{name(routes['PASS'])}」"))
            review_actions.append(("approve",self.approve_button.text(),actions[-1][1]))
        elif reason=="STAGE_NEED_HUMAN" and stage.get("kind")=="terminal":
            self.decision_action = "approve"
            self.approve_button.setText("确认并完成本项")
            actions.append(("确认","本项完成，依赖它的工作项开工；你写的意见会交给它们"))
            review_actions.append(("approve",self.approve_button.text(),actions[-1][1]))
        self.approve_button.setEnabled(bool(self.decision_action))
        self.approve_button.setVisible(bool(self.decision_action))
        if reason not in ("PRESTART_QUESTION",item_control.GROUP_REASON,item_control.EXTERNAL_EVIDENCE):
            self.return_button.setEnabled(True)
            target = self.return_target(by_id,row["stage"],runs)
            fallback = f"默认回到「{name(target)}」，可改选阶段" if target in by_id else "请选择流程中的目标阶段"
            actions.append(("附意见打回",f"{fallback}，请写明缺失的交付和需要怎样修改"))
            review_actions.append(("return","附意见打回","将补录材料和修改意见交给你选择的目标阶段。"))
            if stage.get("kind") in ("agent","script"):
                self.rerun_button.setEnabled(True)
                actions.append(("指定工人重跑","所选工人只执行本次，后续阶段沿用原分工"))
        actions.append(("冻结","暂停本件，恢复后仍需处理此决定"))
        seen = set()
        current,earlier = [],[]
        from .publication import review_attachments
        for run in runs:
            receipt = json.loads(run["result"])
            files = list(review_attachments(receipt))+[f["target"] for f in receipt.get("publication",[])]
            if run["log"]:
                files.append(run["log"])
            (earlier if run["stage"] in seen else current).extend(files)
            seen.add(run["stage"])
        metadata = json.loads(row["metadata"])
        if reason=="STAGE_NEED_HUMAN" or item_control.project_review_available(stage,reason):
            from .delivery_gate import inspect
            current.extend(inspect(flow,metadata)[0])
        self.decision_attachments = list(dict.fromkeys(current+earlier))
        groups = classify(list(dict.fromkeys(current)),self.home/"runs",metadata.get("delivery"),metadata.get("package"))
        folders = [(label,metadata[key]) for key,label in (("delivery","交付目录"),("package","原稿与工单所在"))
                   if isinstance(metadata.get(key),str) and metadata.get(key)]
        criteria = metadata.get("acceptance")
        criteria = (criteria if isinstance(criteria,list) else [criteria]) if criteria else []
        previous = self.db.execute("""SELECT notes FROM decisions WHERE item=? AND action='return'
                    AND resolved IS NOT NULL ORDER BY id DESC LIMIT 1""",(iid,)).fetchone()
        conclusion = latest["summary"] if latest and reason not in ("PRESTART_QUESTION","WORKFLOW_MIGRATION") else ""
        full = row["question"]
        if row["feedback"] and row["feedback"] not in full:
            full += "\n\n"+row["feedback"]
        if reason=="PRESTART_QUESTION":
            conclusion,full = row["question"],""
        self.question.setHtml(render(
            title=f"{row['external_id']} · {row['title']}",facts=facts,reason=reason,worker=worker,
            stage=stage.get("name",row["stage"]),conclusion=conclusion,previous_notes=previous["notes"] if previous else "",
            actions=actions,criteria=criteria,files=groups,folders=folders,full_text=full,
            instruction=metadata.get("instruction",""),peers=len(self.same_stage_questions(iid,row["decision_id"])),
            standard=prompt_context(self.db,row["project"])["standard"]))
        self.decision_review_actions = review_actions
        self.review_files_button.setEnabled(True)
        for b in (self.accept_button,self.rerun_button,self.return_button):
            b.setVisible(b.isEnabled())     # only the choices that apply to this decision are on screen

    def review_decision(self):
        from .review_ui import ReviewDialog
        iid = self.current_item(True)
        decision = self.decision_id
        row = self.db.execute("""SELECT i.project,i.external_id,i.stage,d.reason FROM work_items i
                JOIN decisions d ON d.item=i.id WHERE i.id=? AND d.id=? AND d.resolved IS NULL""",(iid,decision)).fetchone()
        if not row:
            raise ValueError("待决定事项已变更，请重新查看")
        by_id = stages(flows.project_flow(self.db,row["project"]))
        targets = [stage for stage in by_id.values() if stage["kind"]!="terminal"]
        default = self.return_target(by_id,row["stage"],self.history(iid))
        dialog = ReviewDialog(self,iid,decision,row["external_id"],self.question.toHtml(),self.decision_attachments,
                              self.decision_review_actions,targets,default,
                              external_evidence=row["reason"]==item_control.EXTERNAL_EVIDENCE,
                              republish_run=self.decision_republish_run)
        dialog.exec()
        return dialog.message

    def refresh(self,*,other_groups=True):
        if not self.pid:
            return
        if self.tabs.currentWidget() is self.handoff_panel:
            self.handoff_panel.load(self.pid)
        if self.tabs.currentIndex()==5:
            self.refresh_profiles()
            self.settings.refresh_status()
        rows = open_decisions(self.db,self.pid)
        self.decision_rows = {r["item_id"]:r for r in rows}
        self.refresh_board(decisions=rows)
        fill(self.queue,[(r["item_id"],(r["external_id"],r["title"],DECISION_REASONS.get(r["reason"],r["reason"]),
             (f"另有 {r['waiting_count']} 项等候　" if r["waiting_count"] else "")
             +" ".join(((r["reason"]!="PRESTART_QUESTION" and r["latest_summary"]) or r["question"]).split()))) for r in rows])
        self.tabs.setTabText(1,"需你决定"+(f" · {len(rows)}" if rows else ""))
        if other_groups:
            self.refresh_other_groups()
        self.show_question()
        counts = dict(self.db.execute("SELECT status,count(*) FROM work_items WHERE project=? GROUP BY status",(self.pid,)))
        for k,v in (("running",counts.get("RUNNING",0)),
                    ("decision",len(rows)),("done",counts.get("DONE",0))):
            self.metrics[k].setText(str(v))
        motion.repolish(self.metric_cards["decision"],alert=bool(rows))
        running = self.metric_cards["running"].dot
        running.setVisible(bool(counts.get("RUNNING",0)))
        running.set_state(T["ok"],bool(counts.get("RUNNING",0)),1600)
        self.refresh_workers()
        self.logs.setPlainText("\n".join(f"{clock_text(r[0])}   {r[1]}" for r in self.db.execute(
            "SELECT ts,message FROM events WHERE project=? OR project IS NULL ORDER BY id DESC LIMIT 45",(self.pid,))))
        self.refresh_health_status()
        previous = self.report_list.currentData()
        self.report_list.blockSignals(True)
        self.report_list.clear()
        for r in self.db.execute("SELECT id,created FROM digests WHERE project=? ORDER BY id DESC",(self.pid,)):
            self.report_list.addItem("工作汇报 · "+clock_text(r[1]),r[0])
        if previous and self.report_list.findData(previous)>=0:
            self.report_list.setCurrentIndex(self.report_list.findData(previous))
        self.report_list.blockSignals(False)
        self.show_report()

    def refresh_health_status(self):
        saved = read_checks(self.db)
        if saved and saved!=self.health_result:
            self.health_result = saved
            fill(self.health_table,saved)
            for row,(_,values) in enumerate(saved):
                self.health_table.item(row,2).setIcon(light_icon(light(values[2])))
            for category in ("本地","网络","订阅"):
                values = [r[1][2] for r in saved if r[1][0]==category]
                lamp = self.lamps[category]
                color = group_light(values)
                lamp.setIcon(light_icon(color))
                label = {"red":"异常","amber":"需留意","gray":"待确认","green":"正常"}[color]
                lamp.setAccessibleName(category+" "+label)
                lamp.setToolTip(category+" · "+label+"，点击查看各项结果")
    def tick(self):
        if self.closing or self.ticking:
            return
        self.ticking = True
        try:
            self.poll_workbench()
        finally:
            self.ticking = False
            if self.closing:
                self.db.close()

    def poll_workbench(self):
        self.check_planning()
        if self.closing:
            return
        if self.instance is not None and self.instance.woken():
            if self.instance.restart_asked():
                self.do(self.restart_for_update)()   # opened again after an update: restart on the new code
                if self.restarting:
                    return
            else:
                self.restore_window()       # someone opened the workbench again: bring this one forward instead
        alive = online(self.db)
        if alive and self.resume_error:
            self.resume_error = ""
            self.tray_ui.show_retry(False)
        if self.was_alive and not alive and self.launched_daemon and not self.starting:
            self.launched_daemon = False
            stop = self.db.execute("SELECT value FROM settings WHERE key='daemon_stop'").fetchone()
            if stop and stop[0]=="0" and self.db.execute("SELECT 1 FROM projects WHERE paused=0 LIMIT 1").fetchone():
                now = time.monotonic()
                self.daemon_restarts = [t for t in self.daemon_restarts if now-t<600]
                if len(self.daemon_restarts)<2:
                    self.daemon_restarts.append(now)
                    store.event(self.db,"RECOVERY","后台调度心跳中断，正在自动恢复已开启任务组")
                    self.resume_enabled_groups(recovery=True)
                else:
                    self.show_resume_failure("后台调度在十分钟内已自动恢复两次，又意外退出")
        self.was_alive = alive
        if alive and self.starting:
            if self.starting_project is not None:
                store.set_paused(self.db,self.starting_project,False)
            self.starting = 0
            self.starting_project = None
        elif self.starting and time.monotonic()-self.starting>12:
            resuming = self.starting_project is None
            self.starting = 0
            self.starting_project = None
            self.last_dispatch_state = None
            if resuming:
                self.show_resume_failure("启动后 12 秒内未收到调度心跳")
            else:
                self.error("调度未能启动，可点击派单按钮重试。启动日志位于 "+str(self.home/"daemon.log"))
        if self.closing:
            return
        stamp = self.db.execute("SELECT coalesce(max(id),0) FROM events").fetchone()[0]
        update = self.db.execute("SELECT max(updated) FROM executions").fetchone()[0]
        draining = alive and store.get_setting(self.db,"restart_dispatcher")=="1"
        dispatch_state = (alive,bool(self.starting),draining)
        status_changed = stamp!=self.watermark or self.last_dispatch_state!=dispatch_state
        due = time.monotonic()>=self.queue_refresh_due
        if due:
            self.queue_refresh_due = time.monotonic()+15
            if not alive:
                schema.recover_background_calls(self.db,self.home)
        progress_changed = update!=self.execution_watermark
        calls_changed = False
        if status_changed or progress_changed or due:
            calls = tuple(tuple(r) for r in self.db.execute("""SELECT id,worker FROM executions
                WHERE run IS NULL AND finished IS NULL AND updated>? ORDER BY id""",(time.time()-900,)))
            calls_changed = calls!=self.standalone_calls
            self.standalone_calls = calls
            self.execution_watermark = update
        if status_changed:
            self.watermark = stamp
            self.last_dispatch_state = dispatch_state
            self.refresh()
        elif due or calls_changed:
            self.refresh_board(if_changed=True)
            # Standalone calls can expire while the event and execution watermarks stay unchanged.
            self.refresh_workers()
            self.refresh_health_status()
            self.refresh_other_groups()
        elif progress_changed:
            self.refresh_workers()
        if self.closing:
            return
        now = time.time()
        second_changed = int(now)!=self.last_clock_second
        if second_changed:
            self.last_clock_second = int(now)
            for row,started in self.live_rows.items():
                self.board.item(row,7).setText(elapsed(now-started))
            if self.tabs.currentIndex()==4:
                self.update_network()
        if (not status_changed and (second_changed or progress_changed) and self.isVisible()
                and self.board.isVisible() and self.board.currentRow() in self.live_rows):
            position = self.detail.verticalScrollBar().value()
            self.show_detail()
            self.detail.verticalScrollBar().setValue(position)
        p = self.db.execute("SELECT paused,next_digest FROM projects WHERE id=?",(self.pid,)).fetchone()
        if alive:
            self.daemon_dot.set_state(T["warn"] if p[0] or draining else T["ok"],not p[0],1800)
        else:
            self.daemon_dot.set_state(T["warn"] if self.starting else T["gray"],bool(self.starting),700)
        self.update_archive_controls()   # also enables the run button unless archived or starting
        due = p[1]
        minutes = max(0,int((due-time.time()+59)//60)) if due else None
        if time.monotonic()>=self.notice_until:
            digest = "定时汇报已关闭" if minutes is None else ("定时汇报等待调度启动" if not alive else
                                                      f"下次汇报约 {minutes//60} 小时 {minutes%60} 分钟")
            self.statusBar().showMessage(f"{self.daemon_label.text()}    ·    {digest}")
        if time.monotonic()>=getattr(self,"inbox_due",0):
            self.inbox_due = time.monotonic()+5
            # Task groups created or renamed elsewhere (command line, another window) appear without a restart.
            groups = tuple(map(tuple, self.db.execute("SELECT id,name,umbrella,archived FROM projects ORDER BY id")))
            if getattr(self,"known_groups",None) not in (None,groups):
                self.project_list(self.pid)
            else:
                visible = {r[0] for r in groups}
                for index in range(self.project.count()):
                    pid = self.project.itemData(index)
                    if pid != self.pid and pid in visible:
                        self.update_group_label(index, projects.group_state(self.db, pid))
            self.known_groups = groups
            try:
                self.watch_code()
            except (OSError,ValueError) as exc:
                self.notice("版本检查失败："+str(exc),8000,"⚠ ")
            try:
                self.watch_handoffs()
            except (OSError,ValueError,KeyError) as exc:
                self.notice("交付报告提醒失败："+str(exc),8000,"⚠ ")
            try:
                if briefs.scan_inbox(self.db,self.home):
                    self.notice("收件箱收到新的任务书，请在任务板确认",8000,"📋 ")
                    self.tray_ui.message("收到新的任务书","收件箱里有新的任务书，打开工作台在任务板确认。")
                insights.create_due(self.db)
            except (OSError,ValueError) as exc:
                self.notice("收件箱读取失败："+str(exc),8000,"⚠ ")
        if self.health_future and self.health_future.done():
            try:
                save_checks(self.db,self.health_future.result())
                self.refresh()
            except Exception as exc:
                self.notice("环境检测未完成："+str(exc),8000,"⚠ ")
            self.health_future = None
        if self.tabs.currentWidget() is self.designer:
            self.designer.check_disk()

    def update_network(self):
        try:
            counters = psutil.net_io_counters()
            now = time.monotonic()
            if not counters:
                raise OSError()
            text = f"本机全部网卡累计　上传 {byte_size(counters.bytes_sent)}　下载 {byte_size(counters.bytes_recv)}"
            if self.net_sample:
                prev,sent,received = self.net_sample
                dt = max(0.001,now-prev)
                text += f"　当前 ↑ {byte_size(max(0,counters.bytes_sent-sent)/dt)}/s　↓ {byte_size(max(0,counters.bytes_recv-received)/dt)}/s"
            self.net_sample = now,counters.bytes_sent,counters.bytes_recv
            self.net_label.setText(text)
        except (OSError,RuntimeError):
            self.net_label.setText("本机网卡计量暂不可用")

    def refresh_workers(self):
        from .accounts import label_of
        workers = sorted(worker_roster(self.db),key=lambda w:w["id"])
        self.worker_rows = {w["id"]:w for w in workers}
        self.today_usage = daily_usage(self.db)
        fill(self.workers,[(w["id"],(w["name"],w["backend"]+(" / "+w["model"] if w["model"] else "")
             +("" if w["backend"]=="script" else " · "+label_of(self.db,w)),STATUS[w["role"]],
             f"{w['busy']} / {w['capacity']}",f"{w['used'] if w['usage_day']==datetime.now().date().isoformat() else 0} / {w['daily_cap'] or '不限'}",
             self.today_usage.get(w["id"],{}).get("tokens") if self.today_usage.get(w["id"],{}).get("measured") else "—",", ".join(json.loads(w["tags"])),
             availability(w) or "可派单")) for w in workers])
        for row,w in enumerate(workers):
            self.workers.item(row,3).setToolTip(capacity_text(w))
        busy = [w["name"]+" · "+capacity_text(w) for w in workers if w["busy"]]
        self.metric_cards["running"].setToolTip("\n".join(["点击查看本组运行中的工单",*busy]))
        tint(self.workers,2)
        tint(self.workers,7)
        self.show_usage()

    def show_usage(self):
        wid = selected(self.workers)
        worker = self.worker_rows.get(wid)
        backend = worker["backend"] if worker else ""
        model = bool(worker and backend!="script")
        self.quota_button.setEnabled(model)
        self.quota_button.setText({"kimi":"查询 Kimi 订阅额度","codex":"查询 Codex 订阅额度",
                                   "agy":"打开 Antigravity 额度面板"}.get(backend,"查看服务商额度"))
        slots = capacity_text(worker)+"\n" if worker else ""
        if not model:
            self.usage_detail.setText(slots+"本地脚本使用本机资源。")
            return
        data = self.today_usage.get(wid,{})
        fields = [f"今日 CLI 调用 {data.get('calls',0)} 次，已有 {data.get('measured',0)} 轮任务或试调用报告 token 数"]
        for key,label in (("inputs","输入"),("cached","缓存读取"),("outputs","输出")):
            if data.get(key) is not None:
                fields.append(f"{label} {data[key]:,} tokens")
        traffic = f"调用文本流量　提示文本 {byte_size(data.get('uploaded'))} · CLI 输出 {byte_size(data.get('received'))}"
        quota = self.db.execute("SELECT state,detail FROM health_checks WHERE category='服务商额度' AND target=(SELECT name FROM workers WHERE id=?)",(wid,)).fetchone()
        quota_lines = quota["detail"].split(" · ") if quota else ["尚无服务商快照"]
        if len(quota_lines)>1 and quota_lines[-1].endswith(" 查询"):
            fetched = "（"+quota_lines.pop()+"）"
        else:
            fetched = ""
        advice = ""
        if worker["auth_error"]:
            advice = "\n⚠ 登录失效：点「账号与连接」重新登录或换账号，然后「测试连接」。"
        elif worker["cooldown"]>time.time():
            advice = "\n工作台"+cooldown_reason(worker,time.time())+"。"+(worker["error"] or "")[:220]
        self.usage_detail.setText(slots+"　|　".join(fields)+"\n"+traffic+"\n服务商额度"+fetched+
                                  "\n"+"\n".join(quota_lines)+advice)

    def toggle(self):
        if self.starting:
            return "后台调度正在启动"
        paused,archived = self.db.execute("SELECT paused,archived FROM projects WHERE id=?",(self.pid,)).fetchone()
        name = self.project_title()
        if archived:
            raise ValueError(f"「{name}」已归档，不能开启派单。需要继续做时先点「取消归档」")
        if online(self.db) and not paused:
            store.set_paused(self.db,self.pid,True)
            return f"已暂停「{name}」的新派单，运行中的阶段会正常回件"
        check = self.db.execute("SELECT value FROM settings WHERE key='preflight'").fetchone()
        if not check or check[0]=="1":
            preflight(self.db,self.home,self.pid)
            gaps = coverage(self.db,flows.project_flow(self.db,self.pid),check_programs=True)
            if gaps and QMessageBox.question(self,"部分阶段没有可用工人",
                    "以下阶段目前没有已启用且可接单的工人，到达这些阶段的工作项会停在队列：\n\n"
                    +"\n".join("· "+g for g in gaps)+"\n\n可在「工人与额度」启用或新增工人。仍要开始派单吗？"
                    )!=QMessageBox.StandardButton.Yes:
                return "已取消开始派单"
            missing = integration_gaps(self.db,self.pid)
            if missing and QMessageBox.question(self,"有阶段需要游戏工程",
                    "\n\n".join(missing)+"\n\n仍要开始派单吗？")!=QMessageBox.StandardButton.Yes:
                return "已取消开始派单"
        if online(self.db):
            store.set_paused(self.db,self.pid,False)
            return f"已开启「{name}」的自动派单"
        return self.start_dispatcher(self.pid)

    def resume_enabled_groups(self,*,recovery=False):
        """Resume sign-in dispatch without changing any group's saved pause choice."""
        self.resume_error = ""
        self.tray_ui.show_retry(False)
        if self.starting or online(self.db):
            return
        if not self.db.execute("SELECT 1 FROM projects WHERE paused=0 LIMIT 1").fetchone():
            return "所有任务组都已暂停"
        try:
            with exclusive(self.home/"daemon.lock") as free:
                if not free:  # Another dispatcher may still be starting up, before its first heartbeat.
                    self.starting = time.monotonic()
                    self.starting_project = None
                    return
            if recovery:
                return self.start_dispatcher(None,recovery=True)
            return self.start_dispatcher(None)
        except (OSError,ValueError) as exc:
            self.show_resume_failure(str(exc))

    def show_resume_failure(self,reason):
        self.resume_error = f"未能恢复已开启组派单：{reason}。启动日志位于 {self.home/'daemon.log'}"
        self.tray_ui.show_retry(True)
        self.notice(self.resume_error,15000,"⚠ ",self.do(self.resume_enabled_groups))
        self.tray_ui.message("后台派单未恢复",self.resume_error+"。在托盘菜单选择「重试恢复已开启组派单」。",True)

    def start_dispatcher(self,project,*,recovery=False):
        log = str(self.home/"daemon.log")
        process = QProcess()
        process.setProgram(windowless_python())
        if recovery:
            stop = self.db.execute("SELECT value FROM settings WHERE key='daemon_stop'").fetchone()
            if not stop or stop[0]!="0":
                return
        else:
            put(self.db,"daemon_stop","0")
        process.setArguments(["-m","game_loop_studio","--data-dir",str(self.home),"daemon","--managed"])
        process.setStandardOutputFile(log,QProcess.OpenModeFlag.Append)
        process.setStandardErrorFile(log,QProcess.OpenModeFlag.Append)
        launched = process.startDetached()
        ok = launched[0] if isinstance(launched,tuple) else launched
        if not ok:
            raise ValueError("无法启动调度进程："+process.errorString())
        self.starting = time.monotonic()
        self.starting_project = project
        self.launched_daemon = True
        self.resume_error = ""
        self.tray_ui.show_retry(False)
        self.run_button.setDisabled(True)
        return "正在启动后台调度，上线后自动开始派单"

    def current_item(self,decision=False):
        iid = selected(self.queue if decision else self.board)
        if iid is None:
            raise ValueError("请先选择一个工作项")
        return iid

    def edit_priority(self):
        iid = self.current_item()
        previous = self.db.execute("SELECT priority FROM work_items WHERE id=?",(iid,)).fetchone()[0]
        value,ok = QInputDialog.getInt(self,"调整工作项优先级","数字越小越先，同级按首次创建顺序",previous,-2147483647,2147483647)
        if ok and value!=previous:
            return store.set_item_priority(self.db,iid,value)

    def note_item(self):
        iid = self.current_item(False)
        text,ok = QInputDialog.getMultiLineText(self,"补充说明",
            "给这个工作项之后各阶段的工人（正在执行的这一轮读不到，从下一轮起都会读到）：")
        if not ok or not text.strip():
            return None
        return item_control.control(self.db,iid,"note",notes=text)

    def cancel_item(self):
        iid = self.current_item(False)
        text,ok = QInputDialog.getMultiLineText(self,"中止正在执行的这一轮",
            "这一轮会在几秒内停止，本项回到队列重新开始。\n给下一轮的说明（选填，之后各阶段都会读到）：")
        if not ok:
            return None
        return item_control.control(self.db,iid,"cancel",notes=text)

    def republish_item(self):
        from .publication import verified_build
        iid = self.current_item()
        item = self.db.execute("SELECT * FROM work_items WHERE id=?",(iid,)).fetchone()
        request = verified_build(self.db,item,flows.project_flow(self.db,item["project"]))
        if not request:
            raise ValueError("当前制作步骤没有通过核验且带发布记录的原件")
        decision = self.db.execute("SELECT id FROM decisions WHERE item=? AND resolved IS NULL",(iid,)).fetchone()
        if QMessageBox.question(self,"重新发布已核验原件",
                f"将 #{request['build']} 的原件实际写入「{item['external_id']}」的正式交付目录。"
                "工作台会从正式路径读回核对，再按流程提交复验。")!=QMessageBox.StandardButton.Yes:
            return None
        return item_control.control(self.db,iid,"republish",decision_id=decision[0] if decision else 0,
                                    delivery_run=request["build"])

    def item_action(self,action,decision=False):
        iid = self.current_item(decision)
        token = self.decision_id if decision else 0
        if decision and not token:
            raise ValueError("请先选择待决定事项")
        notes = ""
        if action in ("answer","repair","accept"):
            row = self.db.execute("SELECT question,reason FROM decisions WHERE id=? AND item=? AND resolved IS NULL",(token,iid)).fetchone()
            if not row:
                raise ValueError("待决定事项已变更，请重新查看")
            if action=="answer" and row["reason"]==item_control.EXTERNAL_EVIDENCE:
                return self.review_decision()
            label = {"answer":"给下一位工人的答复（必填）","repair":"给重跑工人的修复说明（选填）",
                     "accept":"你的判断与依据（必填，会交给后续阶段的工人）"}[action]
            title = "按人工判断通过" if action=="accept" else self.approve_button.text()
            records = item_control.question_records(self.db,iid,token,include_peers=True) if action in ("answer","accept") else []
            if action in ("answer","accept") and not records:
                raise ValueError("待决定事项已变更，请重新查看")
            peers = [r for r in records[1:] if self.matching_question(records[0],r)]
            peer_ids = {r["decision_id"] for r in peers}
            options = []
            if decision and action in ("answer","accept"):
                options.append(("作为本组规则：以后所有阶段的工人都按这条执行（可在「任务组设定」里停用）",False))
            if peers:
                options.append((f"同时处理下列问题和依据相同的另外 {len(peers)} 项",False))
            context = row["question"]
            if records:
                stage_names = stages(flows.project_flow(self.db,records[0]["project"]))
                stage = stage_names.get(records[0]["stage"])
                if not stage:
                    raise ValueError("当前阶段已变更，请重新查看待决定事项")
                action_text = f"记录本次答复，留在「{stage['name']}」继续"
                if action=="accept":
                    target = stage["transitions"].get("PASS")
                    if target not in stage_names:
                        raise ValueError("当前阶段没有通过出口，请重新查看")
                    action_text = f"采用本次判断，通过「{stage['name']}」并进入「{stage_names[target]['name']}」"
                blocks = []
                for index,record in enumerate(records):
                    effect = "保持待决定，单独处理"
                    if index==0:
                        effect = action_text
                    elif record["decision_id"] in peer_ids:
                        effect = "勾选后"+action_text
                    files = "、".join(p if exists else p+"（找不到）" for p,exists in record["files"]) or "本阶段未登记附件"
                    details = list(dict.fromkeys(s for s in (record["summary"],record["feedback"],record["context"]) if s and s!=record["question"]))
                    if record["metrics"]:
                        details.append("实测："+json.dumps(record["metrics"],ensure_ascii=False))
                    blocks.append("\n".join([f"{record['external_id']} · {record['title']}",f"问题：{record['question']}",
                                             *details,f"材料：{files}",f"动作：{effect}"]))
                context = "\n\n".join(blocks)
            result = note_dialog(self,title,label,context,required=action!="repair",options=options)
            notes,ok = result[:2]
            ticks = list(result[2]) if len(result)>2 else []
            if not ok:
                return
            as_rule = bool(ticks and ticks[0])
            with_peers = bool(peers and len(ticks)>1 and ticks[1])
            before = self.db.execute("SELECT project,stage FROM work_items WHERE id=?",(iid,)).fetchone()
            message = item_control.control(self.db,iid,action,notes=notes,decision_id=token,expected_question=records[0] if records else None)
            extra = []
            if as_rule:
                from .group_policy import add_rule,trivial
                item = self.db.execute("SELECT project,external_id FROM work_items WHERE id=?",(iid,)).fetchone()
                rule = notes
                if trivial(rule):    # the decision itself stands; a bare "ok" just can't teach workers anything
                    rule,wrote = note_dialog(self,"写成本组规则",
                                             f"「{notes.strip()}」太笼统，当不了规则。写清楚以后遇到这类情况、工人该怎么处理：",
                                             context,required=True)[:2]
                    rule = rule if wrote else ""
                try:
                    if rule:
                        add_rule(self.db,item["project"],rule,f"{item['external_id']} 的人工决定")
                        extra.append("已加入本组规则")
                except ValueError as exc:
                    extra.append(f"没有加入本组规则（{exc}）")
            if with_peers:
                done,failed = 0,[]
                for peer in peers:
                    try:
                        item_control.control(self.db,peer["item_id"],action,notes=notes,decision_id=peer["decision_id"],expected_question=peer)
                        done += 1
                    except ValueError as exc:
                        failed.append(f"{peer['external_id']}：{exc}")
                extra.append(f"另外 {done} 项已同样处理")
                if failed:
                    QMessageBox.warning(self,"部分工作项没有处理","\n".join(failed))
                if self.batch:
                    self.batch["done"] += done
            if action=="accept" and not as_rule and before is not None and self.offer_rule(before["project"],before["stage"]):
                extra.append("已加入本组规则")
            return message+("；"+"，".join(extra) if extra else "")
        if action=="remove":
            item = self.db.execute("SELECT external_id,title FROM work_items WHERE id=?",(iid,)).fetchone()
            notes,ok = note_dialog(self,"移出本批","移出原因（必填，会写进交付报告）",
                                   f"{item['external_id']} · {item['title']}\n\n移出后它不再派单，也不计入本组交付；"
                                   "正在执行的，本轮回件后移出。之后可以用「恢复 / 重试」放回。",required=True,
                                   placeholder="例如：与 TASK11-01 重复")[:2]
            if not ok:
                return
        return item_control.control(self.db,iid,action,notes=notes,decision_id=token)

    def watch_code(self):
        """Program files changed after the window or the dispatcher loaded them: say so, offer one restart."""
        from .launcher import code_stamp
        if not hasattr(self,"code_seen"):
            self.code_seen = code_stamp()
            put(self.db,"gui_code",self.code_seen or "")
        flag = self.db.execute("SELECT value FROM settings WHERE key='restart_dispatcher'").fetchone()
        if flag is not None and flag[0]=="1":     # a sqlite3.Row never equals ("1",): the dispatcher stayed down after every update
            if not online(self.db) and not self.starting:
                put(self.db,"restart_dispatcher","0")
                self.resume_enabled_groups()        # the old dispatcher finished its runs and left: start the new one
            return
        now = code_stamp()
        if not now or now==getattr(self,"code_noticed",None):
            return
        daemon = self.db.execute("SELECT value FROM settings WHERE key='daemon_code'").fetchone()
        stale_daemon = online(self.db) and bool(daemon and daemon[0]) and int(daemon[0])<now
        stale_window = bool(self.code_seen) and self.code_seen<now
        if not (stale_daemon or stale_window):
            return
        self.code_noticed = now
        old = "、".join(p for p,stale in (("工作台窗口",stale_window),("后台调度",stale_daemon)) if stale)
        text = (f"程序已更新，{old}还在用旧版本，改动尚未生效。点「重启以加载新版本」："
                "窗口立即重开，后台调度等正在执行的工作回件后自动换新，不会中断工作。")
        self.notice(text,30000,"⬆ ",self.do(self.restart_for_update))
        self.tray_ui.message("Game Loop Studio · 程序已更新",text,action=self.restart_for_update)

    def restart_for_update(self):
        """Load the code on disk: the dispatcher drains its runs and is restarted by the new window; this window
        starts a fresh copy of itself and quits."""
        from PySide6.QtCore import QProcess
        from .launcher import code_stamp,relaunch_command
        current = code_stamp()
        running = store.get_setting(self.db,"daemon_code")
        if self.starting or (online(self.db) and (not current or str(current)!=running)):
            put(self.db,"daemon_stop","1")
            put(self.db,"restart_dispatcher","1")
            store.event(self.db,"CONTROL","为加载新版本重启：后台调度在正在执行的工作回件后退出，由新窗口重新启动")
        program,args = relaunch_command()
        self.save_window_state()
        if self.instance is not None:
            self.instance.release()
        launched = QProcess.startDetached(program,args,str(Path.cwd()))
        if not (launched[0] if isinstance(launched,tuple) else launched):
            if self.instance is not None:
                self.instance.claim()
            raise ValueError("无法重新启动工作台，请从托盘「安全停止并退出」后再打开")
        self.restarting = True
        self.force_close = True
        self.close()

    def watch_handoffs(self):
        """A group's final handoff report was just written (by the dispatcher or anyone): show it, don't wait to be asked."""
        latest = self.db.execute("SELECT max(id) FROM events").fetchone()[0] or 0
        if not hasattr(self,"handoff_seen"):
            self.handoff_seen = latest        # reports from before this window opened are not news
            return
        rows = self.db.execute("""SELECT e.id,e.project,p.name FROM events e JOIN projects p ON p.id=e.project
            WHERE e.id>? AND e.kind='HANDOFF' AND e.message LIKE '已生成交付报告%' ORDER BY e.id""",(self.handoff_seen,)).fetchall()
        self.handoff_seen = latest
        for row in rows:
            from .handoff import report_state
            state = report_state(self.db,row["project"])
            if not state or not state["total"] or state["done"]!=state["total"]:
                continue                       # a partial report, written on request: nothing finished just now
            pid,name = row["project"],row["name"]
            action = lambda pid=pid:self.open_handoff(pid)
            text = f"「{name}」全部完成，交付报告已生成。点击查看。"
            self.notice(text,20000,"📦 ",self.do(action))
            QApplication.alert(self)
            self.tray_ui.message("Game Loop Studio · 任务组已完成",text,action=action)
            if pid==self.pid and self.isVisible() and self.isActiveWindow() and not QApplication.activeModalWidget():
                self.do(action)()

    def open_handoff(self,pid):
        if not pid:
            raise ValueError("请先选择任务组")
        if self.pid!=pid:
            self.project_list(pid)
        self.restore_window()
        self.tabs.setCurrentWidget(self.handoff_panel)
        self.handoff_panel.load(self.pid)

    def offer_rule(self,pid,stage):
        """You keep waving the same kind of question through: offer to make it a rule so reviewers decide it themselves."""
        from .group_policy import add_rule,dismiss_hint,rule_hint
        hint = rule_hint(self.db,pid,stage)
        if not hint:
            return False
        box = QMessageBox(self)
        box.setWindowTitle("要写成本组规则吗？")
        box.setIcon(QMessageBox.Icon.Question)
        box.setText(f"「{hint['stage_name']}」最近 {hint['count']} 次，你都直接按人工判断通过了。")
        box.setInformativeText("把这类判断写成本组规则，以后复核工人会自己处理，不再来问你。建议的规则（下一步可以修改）：\n\n"+hint["text"])
        adopt = box.addButton("写成本组规则",QMessageBox.ButtonRole.AcceptRole)
        never = box.addButton("这个阶段不再提示",QMessageBox.ButtonRole.DestructiveRole)
        box.addButton("暂不",QMessageBox.ButtonRole.RejectRole)
        box.exec()
        if box.clickedButton() is never:
            dismiss_hint(self.db,pid,stage)
            return False
        if box.clickedButton() is not adopt:
            return False
        text,ok = note_dialog(self,"写成本组规则","规则内容（所有阶段的工人都会遵守，可在「任务组设定」里停用）",
                              hint["text"],required=True)
        if not ok:
            return False
        try:
            add_rule(self.db,pid,text or hint["text"],f"「{hint['stage_name']}」多次直接通过后采纳")
        except ValueError as exc:
            QMessageBox.warning(self,"没有加入本组规则",str(exc))
            return False
        return True

    def same_stage_questions(self,iid,token):
        rows = item_control.question_records(self.db,iid,token,include_peers=True)
        if not rows or rows[0]["reason"] not in item_control.QUESTION_REASONS:
            return []
        return [r for r in rows[1:] if self.matching_question(rows[0],r)]

    @staticmethod
    def matching_question(original,other):
        if not original["question"].strip() or any(original[k]!=other[k] for k in ("question","summary","feedback","context","metrics")):
            return False
        if any(not exists for r in (original,other) for _,exists in r["files"]):
            return False
        return sorted(Path(p).suffix.lower() for p,_ in original["files"])==sorted(Path(p).suffix.lower() for p,_ in other["files"])

    @staticmethod
    def return_target(by_id,current,runs):
        target = by_id.get(current,{}).get("transitions",{}).get("REWORK")
        if target:
            return target
        # Human gates often have no REWORK edge. Follow the last contributing stage's return route.
        for run in runs:
            sid = run["stage"]
            if sid!=current and by_id.get(sid,{}).get("kind") in ("script","agent"):
                return by_id[sid].get("transitions",{}).get("REWORK") or sid
        if by_id.get(current,{}).get("kind") in ("script","agent"):
            return current
        return next((s["id"] for s in by_id.values() if s["kind"] in ("agent","script") and
                     s.get("transitions",{}).get("PASS")==current),None)

    def return_item(self,decision):
        iid = self.current_item(decision)
        token = self.decision_id if decision else 0
        if decision and not token:
            raise ValueError("请先选择待决定事项")
        item = self.db.execute("SELECT external_id,stage FROM work_items WHERE id=?",(iid,)).fetchone()
        flow = flows.project_flow(self.db,self.pid)
        by_id = stages(flow)
        choices = [s for s in flow["stages"] if s["kind"]!="terminal"]
        default = by_id.get(item["stage"],{}).get("transitions",{}).get("REWORK") or item["stage"]
        if decision:
            default = self.return_target(by_id,item["stage"],self.history(iid))
        labels = [f"{s['name']} · {s['id']}" for s in choices]
        index = next((n for n,s in enumerate(choices) if s["id"]==default),0)
        title = "附意见打回" if decision else "跳转阶段"
        target,ok = QInputDialog.getItem(self,title,f"{item['external_id']} 交给哪个阶段继续",labels,index,False)
        if not ok:
            return None
        stage = choices[labels.index(target)]
        notes,ok = note_dialog(self,"处理意见",f"交给「{stage['name']}」的意见（必填，工人下一轮会优先遵循）",required=True)
        if ok:
            return item_control.control(self.db,iid,"return",stage["id"],notes,decision_id=token)

    def pin_item(self,rerun=False):
        iid = self.current_item(rerun)
        if rerun:
            from .scheduler import rerun_options
            token = self.decision_id
            row = self.db.execute("""SELECT i.*,d.question,d.reason FROM work_items i JOIN decisions d ON d.item=i.id
                                WHERE i.id=? AND d.id=? AND d.resolved IS NULL""",(iid,token)).fetchone()
            if not row:
                raise ValueError("待决定事项已变更，请重新查看")
            flow = flows.project_flow(self.db,row["project"])
            stage = stages(flow)[row["stage"]]
            candidates = rerun_options(self.db,row,stage,flow)
            choices = {w["name"]:w["id"] for w,why in candidates if not why}
            unavailable = "\n".join(why for _,why in candidates if why)
            if not choices:
                raise ValueError("本阶段当前没有可用工人。\n"+(unavailable or "请先添加工人"))
            label = f"选择本次执行「{stage['name']}」的工人，后续阶段沿用原分工。"
            if unavailable:
                label += "\n\n暂不可选\n"+unavailable
            choice,ok = QInputDialog.getItem(self,"指定工人重跑",label,list(choices),0,False)
            if not ok:
                return
            notes = ""
            if row["reason"]=="WORKER_QUESTION":
                notes,ok = note_dialog(self,"给工人的答复","答复（必填）",row["question"],required=True)
                if not ok:
                    return
            return item_control.control(self.db,iid,"rerun",notes=notes,worker=choices[choice],decision_id=token)
        options = {"自动匹配":None}
        options.update({f"{r['name']}（{STATUS.get(r['role'],r['role'])}）":r["id"]
                        for r in self.db.execute("SELECT id,name,role FROM workers WHERE backend!='gemini'")})
        choice,ok = QInputDialog.getItem(self,"指定工人","执行工人（只影响此工作项）",list(options),0,False)
        if ok:
            return item_control.control(self.db,iid,"pin",worker=options[choice])

    def open_evidence(self,paths):
        if paths:
            iid = self.current_item(self.tabs.currentIndex()==1)
            names = stages(flows.project_flow(self.db,self.pid))
            origins = {}
            for run in self.history(iid):
                stage = names.get(run["stage"],{}).get("name",run["stage"])
                origin = f"运行 {run['id']} · {stage} · 第 {run['attempt']} 次"
                result = json.loads(run["result"])
                files = list(result.get("attachments",[]))
                if run["log"]:
                    files.append(run["log"])
                if run["source_dir"]:
                    files.extend(str(Path(run["source_dir"])/name) for name in ("output.log","errors.log","preparation.log"))
                for path in set(files):
                    origins.setdefault(path,[]).append(origin)
            evidence_dialog(self,paths,origins)
        else:
            self.notice("当前工作项还没有交付文件或运行日志",4000,"")

    def add_item(self):
        pid = self.pid
        dlg = QDialog(self)
        dlg.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        dlg.setWindowTitle("新建工作项 · "+self.project_title())
        dlg.resize(560,435)
        form = QFormLayout(dlg)
        title,key = QLineEdit(),QLineEdit()
        title.setObjectName("task_title")
        key.setPlaceholderText("留空时自动分配")
        instruction,criteria = QPlainTextEdit(),QPlainTextEdit()
        instruction.setPlaceholderText("要交付什么？现有素材在哪里？")
        criteria.setPlaceholderText("每行一条可检查的标准")
        previous = QComboBox()
        previous.addItem("无需等待其他工作项",None)
        for item in self.db.execute("SELECT external_id,title FROM work_items WHERE project=? ORDER BY priority,id",(pid,)):
            previous.addItem(item["external_id"]+" · "+item["title"],item["external_id"])
        form.addRow("名称",title)
        form.addRow("执行说明",instruction)
        form.addRow("验收标准",criteria)
        form.addRow("等待整项完成",previous)
        form.addRow("编号（选填）",key)
        flow = flows.project_flow(self.db,pid)
        pause = self.db.execute("SELECT paused FROM projects WHERE id=?",(pid,)).fetchone()[0]
        hint = QLabel("从「"+stages(flow)[entry(flow)]["name"]+"」开始。"+
                      ("任务组已暂停，开启派单后执行。" if pause else "开启派单时，前置满足后即可领取。"))
        hint.setWordWrap(True)
        hint.setTextFormat(Qt.TextFormat.PlainText)
        form.addRow(hint)
        controls = QDialogButtonBox(QDialogButtonBox.StandardButton.Cancel)
        submit = controls.addButton("创建并入队",QDialogButtonBox.ButtonRole.AcceptRole)
        submit.setObjectName("primary")
        submit.setEnabled(False)
        title.textChanged.connect(lambda value:submit.setEnabled(bool(value.strip())))
        def create():
            task = {"title":title.text().strip(),"instruction":instruction.toPlainText().strip(),
                    "acceptance":[s.strip() for s in criteria.toPlainText().splitlines() if s.strip()]}
            if previous.currentData():
                task["depends_on"] = [[previous.currentData(),"DONE"]]
            if key.text().strip():
                task["id"] = key.text().strip()
            try:
                with store.transaction(self.db):
                    if "id" in task and self.db.execute("SELECT 1 FROM work_items WHERE project=? AND external_id=?",
                                                        (pid,task["id"])).fetchone():
                        raise ValueError("这个编号已有工作项。请换一个编号，或留空自动分配。")
                    bid = briefs.create(self.db,pid,json.dumps([task],ensure_ascii=False),origin="form")
                    briefs.confirm(self.db,bid)
                    external = json.loads(briefs.load(self.db,bid)["plan"])[0]["id"]
                    iid = self.db.execute("SELECT id FROM work_items WHERE project=? AND external_id=?",(pid,external)).fetchone()[0]
            except (ValueError,sqlite3.Error) as exc:
                hint.setText(str(exc))
                return
            dlg.accept()
            self.refresh()
            self.focus_item(iid)
            self.notice(f"已创建 {external} · "+task["title"])
        controls.accepted.connect(create)
        controls.rejected.connect(dlg.reject)
        form.addRow(controls)
        title.setFocus()
        dlg.open()
        return dlg

    def selected_worker(self):
        row = self.db.execute("SELECT * FROM workers WHERE id=?",(selected(self.workers),)).fetchone()
        if not row:
            raise ValueError("请先在列表中选择一个工人")
        return row

    def edit_selected(self):
        return edit_worker(self,self.db,self.selected_worker())

    def open_setup(self):
        from . import setup_ui
        setup_ui.run(self)

    def open_accounts(self):
        from .account_ui import open_for
        w = self.selected_worker()
        return open_for(self,w["id"] if w else None)

    def clear_worker(self):
        from .accounts import clear_blocks
        w = self.selected_worker()
        with store.transaction(self.db):
            clear_blocks(self.db,w,("RATE_LIMITED",),release_local=True)
            store.event(self.db,"WORKER","已解除工人冷却 · "+w["name"])
        return f"{w['name']} 已解除冷却，可立即接单"

    def restore_auth(self):
        from .accounts import clear_blocks
        w = self.selected_worker()
        with store.transaction(self.db):
            clear_blocks(self.db,w,("AUTH_ERROR",))
            store.event(self.db,"WORKER","已恢复试派 · "+w["name"]+"，认证状态将由下次真实调用确认")
        return f"{w['name']} 已恢复派单，下一次真实调用会确认登录状态"

    def open_quota_panel(self):
        import subprocess
        from .runner import cli_command,worker_environment
        row = self.db.execute("SELECT * FROM workers WHERE id=?",(selected(self.workers),)).fetchone()
        if not row or row["backend"]=="script":
            raise ValueError("请选择模型工人")
        if row["backend"] in ("codex","kimi"):
            self.check_health(False,True,row["id"])
            return
        folder = self.home/"tools"/"account"
        folder.mkdir(parents=True,exist_ok=True)
        command = cli_command(row)+["-i","/usage"]
        subprocess.Popen(command,cwd=folder,env=worker_environment(row["backend"]),
                         creationflags=getattr(subprocess,"CREATE_NEW_CONSOLE",0))

    def check_health(self,network,quotas=False,worker_id=None):
        if self.health_future:
            return
        workers = [dict(w) for w in self.db.execute("SELECT * FROM workers WHERE ? IS NULL OR id=?",(worker_id,worker_id))]
        self.health_future = self.health_pool.submit(checks,self.home,workers,network,quotas)
        self.notice("正在检测环境，结果会更新到「环境检测」页…",6000,"")

    def copy_health(self):
        if self.health_result:
            QApplication.clipboard().setText("\n".join(" · ".join(values) for _,values in self.health_result))

    def new_group(self,source=None,fresh_project=False):
        from .group_ui import new_group
        made = new_group(self,self.umbrella.currentData(),source,fresh_project)
        if not made:
            return None
        pid,examples,title = made
        self.project_list(pid)
        self.tabs.setCurrentIndex(0)
        if examples and QMessageBox.question(self,"示例任务书",
                f"所选模板附带一份示例任务书（{examples} 项），要现在打开核对吗？")==QMessageBox.StandardButton.Yes:
            return brief_ui.choose(self)
        return f"已新建任务组「{title}」，处于暂停状态；确认任务书后点开始派单"

    def create_project(self):
        return self.new_group(fresh_project=True)

    def move_group(self):
        from .group_ui import umbrellas
        names = umbrellas(self.db)
        current = self.umbrella.currentData()
        name,ok = QInputDialog.getItem(self,"移到其他项目",f"把任务组「{store.group_label(self.current_group_name())}」归入哪个项目？（可输入新名称）",
                                       names,names.index(current) if current in names else 0,True)
        if not ok or not name.strip() or name.strip()==current:
            return None
        if " · " in name:
            raise ValueError("项目名称里不要使用「 · 」，它用于分隔项目与任务组")
        with store.transaction(self.db):
            store.set_umbrella(self.db,self.pid,name)
        self.project_list(self.pid)
        return f"任务组「{store.group_label(self.current_group_name())}」已归入项目「{name.strip()}」"

    def rename_project(self):
        old = self.umbrella.currentData()
        name,ok = QInputDialog.getText(self,"重命名项目","项目名称（其下所有任务组一起改）",text=old or "")
        if not ok or not name.strip() or name.strip()==old:
            return None
        if " · " in name:
            raise ValueError("项目名称里不要使用「 · 」，它用于分隔项目与任务组")
        store.rename_umbrella(self.db,old,name)
        self.project_list(self.pid)
        return f"项目已重命名为「{name.strip()}」"

    def import_guide(self):
        self.open_guide("briefs")

    def open_guide(self,key=None):
        """Open the in-app guide, by default on the page that explains the current screen."""
        from .guide_ui import CONTEXT
        key = key or CONTEXT.get(self.tabs.tabText(self.tabs.currentIndex()).split(" · ")[0],"start")
        self.tabs.setCurrentWidget(self.guide)
        self.guide.open(key)

    def import_flow(self):
        filename,_=QFileDialog.getOpenFileName(self,"导入流程包 · 选择 workflow.yaml","","工作流 (*.yaml *.yml)")
        if not filename:
            return
        path=Path(filename)
        source=path.read_text("utf-8-sig")
        flow=validate(source,path.parent)
        file=path.with_name("items.json")
        rows=projects.read_items(file) if file.exists() else None
        existing=self.db.execute("SELECT name FROM projects WHERE flow_key=?",(flow["id"],)).fetchone()
        action="同步现有任务组「"+existing[0]+"」" if existing else "新建暂停的任务组「"+flow["name"]+"」"
        note=f"{action}\n流程阶段　{len(flow['stages'])} 个\n随包任务　{len(rows or [])} 项\n目录　{path.parent}"
        if QMessageBox.question(self,"确认导入流程包",note)!=QMessageBox.StandardButton.Yes:
            return
        pid,added=projects.import_package(self.db,path,source,rows)
        self.project_list(pid)
        self.tabs.setCurrentIndex(0)
        QMessageBox.information(self,"任务组已导入",f"{flow['name']}\n新增任务 {added} 项，更新 {len(rows or [])-added} 项。")

    def import_json(self):
        return brief_ui.import_file(self)

    def designer_flow_replaced(self, message):
        """The flow editor swapped this blank group's placeholder flow for a template or another group's flow."""
        self.refresh()
        self.notice(message)

    def rename_group(self):
        old = store.group_label(self.db.execute("SELECT name FROM projects WHERE id=?",(self.pid,)).fetchone()[0])
        name,ok = QInputDialog.getText(self,"重命名任务组",f"项目「{self.umbrella.currentData()}」下的任务组名称",text=old)
        if not ok or not name.strip() or name.strip()==old:
            return None
        projects.rename_group(self.db,self.pid,name)
        self.project_list(self.pid)
        return f"任务组已重命名为「{name.strip()}」"

    def delete_group(self):
        pid = self.pid
        group = self.db.execute("SELECT flow_key FROM projects WHERE id=?",(pid,)).fetchone()
        if not group:
            raise ValueError("这个任务组已经不存在")
        footprint = projects.group_footprint(self.db,pid)
        title = self.project_title()
        if footprint["running"]:
            planning = f"，另有 {footprint['planning']} 份任务书正在规划" if footprint["planning"] else ""
            raise ValueError(f"「{title}」还有 {footprint['running']} 个阶段正在执行{planning}。先暂停派单，等阶段回件后再删除")
        box = QMessageBox(self)
        box.setIcon(QMessageBox.Icon.Warning)
        box.setWindowTitle("删除任务组")
        box.setText(f"删除任务组「{title}」？")
        box.setInformativeText(
            f"会一起删除：{footprint['items']} 个工作项（已完成 {footprint['done']} 个）、{footprint['runs']} 次运行记录、"
            f"{footprint['briefs']} 份任务书、{footprint['reports']} 份汇报，以及这个任务组的流程。\n\n"
            "删除前会自动把数据库备份到数据目录的 backups 文件夹，流程包也会移到那里；项目文件夹和交付物不受影响。")
        planning = footprint["planning"]
        if planning:
            box.setInformativeText(box.informativeText()+f"\n\n还有 {planning} 份任务书正在后台规划。取消后，即使工人稍后回件，工作台也会丢弃结果。")
        delete = box.addButton("取消规划并删除任务组" if planning else "删除任务组",QMessageBox.ButtonRole.DestructiveRole)
        keep = box.addButton("保留任务组，等待规划" if planning else "取消",QMessageBox.ButtonRole.RejectRole)
        box.setDefaultButton(keep)
        box.exec()
        if box.clickedButton() is not delete:
            return None
        backup = projects.delete_group(self.db,self.home,pid,cancel_planning=bool(planning),expected_key=group["flow_key"])
        self.pid = None
        self.project_list()
        return f"已删除任务组「{title}」，删除前的备份：{backup.name}"

    def dragEnterEvent(self,event):
        urls = event.mimeData().urls() if event.mimeData().hasUrls() else []
        if urls and all(Path(u.toLocalFile()).suffix.lower() in briefs.SUFFIXES for u in urls):
            event.acceptProposedAction()
            self.notice(f"松开即导入到「{self.project_title()}」",2000,"📋 ")
        else:
            super().dragEnterEvent(event)

    def dropEvent(self,event):
        paths = [Path(u.toLocalFile()) for u in event.mimeData().urls()]
        event.acceptProposedAction()
        for path in paths:
            self.do(lambda path=path:brief_ui.import_file(self,path))()

    def create_from_template(self,template=None):
        choices = projects.templates()
        key = template or (choices[0]["key"] if choices else None)
        return self.new_group(("template",key) if key else None)

    def import_art(self):
        found = packs.importer(self.db,self.pid)
        if not found:
            raise ValueError("当前任务组的流程没有声明 importer。可在 workflow.yaml 加 importer: {script: 脚本路径}，或用「导入任务」选择 JSON 清单")
        _,label = found
        if QMessageBox.question(self,label,f"运行「{label}」并同步到「{self.project_title()}」？已有工作项保留阶段、返修次数和人工决定。")!=QMessageBox.StandardButton.Yes:
            return "已取消同步"
        bid = packs.sync_brief(self.db,self.pid)
        return brief_ui.review(self,bid)

    def import_demo(self):
        self.project_list(packs.demo(self.db,self.home))

    def report(self):
        reporting.make_digest(self.db,self.home,self.pid)
        self.refresh()
        self.report_list.setCurrentIndex(0)

    def show_report(self,*_):
        r = self.db.execute("SELECT markdown FROM digests WHERE id=?",(self.report_list.currentData(),)).fetchone()
        from .report_ui import display_report
        display_report(self,r[0] if r else None)

    def restore_window(self):
        if self.isMinimized():
            self.setWindowState(self.windowState()&~Qt.WindowState.WindowMinimized)
        self.show()
        self.raise_()
        self.activateWindow()

    def hide_to_tray(self):
        self.save_window_state()
        self.hide()
        self.tray_ui.first_hide()

    def set_close_mode(self,mode):
        put(self.db,"close_mode",mode)
        index = self.close_mode.findData(mode)
        if index>=0 and index!=self.close_mode.currentIndex():
            self.close_mode.blockSignals(True)
            self.close_mode.setCurrentIndex(index)
            self.close_mode.blockSignals(False)
        return {"ask":"关闭窗口时会询问去留","tray":"关闭窗口时收到托盘，后台继续派单","stop":"关闭窗口时退出工作台"}[mode]

    def save_window_state(self):
        try:
            put(self.db,"window_geometry",bytes(self.saveGeometry().toBase64()).decode("ascii"))
            put(self.db,"last_tab",self.tabs.currentIndex())
        except sqlite3.Error:
            pass

    def restore_window_state(self):
        from PySide6.QtCore import QByteArray
        row = self.db.execute("SELECT value FROM settings WHERE key='window_geometry'").fetchone()
        if row and row[0]:
            self.restoreGeometry(QByteArray.fromBase64(row[0].encode("ascii")))
        tab = self.db.execute("SELECT value FROM settings WHERE key='last_tab'").fetchone()
        if tab and tab[0].isdigit() and int(tab[0])<self.tabs.count():
            self.tabs.setCurrentIndex(int(tab[0]))

    def focus_search(self):
        self.tabs.setCurrentIndex(0)
        self.search.setFocus()
        self.search.selectAll()

    def nativeEvent(self,event_type,message):
        chrome = getattr(self,"chrome",None)
        if chrome is not None:
            handled = chrome.native_event(bytes(event_type),message)
            if handled is not None:
                return handled
        return super().nativeEvent(event_type,message)

    def changeEvent(self,event):
        super().changeEvent(event)
        from PySide6.QtCore import QEvent
        if event.type()==QEvent.Type.WindowStateChange and getattr(self,"window_controls",None):
            self.window_controls.sync()

    def retheme(self,name=None):
        """Switch skins live: restyle everything, then redraw what picked its colours when it was built."""
        from . import chrome
        if name is not None:
            theme.set_theme(name)
        app = QApplication.instance()
        if app:
            theme.apply(app)
        self.setWindowIcon(app_icon())
        self.tray_ui.retheme()
        self.assistant_button.setIcon(icon("spark",T["on_accent"],18))
        self.assistant.render()
        self.nav.logo.setPixmap(app_pixmap(30))
        self.nav.update_toggle()
        for b in self.nav.buttons.values():
            b.update()
        self.nav.update()
        for card in self.metric_cards.values():
            card.retheme()
        for key in ("running",):
            self.metric_cards[key].dot.update()
        if self.designer.nodes:
            self.designer.render(self.designer.selected_id())
        self.designer.view.viewport().update()
        self.refresh()
        if self.tabs.currentWidget() is getattr(self,"guide",None):
            self.guide.show_topic(self.guide.key)
        self.refresh_insights()
        chrome.repaint_all()
        if getattr(self,"window_controls",None):
            for b in (self.window_controls.minimize,self.window_controls.maximize,self.window_controls.close_button):
                b.update()
        return theme.THEMES[theme.current]["label"]

    def fit_header(self):
        """Fold the top bar and the board header step by step until they fit, so nothing is cut off.
        Measured, not guessed, so it also holds at 125%/150% display scaling and with long project names."""
        if not hasattr(self,"run_button") or not hasattr(self,"status_chip"):
            return
        row = self.topbar_left.layout()
        room = self.topbar.width()-22-((self.window_controls.width()+10) if getattr(self,"window_controls",None) else 0)
        for label in self.topbar_labels:
            label.show()
        for lamp in self.lamps.values():
            lamp.setText(lamp.property("label"))
            motion.repolish(lamp,compact=False)
        self.daemon_label.setText(self.daemon_text)
        self.daemon_label.show()
        self.umbrella.setMinimumWidth(150)
        self.project.setMinimumWidth(208)
        def hide_labels():
            for label in self.topbar_labels:
                label.hide()
        def dots_only():
            for lamp in self.lamps.values():
                lamp.setText("")
                motion.repolish(lamp,compact=True)
        def short():
            self.daemon_label.setText(short_status(self.daemon_text))
        def dot():
            self.daemon_label.hide()
        def narrow():
            self.umbrella.setMinimumWidth(104)
            self.project.setMinimumWidth(116)
        for step in (hide_labels,dots_only,short,dot,narrow):
            if row.minimumSize().width()<=room:
                break
            step()
        # On a narrow board, priority and elapsed time give way so the status column stays readable.
        narrow = 0<self.board.width()<720
        for column in (1,7):
            self.board.setColumnHidden(column,narrow)
        header = self.board_header.layout()
        self.import_button.show()
        self.paste_button.show()
        for button_ in (self.import_button,self.paste_button):
            if header.minimumSize().width()<=self.board_header.width() or not self.board_header.width():
                break
            button_.hide()

    def resizeEvent(self,event):
        super().resizeEvent(event)
        if hasattr(self,"nav"):
            self.nav.fit(self.width())
        self.fit_header()
        if hasattr(self,"toast"):
            self.toast.follow()

    def quit_from_tray(self):
        self.force_close = True
        self.close()

    def closeEvent(self,event):
        if self.closing:
            event.accept()
            return
        if not self.restarting:
            self.save_window_state()
        if self.tray_ui.available and not self.force_close:
            mode = self.close_mode.currentData()
            if mode=="ask":
                from .tray import ask_close
                mode = ask_close(self)
            if mode in (None,"tray"):
                event.ignore()
                if mode=="tray":
                    self.hide_to_tray()
                return
        self.closing = True
        for timer in self.findChildren(QTimer):
            timer.stop()
        if not self.restarting and (self.starting or online(self.db)):
            put(self.db,"daemon_stop","1")
        self.health_pool.shutdown(wait=False,cancel_futures=True)
        if self.tray is not None:
            self.tray.hide()
        if not self.ticking:
            self.db.close()
        super().closeEvent(event)
        if self.quit_on_close:
            QApplication.quit()


DETAIL_TITLES = ("执行说明","验收标准","运行记录")


def detail_html(lines,links,places):
    """The work item panel as titled sections: status first, then where the files are, then the long parts."""
    esc = html.escape
    muted = T["muted"]
    blocks,block = [],[]
    for line in lines[3:]:
        if line=="":
            if block:
                blocks.append(block)
            block = []
        else:
            block.append(str(line))
    if block:
        blocks.append(block)
    parts = [f"<h3 style='margin:0'>{esc(lines[0])}</h3><p style='color:{muted};margin:2px 0 8px 0'>{esc(lines[1])}</p>"]
    if links:
        parts.append("<p>"+"<br>".join(links)+"</p>")
    files = ""
    if places:
        rows = "".join(f"<p style='margin:3px 0'><b>{esc(label)}</b>　<a href='{QUrl.fromLocalFile(path).toString()}'>打开</a>"
                       f"<br><span style='color:{muted}'>{esc(path)}</span></p>" for label,path in places)
        files = f"<h4 style='margin:14px 0 4px 0'>文件位置</h4>{rows}"
    for n,block in enumerate(blocks):
        head = block[0]
        if head in DETAIL_TITLES:
            parts.append(f"<h4 style='margin:14px 0 4px 0'>{esc(head)}</h4><p>"+"<br>".join(esc(x) for x in block[1:])+"</p>")
        elif head.startswith("验收指派　"):
            parts.append(f"<h4 style='margin:14px 0 4px 0'>验收指派 · {esc(head.partition('　')[2])}</h4><p>"
                         +"<br>".join(esc(x) for x in block[1:])+"</p>")
        else:
            parts.append("<p>"+"<br>".join(esc(x) for x in block)+"</p>")
        if n==0 and files:
            parts.append(files)
            files = ""
    return "".join(parts)+files


def windowless_errors(home):
    """Under pythonw there is no console: keep tracebacks in gui.log and tell the operator in a dialog."""
    if sys.stderr is not None and not Path(sys.executable).name.lower().startswith("pythonw"):
        return
    import traceback
    Path(home).mkdir(parents=True,exist_ok=True)
    log = open(Path(home)/"gui.log","a",encoding="utf-8",buffering=1)
    sys.stdout = sys.stderr = log
    def report(kind,value,trace):
        log.write(f"\n{datetime.now():%Y-%m-%d %H:%M:%S}\n")
        traceback.print_exception(kind,value,trace,file=log)
        if QApplication.instance():
            QMessageBox.critical(None,"Game Loop Studio",f"程序遇到错误，详情已记录到\n{Path(home)/'gui.log'}\n\n{value}")
    sys.excepthook = report


def newer_than_running(home):
    import sqlite3
    from .launcher import code_stamp
    now = code_stamp()
    try:
        with sqlite3.connect(f"file:{Path(home)/'studio.db'}?mode=ro",uri=True) as db:
            running = db.execute("SELECT value FROM settings WHERE key='gui_code'").fetchone()
    except sqlite3.Error:
        return False
    return bool(now and running and running[0] and int(running[0])<now)


def launch(home,hidden=False):
    windowless_errors(home)
    from .tray import Instance,resume_on_login
    instance = Instance(home)
    if not instance.claim():
        # Already open (maybe only in the tray): show that one instead of a second copy, or have it restart when the
        # program was updated since it started, so opening it again really loads the new version.
        instance.wake_other(restart=newer_than_running(home))
        return 0
    app = QApplication(sys.argv[:1])
    app.setApplicationName("Game Loop Studio")
    app.setQuitOnLastWindowClosed(False)    # closing a dialog while the window sits in the tray must not end the app
    if sys.platform=="win32" and not QFontDatabase.families():
        import os
        fonts = Path(os.environ.get("WINDIR","C:/Windows"))/"Fonts"
        for family in ("msyh.ttc","msyhbd.ttc","segoeui.ttf"):
            QFontDatabase.addApplicationFont(str(fonts/family))
    app.setFont(QFont("Microsoft YaHei UI",10))
    app.setStyle("Fusion")
    window = Window(home)
    window.instance = instance
    window.quit_on_close = True
    window.restore_window_state()
    from . import setup_ui
    first_run = setup_ui.needed(window.db)
    if not (hidden and window.tray_ui.available) or first_run:
        window.show()
    if hidden and resume_on_login(window.db):
        window.resume_enabled_groups()
    if first_run:
        QTimer.singleShot(500,lambda:setup_ui.run(window))
    return app.exec()

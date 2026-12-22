"""首次使用向导：在一台新电脑上把工作台带到可以派单的状态。

1 外观与概念 → 2 运行环境 → 3 模型工人（检测、安装指引、登录、测试、启用）→ 4 第一个任务组 → 5 完成清单。
每一步都给出检查结果和下一步该做什么；任何一步都可以跳过，之后在「设置 → 应用 → 首次使用向导」重新打开。"""
import atexit
import platform
import shutil
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from PySide6.QtCore import QTimer,QUrl,Qt
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import (QCheckBox,QComboBox,QDialog,QFileDialog,QFrame,QHBoxLayout,QLabel,QListWidget,
    QListWidgetItem,QMessageBox,QProgressBar,QScrollArea,QStackedWidget,QVBoxLayout,QWidget)

from . import accounts,theme
from .runner import executable
from .store import set_setting as put
from .widgets import bar,button,heading

POOL = ThreadPoolExecutor(max_workers=3,thread_name_prefix="setup")
atexit.register(POOL.shutdown,wait=False,cancel_futures=True)
STEPS = ("欢迎","运行环境","模型工人","第一个任务组","完成")
INSTALL = {
    "codex":("Codex CLI","OpenAI 的编程助手命令行，用 ChatGPT 会员或 API Key。",
             "点「安装工作台托管版」；也可以安装 Node.js 后运行 npm install -g @openai/codex","https://github.com/openai/codex"),
    "kimi":("Kimi Code","月之暗面的编程助手命令行，用 Kimi 会员登录。",
            "点「安装工作台托管版」；也可以按 Kimi Code 官网的说明安装","https://www.kimi.com/code"),
    "agy":("Antigravity CLI","Google 的智能体命令行，用 Google 账号或 Gemini API Key。",
           "点「安装工作台托管版」；也可以按 Antigravity 官网的说明安装命令行工具 agy","https://antigravity.google"),
}


def adapter_install(backend):
    from .adapters import get
    a = get(backend)
    if not a:
        return backend,"","",""
    return a["name"],a["about"],a["install"] or "按该工具官网的说明安装",a["homepage"] or "https://github.com"


def needed(db):
    """Show the wizard on a fresh data folder; existing set-ups are marked as done silently."""
    if db.execute("SELECT 1 FROM settings WHERE key='onboarded'").fetchone():
        return False
    used = db.execute("""SELECT (SELECT count(*) FROM projects WHERE flow_key!='local_demo')
                         + (SELECT count(*) FROM workers WHERE backend!='script' AND role!='DISABLED')
                         + (SELECT count(*) FROM stage_runs r JOIN workers w ON w.id=r.worker WHERE w.backend!='script')""").fetchone()[0]
    if used:
        put(db,"onboarded","existing")
        return False
    return True


def card():
    frame = QFrame()
    frame.setObjectName("card")
    box = QVBoxLayout(frame)
    box.setContentsMargins(16,14,16,14)
    box.setSpacing(6)
    return frame,box


def label(text, kind=None, wrap=True):
    item = QLabel(text)
    item.setWordWrap(wrap)
    item.setTextFormat(Qt.TextFormat.PlainText)
    if kind:
        item.setObjectName(kind)
    return item


class WorkerCard(QFrame):
    """One backend: found or not, how to install, login state, log in, test, enable."""

    def __init__(self, wizard, worker):
        super().__init__()
        self.setObjectName("card")
        self.wizard,self.worker_id = wizard,worker["id"]
        self.backend = worker["backend"]
        from .assignments import worker_engine
        self.program_backend = worker_engine(self.backend)
        title,about,install,url = INSTALL.get(self.backend) or adapter_install(self.backend)
        box = QVBoxLayout(self)
        box.setContentsMargins(16,12,16,12)
        box.setSpacing(6)
        self.title = label(f"{title}　·　{worker['name']}","section")
        box.addWidget(self.title)
        box.addWidget(label(about,"muted"))
        self.state = label("")
        box.addWidget(self.state)
        self.advice = label("","muted")
        box.addWidget(self.advice)
        self.install = install
        self.url = url
        self.progress = QProgressBar()
        self.progress.setRange(0,0)
        self.progress.setMaximumHeight(5)
        self.progress.hide()
        box.addWidget(self.progress)
        self.enable = QCheckBox("启用这个工人（参与自动派单）")
        self.enable.toggled.connect(self.toggle)
        from . import toolchain
        entry,asset = toolchain.spec(self.program_backend)
        self.managed = (entry,asset) if asset else None
        self.install_button = button(f"安装工作台托管版 {entry['name']} {entry['version']}" if asset else "",self.install_managed,True)
        self.installing = None
        self.locate_button = button("选择已安装的程序…",self.locate)
        self.site_button = button("安装说明",lambda:QDesktopServices.openUrl(QUrl(self.url)))
        self.login_button = button("登录…",self.login)
        self.check_button = button("重新检查",lambda:self.check(False))
        self.test_button = button("测试连接",lambda:self.check(True),True)
        self.accounts_button = button("账号与连接…",self.accounts)
        row = QHBoxLayout()
        for b in (self.install_button,self.locate_button,self.site_button,self.login_button,self.check_button,self.accounts_button):
            row.addWidget(b)
        row.addStretch()
        row.addWidget(self.test_button)
        box.addLayout(row)
        box.addWidget(self.enable)
        self.future = None
        self.check(False, detect_only=True)

    def row(self):
        return self.wizard.w.db.execute("SELECT * FROM workers WHERE id=?",(self.worker_id,)).fetchone()

    def found(self):
        w = self.row()
        return executable(w["backend"],w["executable"])

    def install_managed(self):
        from . import toolchain
        entry,asset = self.managed
        algorithm,_ = toolchain.checksum(asset)
        if QMessageBox.question(self,"安装托管版",
                f"从官方发布地址下载 {asset['file']}（约 {asset['size']/1048576:.0f} MB，来源 {toolchain.source(asset)}），"
                f"核对大小和 {algorithm.upper().replace('SHA','SHA-')} 指纹后装进工作台自己的工具目录：\n{toolchain.root()}\n\n"
                f"装好后 {entry['name']} 工人都使用这一份，不再使用这台电脑上其他位置的版本"
                f"（这个工人原来手动选的程序路径会清除）。登录不受影响。继续吗？")!=QMessageBox.StandardButton.Yes:
            return
        self.install_button.setEnabled(False)
        self.progress.show()
        self.advice.setText(f"正在下载并校验 {asset['file']}…")
        self.installing = POOL.submit(toolchain.install,self.program_backend)
        QTimer.singleShot(500,self.installed)

    def installed(self):
        if self.installing is None:
            return
        if not self.installing.done():
            QTimer.singleShot(500,self.installed)
            return
        future,self.installing = self.installing,None
        self.progress.hide()
        self.install_button.setEnabled(True)
        try:
            found = future.result()
        except (OSError,ValueError) as exc:
            self.advice.setText(f"没有装上：{exc}。可以稍后重试，或下载同一个文件后用 game-loop-studio tools install {self.program_backend} --from <文件>")
            return
        self.wizard.w.db.execute("UPDATE workers SET executable='' WHERE id=?",(self.worker_id,))
        self.advice.setText(f"已安装 {found['version']}，下面做一次命令执行测试")
        self.check(True)

    def locate(self):
        path,_ = QFileDialog.getOpenFileName(self,"选择程序","","程序 (*.exe)")
        if path:
            self.wizard.w.db.execute("UPDATE workers SET executable=? WHERE id=?",(path,self.worker_id))
            self.check(False)

    def login(self):
        try:
            row = self.row()
            db = self.wizard.w.db
            account = accounts.load(db,row["account"]) if row["account"] else None
            steps = accounts.open_login(db,row,account)
        except (ValueError,OSError) as exc:
            QMessageBox.warning(self,"登录",str(exc))
            return
        self.advice.setText("已打开登录窗口：\n"+"\n".join(f"{n}. {s}" for n,s in enumerate(steps,1)))

    def accounts(self):
        from .account_ui import AccountDialog
        AccountDialog(self.wizard.w,self.worker_id).exec()
        self.check(False)

    def toggle(self, on):
        w = self.row()
        role = "PRIMARY" if on else "DISABLED"
        if w["role"]!=role:
            self.wizard.w.db.execute("UPDATE workers SET role=? WHERE id=?",(role,self.worker_id))
            self.wizard.w.refresh()

    def check(self, call, *, detect_only=False):
        if self.future is not None:
            return
        path = self.found()
        worker = self.row()
        info = accounts.support(self.backend)
        needs_account = accounts.needs_account(worker)
        from . import toolchain
        self.install_button.setVisible(bool(self.managed) and toolchain.installed(self.program_backend) is None)
        for b in (self.login_button,self.test_button,self.accounts_button):
            b.setVisible(bool(path))
        if info.get("required") and "oauth" not in info["kinds"]:
            self.login_button.hide()
        self.test_button.setEnabled(not needs_account)
        self.site_button.setVisible(not path)
        self.enable.setEnabled(bool(path) and not needs_account)
        self.enable.blockSignals(True)
        self.enable.setChecked(worker["role"]!="DISABLED")
        self.enable.blockSignals(False)
        if not path:
            self.state.setText("✗ 没有在这台电脑上找到可执行的程序")
            self.advice.setText(f"安装方法：{self.install}。装好后点「重新检查」，也可点「选择已安装的程序」指定原生 .exe。"
                                "不用的话可以跳过，以后在「工人与额度」里添加。")
            self.wizard.status[self.worker_id] = "missing"
            return
        from .widgets import breakable
        self.state.setText(f"✓ 已找到：{breakable(path)}")
        if needs_account:
            self.advice.setText(info["system"])
            self.wizard.status[self.worker_id] = "auth"
            return
        if detect_only:
            self.advice.setText("进入「模型工人」时检查登录，不调用模型。")
            return
        self.advice.setText("正在检查登录…" if not call else
                            "正在测试命令执行和文件读写…" if self.backend in accounts.WORKING_TEST else "正在测试模型回件…")
        self.progress.show()
        self.wizard.status.pop(self.worker_id,None)
        for b in (self.login_button,self.locate_button,self.check_button,self.test_button,self.accounts_button):
            b.setEnabled(False)
        self.future = POOL.submit(accounts.test,self.wizard.w.home,self.worker_id,call=call)
        self.wizard.watch(self)

    def finish(self):
        future,self.future = self.future,None
        self.progress.hide()
        for b in (self.login_button,self.locate_button,self.check_button,self.test_button,self.accounts_button):
            b.setEnabled(True)
        try:
            steps,(verdict,meaning,advice) = future.result()
        except (ValueError,OSError) as exc:
            steps,(verdict,meaning,advice) = [],("error",str(exc),"")
        login = next((detail for name,ok,detail in steps if name=="登录"),"")
        lines = [f"{'✓' if verdict in ('ok','login') else '⚠' if verdict in ('quota','network','unknown') else '✗'} {meaning}"]
        if login and login not in meaning:
            lines.append("登录："+login)
        if advice:
            lines.append("下一步："+advice)
        elif verdict=="login":
            lines.append("下一步：点「测试连接」验证模型实际能否应答。")
        elif verdict=="ok" and not self.enable.isChecked():
            lines.append("下一步：勾选「启用这个工人」让它参与派单")
        self.advice.setText("\n".join(lines))
        self.wizard.status[self.worker_id] = verdict


class SetupWizard(QDialog):
    def __init__(self, window):
        super().__init__(window)
        self.w = window
        self.status = {}
        self.cards = []
        self.setWindowTitle("开始使用 Game Loop Studio")
        self.resize(980,700)
        self.setMinimumSize(820,580)
        outer = QHBoxLayout(self)
        outer.setContentsMargins(0,0,0,0)
        outer.setSpacing(0)
        side = QFrame()
        side.setObjectName("sidebar")
        side.setFixedWidth(210)
        rail = QVBoxLayout(side)
        rail.setContentsMargins(18,22,12,18)
        brand = QLabel("开始使用")
        brand.setObjectName("brand")
        rail.addWidget(brand)
        rail.addSpacing(10)
        self.rail = QListWidget()
        self.rail.setStyleSheet("QListWidget{background:transparent;border:0}QListWidget::item{color:%s;padding:9px 8px}"
                                "QListWidget::item:selected{background:%s;color:%s}" % (theme.T["nav_text"],theme.T["nav_sel"],theme.T["nav_active"]))
        for n,name in enumerate(STEPS,1):
            self.rail.addItem(QListWidgetItem(f"{n}　{name}"))
        self.rail.currentRowChanged.connect(self.go)
        rail.addWidget(self.rail,1)
        outer.addWidget(side)
        right = QVBoxLayout()
        right.setContentsMargins(26,22,26,18)
        self.stack = QStackedWidget()
        right.addWidget(self.stack,1)
        self.back = button("上一步",lambda:self.rail.setCurrentRow(self.rail.currentRow()-1))
        self.skip = button("以后再说",self.later)
        self.next = button("下一步",self.forward,True)
        right.addLayout(bar(self.skip,None,self.back,self.next))
        outer.addLayout(right,1)
        self.timer = QTimer(self)
        self.timer.timeout.connect(self.poll)
        for build in (self.welcome,self.environment,self.workers,self.first_group,self.summary):
            self.stack.addWidget(self.scrolled(build()))
        self.rail.setCurrentRow(0)

    def scrolled(self, widget):
        area = QScrollArea()
        area.setWidgetResizable(True)
        area.setWidget(widget)
        return area

    def page(self, title, intro):
        host = QWidget()
        box = QVBoxLayout(host)
        box.setContentsMargins(0,0,8,0)
        box.setSpacing(12)
        box.addWidget(heading(title))
        box.addWidget(label(intro,"muted"))
        return host,box

    # ---- pages ----
    def welcome(self):
        host,box = self.page("先跑一批，再接入 AI","工作台按流程派发任务，记录检查和返修结果，把需要你判断的工作集中到一起。"
                             "点「下一步」可以检查环境、配置模型，或先试试本地演练。")
        demo = self.w.db.execute("SELECT id FROM projects WHERE flow_key='local_demo' AND archived IS NULL").fetchone()
        if demo:
            frame,inner = card()
            inner.addWidget(label("本地演练 · 无需账号","section"))
            inner.addWidget(label("打开任务板，点「开始派单」。看一件直接通过，一件返修一次，最后一件等你签收。"))
            self.demo_button = button("打开演练任务板",lambda:self.show_demo(demo[0]),True)
            inner.addLayout(bar(self.demo_button,None))
            box.addWidget(frame)
        frame,inner = card()
        inner.addWidget(label("三层结构","section"))
        inner.addWidget(label("项目（一款游戏，例如纸上花园）› 任务组（项目里的一批工作，例如 ICON-A，各有一套流程和任务板）"
                              " › 工作项（任务板上的每一行）。"))
        box.addWidget(frame)
        box.addWidget(label("选一个喜欢的外观（以后可在 设置 → 应用 → 外观 更换）：","section"))
        from .appearance_ui import ThemeCard
        grid_host = QWidget()
        from .widgets import FlowLayout
        grid = FlowLayout(grid_host)
        self.theme_cards = {}
        for n,key in enumerate([*theme.names(),theme.AUTO]):
            c = ThemeCard(key)
            c.setFixedSize(214,192)
            c.setChecked(key==theme.chosen)
            c.clicked.connect(lambda _=False,k=key:self.pick_theme(k))
            self.theme_cards[key] = c
            grid.addWidget(c)
        box.addWidget(grid_host)
        box.addStretch()
        return host

    def show_demo(self, pid):
        """Navigate only. Dispatch stays an explicit choice, even for a modified demo."""
        self.w.project_list(pid)
        self.w.tabs.setCurrentIndex(0)
        self.w.reset_board_filters()
        put(self.w.db, "onboarded", "demo")
        self.accept()
        self.w.notice("已打开本地演练。点「开始派单」运行示例，稍后可在设置里重新打开向导。", 12000)

    def pick_theme(self, key):
        put(self.w.db,"ui_theme",key)
        self.w.retheme(key)
        for k,c in self.theme_cards.items():
            c.setChecked(k==key)
            c.update()
        self.rail.setStyleSheet("QListWidget{background:transparent;border:0}QListWidget::item{color:%s;padding:9px 8px}"
                                "QListWidget::item:selected{background:%s;color:%s}" % (theme.T["nav_text"],theme.T["nav_sel"],theme.T["nav_active"]))
        if hasattr(self.w,"theme_cards"):
            for k,c in self.w.theme_cards.items():
                c.setChecked(k==key)

    def environment(self):
        host,box = self.page("运行环境","本地演练需要 Windows 桌面和可写的数据目录。安装版自带 Python。使用在线模型时才需要连接服务商。")
        self.env_list = QLabel()
        self.env_list.setWordWrap(True)
        self.env_list.setTextFormat(Qt.TextFormat.PlainText)
        frame,inner = card()
        inner.addWidget(self.env_list)
        box.addWidget(frame)
        self.net_label = label("网络：还没有检测。点「检测网络」测试能否连上 OpenAI 与 Google（Kimi 在登录测试时确认）。","muted")
        self.net_button = button("检测网络",self.test_network)
        box.addWidget(self.net_label)
        box.addLayout(bar(self.net_button,None))
        box.addStretch()
        self.refresh_environment()
        return host

    def refresh_environment(self):
        home = Path(self.w.home)
        free = shutil.disk_usage(home).free/1024**3
        writable = True
        try:
            probe = home/".write-test"
            probe.write_text("ok")
            probe.unlink()
        except OSError:
            writable = False
        from .chrome import native
        rows = [
            ("Windows 桌面",sys.platform=="win32",platform.platform(),"需要在已登录的 Windows 桌面里运行"),
            ("Python",(3,12)<=sys.version_info<(3,15),platform.python_version(),"需要 Python 3.12 至 3.14；安装包已自带"),
            ("界面组件",True,"PySide6 已就绪",""),
            ("数据目录",writable,f"{home.resolve()}　可用 {free:.1f} GB",
             "数据目录不可写：换一个有权限的位置，或以当前用户身份运行" if not writable else
             ("可用空间低于 5 GB，制作类任务的交付文件较大，建议清理磁盘" if free<5 else "")),
            ("窗口外观",True,"自定义标题栏" if native() else "系统标题栏",""),
        ]
        lines = []
        for name,ok,detail,fix in rows:
            lines.append(f"{'✓' if ok else '✗'} {name}　{detail}")
            if fix and (not ok or "建议" in fix):
                lines.append("　　→ "+fix)
        self.env_list.setText("\n".join(lines))

    def test_network(self):
        from .health import checks
        self.net_label.setText("正在检测网络…")
        self.net_button.setEnabled(False)
        workers = [dict(r) for r in self.w.db.execute("SELECT * FROM workers")]
        self.net_future = POOL.submit(checks,self.w.home,workers,True)
        self.timer.start(300)

    def workers(self):
        host,box = self.page("模型工人","工人是真正干活的 AI 命令行工具。工作台使用你在这台电脑上已经安装、已经登录的工具，用你自己的订阅额度，"
                             "不保存账号密码。至少接入一个模型工人才能执行制作和复核；本地脚本工人已就绪，负责机械校验。")
        for row in self.w.db.execute("SELECT * FROM workers WHERE backend!='script' AND backend!='gemini' ORDER BY id"):
            c = WorkerCard(self,row)
            self.cards.append(c)
            box.addWidget(c)
        box.addWidget(label("换账号或额度池（OAuth / API Key）随时可以在「工人与额度 → 账号与连接」里做。","muted"))
        box.addWidget(self.other_tools(box))
        box.addStretch()
        return host

    def other_tools(self, box):
        """Every other AI command line the adapters know about: installed ones can be added as workers right here."""
        from . import adapters
        frame,inner = card()
        inner.addWidget(label("其他 AI 命令行","section"))
        inner.addWidget(label("下面的工具通过适配器接入：Claude Code、Gemini CLI、Qwen Code、Grok、OpenCode、Cursor、GitHub Copilot 等。"
                              "已安装的可以直接添加为工人；没列出的工具可以在「设置 → 调度 → 工人适配器」导入或照模板编写。","muted"))
        used = {r[0] for r in self.w.db.execute("SELECT DISTINCT backend FROM workers")}
        for adapter in sorted(adapters.load(self.w.home).values(),key=lambda a:a["name"].lower()):
            found = adapters.prefix(adapter)
            row = QHBoxLayout()
            state = ("✓ 已安装" if found else "· 未安装") + ("，已有工人" if adapter["id"] in used else "")
            text = label(f"{adapter['name']}　{state}　{adapters.describe(adapter).split('，')[0]}")
            row.addWidget(text,1)
            if found:
                add = button("添加为工人",lambda _=False,a=adapter:self.add_tool(a,box),adapter["id"] not in used)
                row.addWidget(add)
            elif adapter["homepage"]:
                row.addWidget(button("安装说明",lambda _=False,u=adapter["homepage"]:QDesktopServices.openUrl(QUrl(u))))
            inner.addLayout(row)
        return frame

    def add_tool(self, adapter, box):
        from .worker_ui import new_worker
        before = {r[0] for r in self.w.db.execute("SELECT id FROM workers")}
        message = new_worker(self.w,adapter["id"])
        added = [r for r in self.w.db.execute("SELECT * FROM workers ORDER BY id") if r["id"] not in before]
        for row in added:
            c = WorkerCard(self,row)
            self.cards.append(c)
            box.insertWidget(len(self.cards)+1,c)
        if message:
            self.w.notice(message)

    def watch(self, card_widget):
        self.timer.start(300)

    def poll(self):
        busy = False
        for c in self.cards:
            if c.future is not None:
                if c.future.done():
                    c.finish()
                    if self.rail.currentRow()==len(STEPS)-1:
                        self.refresh_summary()
                else:
                    busy = True
        future = getattr(self,"net_future",None)
        if future is not None:
            if future.done():
                self.net_future = None
                self.net_button.setEnabled(True)
                try:
                    rows = [values for _,values in future.result() if values[0]=="网络"]
                    good = ("可达","正常","已设置","直连")
                    lines = [f"{'✓' if values[2] in good else '✗'} {values[1]}　{values[3]}" for values in rows]
                    bad = any(values[2] not in (*good,"未检测") for values in rows)
                    self.net_label.setText("\n".join(lines)+("\n→ 连不上时检查网络或代理设置；公司网络可能需要在系统代理里配置" if bad else ""))
                except Exception as exc:
                    self.net_label.setText("网络检测没有完成："+str(exc))
            else:
                busy = True
        if not busy:
            self.timer.stop()

    def first_group(self):
        host,box = self.page("第一个任务组","任务组是一批按同一套流程推进的工作。可以先用不消耗额度的「本地演练」看一遍完整流程，"
                             "也可以直接从模板新建一个真实任务组。")
        frame,inner = card()
        available = self.w.db.execute("SELECT 1 FROM projects WHERE flow_key='local_demo' AND archived IS NULL").fetchone()
        inner.addWidget(label("本地演练（已载入）" if available else "本地演练", "section"))
        inner.addWidget(label("三个示例工作项只用本地脚本：一件直接通过，一件返修一次，一件等你签收。"
                              "选中本地演练任务组，回到任务板点「开始派单」即可观察。"))
        box.addWidget(frame)
        frame,inner = card()
        inner.addWidget(label("新建真实任务组","section"))
        inner.addWidget(label("选择所属项目、任务组名称和流程模板。模板附带可编辑的示例任务书；还不确定流程时选「先不定流程」，拆分任务书后再按推荐换上。"
                              "新任务组默认暂停，确认任务书后再开始派单。"))
        self.group_note = label("","muted")
        inner.addWidget(self.group_note)
        inner.addLayout(bar(button("新建任务组…",self.new_group,True),None))
        box.addWidget(frame)
        box.addStretch()
        return host

    def new_group(self):
        message = self.w.new_group()
        if message:
            self.group_note.setText("✓ "+message)

    def summary(self):
        host,box = self.page("完成","下面是这台电脑的准备情况。没完成的项目可以之后再做，入口都写在旁边。")
        self.summary_text = QLabel()
        self.summary_text.setWordWrap(True)
        self.summary_text.setTextFormat(Qt.TextFormat.PlainText)
        frame,inner = card()
        inner.addWidget(self.summary_text)
        box.addWidget(frame)
        from . import tray
        back,back_box = card()
        back_box.addWidget(label("后台运行","section"))
        back_box.addWidget(label("派单在后台进行，窗口可以收进系统托盘；有事要你处理时托盘会弹出通知。以后可在 设置 → 应用 → 运行行为 修改。"))
        self.close_choice = QComboBox()
        for key,text in tray.CLOSE_MODES:
            self.close_choice.addItem(text,key)
        saved = tray.setting(self.w.db,"close_mode")
        self.close_choice.setCurrentIndex(max(0,self.close_choice.findData(saved or ("tray" if self.w.tray_ui.available else "stop"))))
        back_box.addWidget(label("关闭窗口时："))
        back_box.addWidget(self.close_choice)
        login_action = "并恢复已开启组派单" if tray.resume_on_login(self.w.db) else "，手动启动派单"
        self.autostart = QCheckBox("登录 Windows 后打开工作台、收在托盘"+login_action)
        self.autostart.setToolTip("可在「设置 → 应用 → 运行行为」单独选择是否恢复已开启组派单。")
        self.autostart.setChecked(tray.autostart_state(self.w.home)[0])
        self.autostart.setVisible(tray.autostart_supported())
        back_box.addWidget(self.autostart)
        box.addWidget(back)
        self.open_guide = QCheckBox("完成后打开使用指南的「快速开始」")
        self.open_guide.setChecked(True)
        box.addWidget(self.open_guide)
        box.addStretch()
        return host

    def refresh_summary(self):
        db = self.w.db
        lines = []
        class Names(dict):
            def __missing__(self, backend):
                return accounts.backend_name(backend)
        names = Names(codex="Codex",kimi="Kimi Code",agy="Antigravity")
        enabled = 0
        for row in db.execute("SELECT * FROM workers WHERE backend!='script' AND backend!='gemini' ORDER BY id"):
            state = self.status.get(row["id"])
            on = row["role"]!="DISABLED"
            enabled += on
            if state=="missing":
                lines.append(f"· {names[row['backend']]}：未安装（可选）")
            elif state=="ok":
                lines.append(f"✓ {names[row['backend']]}：连接正常" + ("，已启用" if on else "，未启用 → 工人与额度里改为主力即可"))
            elif state=="login":
                lines.append(f"· {names[row['backend']]}：已确认登录，尚未测试模型调用 → 模型工人 → 测试连接")
            elif state in ("auth",):
                lines.append(f"✗ {names[row['backend']]}：需要登录 → 工人与额度 → 账号与连接")
            elif state=="quota":
                lines.append(f"⚠ {names[row['backend']]}：额度已用完 → 账号与连接里换账号或 API Key")
            elif state:
                lines.append(f"⚠ {names[row['backend']]}：{state} → 账号与连接里测试连接查看原因")
            else:
                lines.append(f"· {names[row['backend']]}：未检查")
        lines.insert(0,"✓ 本地脚本工人：就绪")
        if not enabled:
            lines.append("⚠ 还没有启用模型工人：制作与复核阶段会停在队列，任务板会提示「需配置工人」")
        groups = db.execute("SELECT count(*) FROM projects").fetchone()[0]
        lines.append(f"✓ 任务组：{groups} 个（在顶部「项目 › 任务组」切换）")
        lines.append(f"· 外观：{theme.THEMES[theme.current]['label']}" + ("（跟随系统）" if theme.chosen==theme.AUTO else ""))
        lines.append(f"· 数据目录：{Path(self.w.home).resolve()}")
        self.summary_text.setText("\n".join(lines))

    # ---- navigation ----
    def go(self, index):
        if index<0:
            return
        self.stack.setCurrentIndex(index)
        self.back.setEnabled(index>0)
        last = index==len(STEPS)-1
        self.next.setText("开始使用" if last else "下一步")
        self.skip.setVisible(not last)
        if index==1:
            self.refresh_environment()
        if index==2 and not getattr(self, "checked_workers", False):
            self.checked_workers = True
            for worker in self.cards:
                worker.check(False)
        if last:
            self.refresh_summary()

    def forward(self):
        index = self.rail.currentRow()
        if index<len(STEPS)-1:
            self.rail.setCurrentRow(index+1)
            return
        put(self.w.db,"onboarded","done")
        self.w.set_close_mode(self.close_choice.currentData())
        from . import tray
        if tray.autostart_supported():
            try:
                if self.autostart.isChecked()!=tray.autostart_state(self.w.home)[0]:
                    tray.set_autostart(self.w.home,self.autostart.isChecked())
            except (OSError,ValueError) as exc:
                self.w.notice("开机自启动没有设置："+str(exc),10000,"⚠ ")
        self.accept()
        if self.open_guide.isChecked():
            self.w.open_guide("start")
        self.w.notice("准备完成，可以开始了。随时可在「设置 → 应用 → 首次使用向导」重新打开向导")

    def later(self):
        put(self.w.db,"onboarded","skipped")
        self.reject()
        self.w.notice("已跳过向导。随时可在「设置 → 应用 → 首次使用向导」重新打开")

    def done(self, result):
        self.timer.stop()
        super().done(result)


def run(window):
    SetupWizard(window).exec()

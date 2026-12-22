"""账号与连接：给工人换账号（额度池）、登录、填 API Key，并一键测试连接。"""
import atexit
from concurrent.futures import ThreadPoolExecutor
import time

from PySide6.QtCore import QTimer,Qt
from PySide6.QtWidgets import (QButtonGroup,QComboBox,QDialog,QDialogButtonBox,QFormLayout,QFrame,QHBoxLayout,QLabel,
    QLineEdit,QListWidget,QListWidgetItem,QMessageBox,QProgressBar,QRadioButton,QVBoxLayout)

from . import accounts,motion
from .assignments import cooldown_reason
from .widgets import bar,button,heading

POOL = ThreadPoolExecutor(max_workers=2,thread_name_prefix="account-test")
atexit.register(POOL.shutdown,wait=False,cancel_futures=True)
VERDICT_TITLES = {"ok":"✓ 连接正常","login":"✓ 登录已确认","quota":"⚠ 额度已用完","auth":"✖ 需要登录","network":"⚠ 网络问题",
                  "missing":"✖ 找不到程序","error":"✖ 调用失败","unknown":"· 登录状态未知"}


class NewAccountDialog(QDialog):
    def __init__(self, parent, backend):
        super().__init__(parent)
        self.backend = backend
        support = accounts.support(backend)
        self.setWindowTitle(f"新增 {accounts.backend_name(backend)} 账号")
        self.setMinimumWidth(520)
        box = QVBoxLayout(self)
        form = QFormLayout()
        self.label = QLineEdit()
        self.label.setPlaceholderText("例如「工作室账号」「个人 Plus」「备用 Key」")
        form.addRow("名称",self.label)
        self.kinds = QButtonGroup(self)
        kind_row = QHBoxLayout()
        for kind in support["kinds"]:
            radio = QRadioButton(accounts.KIND_NAMES[kind])
            radio.setProperty("kind",kind)
            self.kinds.addButton(radio)
            kind_row.addWidget(radio)
        kind_row.addStretch()
        self.kinds.buttons()[0].setChecked(True)
        form.addRow("方式",kind_row)
        self.region = QComboBox()
        for key,label in accounts.REGIONS.items():
            self.region.addItem(label,key)
        if backend=="kimi":
            form.addRow("地区",self.region)
        self.key = QLineEdit()
        self.key.setEchoMode(QLineEdit.EchoMode.Password)
        self.key.setPlaceholderText("粘贴你的 API Key；只保存在本机，并用 Windows 数据保护加密")
        self.key_row = ("API Key",self.key)
        form.addRow(*self.key_row)
        box.addLayout(form)
        self.about = QLabel()
        self.about.setWordWrap(True)
        self.about.setObjectName("muted")
        box.addWidget(self.about)
        self.error = QLabel()
        self.error.setObjectName("error")
        self.error.setWordWrap(True)
        self.error.hide()
        box.addWidget(self.error)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok|QDialogButtonBox.StandardButton.Cancel)
        buttons.button(QDialogButtonBox.StandardButton.Ok).setText("添加")
        buttons.button(QDialogButtonBox.StandardButton.Ok).setObjectName("primary")
        buttons.button(QDialogButtonBox.StandardButton.Cancel).setText("取消")
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        box.addWidget(buttons)
        self.kinds.buttonToggled.connect(lambda *_:self.sync())
        self.sync()

    def kind(self):
        return self.kinds.checkedButton().property("kind")

    def sync(self):
        api = self.kind()=="api_key"
        self.key.setVisible(api)
        form = self.layout().itemAt(0).layout()
        label = form.labelForField(self.key)
        if label:
            label.setVisible(api)
        self.about.setText(accounts.support(self.backend)[self.kind()]+
                           ("\n添加后点「登录 / 重新登录」完成登录，再点「测试连接」。" if not api else "\n添加后可直接点「测试连接」。"))

    def values(self):
        return dict(kind=self.kind(),label=self.label.text(),region=self.region.currentData() if self.backend=="kimi" else "",
                    api_key=self.key.text())


class AccountDialog(QDialog):
    """Pick the account a worker uses, log in, and test the connection."""

    def __init__(self, window, worker_id):
        super().__init__(window)
        self.w,self.worker_id = window,worker_id
        self.future = None
        self.worker = self.load_worker()
        backend = self.worker["backend"]
        name = accounts.backend_name(backend)
        self.setWindowTitle(f"账号与连接 · {self.worker['name']}")
        self.resize(760,540)
        box = QVBoxLayout(self)
        box.addWidget(heading(self.worker["name"] if self.worker["name"]==name else f"{self.worker['name']} · {name}"))
        intro = QLabel("工人用哪个账号就消耗哪个账号的额度。额度用完时，新增或选另一个账号，点「设为这个工人的账号」，再「测试连接」。")
        intro.setWordWrap(True)
        intro.setObjectName("muted")
        box.addWidget(intro)
        self.current = QLabel()
        self.current.setObjectName("section")
        box.addWidget(self.current)
        self.list = QListWidget()
        self.list.setMinimumHeight(96)
        self.list.setMaximumHeight(190)
        self.list.currentRowChanged.connect(lambda *_:self.describe())
        box.addWidget(self.list)
        self.about = QLabel()
        self.about.setWordWrap(True)
        self.about.setObjectName("muted")
        box.addWidget(self.about)
        self.use_button = button("设为这个工人的账号",self.guard(self.use),True)
        self.login_button = button("登录 / 重新登录",self.guard(self.login))
        self.device_button = button("用设备码登录",self.guard(lambda:self.login(device=True)))
        self.add_button = button("新增账号…",self.guard(self.add))
        self.remove_button = button("删除账号",self.guard(self.remove))
        box.addLayout(bar(self.use_button,self.login_button,self.device_button,None,self.add_button,self.remove_button))
        # Connection test
        self.panel = QFrame()
        self.panel.setObjectName("actionPanel")
        panel = QVBoxLayout(self.panel)
        panel.setContentsMargins(14,10,12,10)
        self.result_title = QLabel("测试连接时会用一次小工单验证回件" if self.worker["backend"] not in accounts.WORKING_TEST else
                                   "测试连接时会检查登录，并在独立目录验证命令执行和文件读写")
        self.result_title.setObjectName("section")
        self.result_title.setWordWrap(True)
        self.steps = QLabel()
        self.steps.setWordWrap(True)
        self.steps.setTextFormat(Qt.TextFormat.PlainText)
        self.hint = QLabel()
        self.hint.setWordWrap(True)
        self.progress = QProgressBar()
        self.progress.setRange(0,0)
        self.progress.setMaximumHeight(6)
        self.progress.hide()
        panel.addWidget(self.result_title)
        panel.addWidget(self.steps)
        panel.addWidget(self.hint)
        panel.addWidget(self.progress)
        box.addWidget(self.panel)
        box.addStretch(1)
        self.check_button = button("只查登录（不调用模型）",self.guard(lambda:self.run_test(False)))
        self.tools_button = button("测试命令执行",self.guard(lambda:self.run_test(True,tools=True)))
        self.tools_button.setVisible(False)    # 「测试连接」本身就是命令执行测试
        self.tools_button.setToolTip("做一次真实调用，让 Codex 在独立测试目录内运行命令并读写一个测试文件")
        self.test_button = button("测试连接",self.guard(lambda:self.run_test(True)),True)
        close = button("关闭",self.accept)
        box.addLayout(bar(self.check_button,None,close,self.tools_button,self.test_button))
        self.timer = QTimer(self)
        self.timer.timeout.connect(self.poll)
        self.fill()

    def guard(self, fn):
        def run():
            try:
                message = fn()
                if isinstance(message,str):
                    self.w.notice(message)
            except (ValueError,OSError) as exc:
                QMessageBox.warning(self,"账号与连接",str(exc))
            self.fill()
        return run

    def load_worker(self):
        return self.w.db.execute("SELECT * FROM workers WHERE id=?",(self.worker_id,)).fetchone()

    def fill(self):
        self.worker = self.load_worker()
        backend = self.worker["backend"]
        chosen = self.list.currentItem().data(Qt.ItemDataRole.UserRole) if self.list.currentItem() else "keep"
        self.list.blockSignals(True)
        self.list.clear()
        required = accounts.support(backend).get("required",False)
        rows = [(None,"未绑定账号" if required else accounts.KIND_NAMES["system"],"system","")]
        if required and self.worker["account"]:
            rows = []
        rows += [(r["id"],r["label"],r["kind"],r["state"]) for r in accounts.listing(self.w.db,backend)]
        for aid,label,kind,state in rows:
            mark = "  ✓ 正在使用" if self.worker["account"]==aid else ""
            status = {"ok":" · 上次测试正常","quota":" · 上次测试：额度用完","auth":" · 上次测试：需要登录"}.get(state,"")
            blocks = accounts.active_blocks(self.w.db,self.worker,aid)
            if blocks:
                from datetime import datetime
                status = " · "+"，".join(dict.fromkeys("需要登录" if b["kind"]=="AUTH_ERROR" else
                         "额度冷却至 "+datetime.fromtimestamp(b["until"]).strftime("%m-%d %H:%M") for b in blocks))
            text = (label if kind=="system" else f"{label}　·　{accounts.KIND_NAMES[kind]}")+status+mark
            item = QListWidgetItem(text)
            item.setData(Qt.ItemDataRole.UserRole,aid)
            self.list.addItem(item)
        target = self.worker["account"] if chosen=="keep" else chosen
        for n in range(self.list.count()):
            if self.list.item(n).data(Qt.ItemDataRole.UserRole)==target:
                self.list.setCurrentRow(n)
        self.list.blockSignals(False)
        cooldown = cooldown_reason(self.worker,time.time())
        self.current.setText("正在使用："+accounts.label_of(self.w.db,self.worker)
                             +("　·　已标记需要登录" if self.worker["auth_error"] else "")
                             +("　·　"+cooldown if cooldown else ""))
        self.describe()

    def selected(self):
        item = self.list.currentItem()
        aid = item.data(Qt.ItemDataRole.UserRole) if item else None
        return accounts.load(self.w.db,aid) if aid else None

    def describe(self):
        backend = self.worker["backend"]
        account = self.selected()
        kind = account["kind"] if account is not None else "system"
        info = accounts.support(backend)
        text = info[kind]
        if account is not None and account["kind"]=="api_key" and account["hint"]:
            text += f"　已保存的 Key：{account['hint']}"
        self.about.setText(text)
        in_use = (account["id"] if account is not None else None)==self.worker["account"]
        self.use_button.setEnabled(not in_use and (account is not None or not info.get("required")))
        api = account is not None and account["kind"]=="api_key"
        self.login_button.setVisible(not info.get("required") or "oauth" in info["kinds"])
        self.login_button.setEnabled(not api and (account is not None or not info.get("required")))
        self.login_button.setText("切换 Google 账号" if backend=="agy" and account is None else "登录 / 重新登录")
        self.device_button.setVisible(backend=="codex" and not api)
        self.remove_button.setEnabled(account is not None)
        self.add_button.setEnabled(bool(info.get("kinds")))

    def use(self):
        account = self.selected()
        label = accounts.assign(self.w.db,self.worker_id,account["id"] if account is not None else None)
        self.w.refresh()
        return f"{self.worker['name']} 已改用 {label}。建议点「测试连接」确认"

    def login(self, device=False):
        account = self.selected()
        if self.worker["backend"]=="agy" and account is None:
            if QMessageBox.question(self,"切换 Google 账号",
                    "Antigravity 的 Google 登录是整台电脑共用的：切换后，本机所有 Antigravity 工人和 Antigravity 桌面端都会改用新账号。继续吗？")!=QMessageBox.StandardButton.Yes:
                return None
        steps = accounts.open_login(self.w.db,self.worker,account,device=device)
        self.result_title.setText("已打开登录窗口，请按步骤完成：")
        self.steps.setText("\n".join(f"{n}. {s}" for n,s in enumerate(steps,1)))
        self.hint.setText("登录在服务商自己的页面完成，工作台不会看到你的密码。")
        motion.repolish(self.panel,ready=False)
        return "已打开登录窗口"

    def add(self):
        dialog = NewAccountDialog(self,self.worker["backend"])
        while dialog.exec()==QDialog.DialogCode.Accepted:
            try:
                aid = accounts.create(self.w.db,self.w.home,self.worker["backend"],executable_path=self.worker["executable"],
                                      **dialog.values())
            except (ValueError,OSError) as exc:
                dialog.error.setText(str(exc))
                dialog.error.show()
                continue
            self.fill()
            for n in range(self.list.count()):
                if self.list.item(n).data(Qt.ItemDataRole.UserRole)==aid:
                    self.list.setCurrentRow(n)
            kind = dialog.values()["kind"]
            return ("已添加账号。下一步：点「登录 / 重新登录」完成登录，然后「设为这个工人的账号」并测试" if kind=="oauth"
                    else "已添加 API Key 账号。下一步：「设为这个工人的账号」，然后点「测试连接」")
        return None

    def remove(self):
        account = self.selected()
        if account is None:
            return None
        if QMessageBox.question(self,"删除账号",f"删除账号「{account['label']}」？工作台不再使用它；"
                "它的登录文件夹保留在数据目录的 accounts 里，可手动删除。")!=QMessageBox.StandardButton.Yes:
            return None
        accounts.remove(self.w.db,account["id"])
        return f"已删除账号「{account['label']}」"

    def run_test(self, call, *, tools=None):
        if self.future is not None:
            return None
        checking_tools = tools if tools is not None else self.worker["backend"] in accounts.WORKING_TEST
        self.result_title.setText(("正在测试连接、命令执行和文件读写…" if checking_tools else "正在测试模型回件…")
                                  if call else "正在检查登录…")
        self.steps.setText("")
        self.hint.setText("")
        self.progress.show()
        self.test_button.setEnabled(False)
        self.check_button.setEnabled(False)
        self.tools_button.setEnabled(False)
        self.future = POOL.submit(accounts.test,self.w.home,self.worker_id,call=call,tools=tools)
        self.timer.start(300)
        return None

    def poll(self):
        if self.future is None or not self.future.done():
            return
        future,self.future = self.future,None
        self.timer.stop()
        self.progress.hide()
        self.test_button.setEnabled(True)
        self.check_button.setEnabled(True)
        self.tools_button.setEnabled(True)
        try:
            steps,(verdict,meaning,advice) = future.result()
        except (ValueError,OSError) as exc:
            steps,(verdict,meaning,advice) = [],("error",str(exc),"")
        self.result_title.setText(f"{VERDICT_TITLES.get(verdict,verdict)}：{meaning}")
        self.steps.setText("\n".join(f"{'✓' if ok else '✗' if ok is False else '·'} {name}　{detail}" for name,ok,detail in steps))
        self.hint.setText(("下一步：" + advice) if advice else "")
        motion.repolish(self.panel,ready=verdict not in ("ok","login"))
        self.w.refresh()
        self.fill()
        self.w.notice(f"{self.worker['name']}：{meaning}",8000,"✓ " if verdict=="ok" else "⚠ ")

    def done(self, result):
        self.timer.stop()
        super().done(result)


def open_for(window, worker_id):
    worker = window.db.execute("SELECT backend,name FROM workers WHERE id=?",(worker_id,)).fetchone()
    if not worker:
        raise ValueError("请先在列表中选中一名工人")
    if not accounts.support(worker["backend"]):
        raise ValueError("本地脚本工人不需要账号；请选择 Codex、Kimi Code 或 Antigravity 工人")
    AccountDialog(window,worker_id).exec()
    return None

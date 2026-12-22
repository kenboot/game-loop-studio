"""全局助手面板：从右侧滑出，边看任务板边对话。侧栏最上面的「问 Loop 助手」或 Ctrl+K 打开；出错的提示框、
「需你决定」里也能一键把眼前的内容交给它。"""
import atexit
import html
import time
from concurrent.futures import Future,ThreadPoolExecutor
from dataclasses import dataclass,field

from PySide6.QtCore import QTimer,Qt
from PySide6.QtGui import QKeySequence,QShortcut,QTextDocument
from PySide6.QtWidgets import (QFrame,QHBoxLayout,QLabel,QPlainTextEdit,QPushButton,QTextBrowser,QToolButton,QVBoxLayout,
    QWidget)

from . import assistant,motion
from .theme import T,icon,pixmap
from .widgets import FlowLayout,button,selected

WIDTH = 440
QUICK = ("这个任务组为什么不动了？","帮我看看当前的待决定事项该怎么处理","检查当前任务组的流程配置有没有问题",
         "最近有哪些失败或报错？原因是什么？")
POOL = ThreadPoolExecutor(max_workers=1,thread_name_prefix="assistant")
atexit.register(POOL.shutdown,wait=False,cancel_futures=True)


@dataclass
class Request:
    scope: dict
    cancel: dict = field(default_factory=dict)
    steps: list = field(default_factory=list)
    started: float = field(default_factory=time.monotonic)
    future: Future | None = None


def markdown_html(text):
    doc = QTextDocument()
    doc.setMarkdown(text)
    body = doc.toHtml()
    start,end = body.find("<body"),body.rfind("</body>")
    return body[body.find(">",start)+1:end] if start>=0 and end>start else html.escape(text)


class AssistantPanel(QFrame):
    def __init__(self, window):
        super().__init__(window)
        self.w = window
        self.setObjectName("assistantPanel")
        self.setFixedWidth(0)
        self.hide()
        self.history = assistant.recall(window.home)
        self.pending = {}
        self.group = None
        box = QVBoxLayout(self)
        box.setContentsMargins(16,14,16,14)
        box.setSpacing(10)
        head = QHBoxLayout()
        mark = QLabel()
        mark.setPixmap(pixmap("spark",T["accent"],20))
        head.addWidget(mark)
        title = QLabel(assistant.NAME)
        title.setObjectName("assistantTitle")
        head.addWidget(title)
        head.addStretch()
        clear = self.clear_button = QToolButton()
        clear.setText("新对话")
        clear.setToolTip("清空对话记录，重新开始")
        clear.clicked.connect(self.reset)
        setup = QToolButton()
        setup.setText("设置")
        setup.setToolTip("选择助手使用的模型：命令行工具或 API")
        setup.clicked.connect(self.open_settings)
        close = QToolButton()
        close.setIcon(icon("win_close",T["text2"],16))
        close.setToolTip("收起（Ctrl+K）")
        close.clicked.connect(self.toggle)
        for b in (clear,setup,close):
            b.setCursor(Qt.CursorShape.PointingHandCursor)
            head.addWidget(b)
        box.addLayout(head)
        self.provider = QLabel()
        self.provider.setObjectName("muted")
        self.provider.setWordWrap(True)
        box.addWidget(self.provider)
        self.view = QTextBrowser()
        self.view.setOpenExternalLinks(True)
        box.addWidget(self.view,1)
        self.quick = QWidget()
        flow = FlowLayout(self.quick,spacing=6)
        for text in QUICK:
            chip = QPushButton(text)
            chip.setObjectName("promptChip")
            chip.setCursor(Qt.CursorShape.PointingHandCursor)
            chip.clicked.connect(lambda _=False,t=text:self.ask(t))
            flow.addWidget(chip)
        box.addWidget(self.quick)
        self.status = QLabel()
        self.status.setObjectName("muted")
        self.status.setWordWrap(True)
        self.status.hide()
        box.addWidget(self.status)
        self.input = QPlainTextEdit()
        self.input.setPlaceholderText("问任何关于工作台的事：为什么卡住、某个决定怎么处理、流程该怎么改……（Ctrl+Enter 发送）")
        self.input.setFixedHeight(92)
        box.addWidget(self.input)
        send_row = QHBoxLayout()
        self.context_note = QLabel()
        self.context_note.setObjectName("muted")
        self.context_note.setWordWrap(True)
        send_row.addWidget(self.context_note,1)
        self.stop_button = button("停止",self.stop)
        self.stop_button.hide()
        self.send_button = button("发送",lambda:self.ask(),True)
        send_row.addWidget(self.stop_button)
        send_row.addWidget(self.send_button)
        box.addLayout(send_row)
        QShortcut(QKeySequence("Ctrl+Return"),self.input,activated=lambda:self.ask())
        self.timer = QTimer(self)
        self.timer.timeout.connect(self.poll)
        self.render()

    # ---- open / close ----
    def toggle(self):
        nav = getattr(self.w,"nav",None)
        if self.isVisible() and self.width()>0:
            motion.slide_value(self,float(self.width()),0.0,self.set_width,200,"_slide")
            QTimer.singleShot(220,self.hide)
            if nav is not None and getattr(self,"folded_nav",False):
                self.folded_nav = False
                nav.set_compact(False)
        else:
            if nav is not None and not nav.compact and nav.manual is None and self.w.width()<1700:
                self.folded_nav = True       # make room for the board on narrower windows
                nav.set_compact(True)
            self.show()
            self.refresh_provider()
            self.update_context()
            motion.slide_value(self,float(max(0,self.width())),float(WIDTH),self.set_width,220,"_slide")
            self.input.setFocus()

    def set_width(self, value):
        try:
            self.setFixedWidth(int(value))
        except RuntimeError:
            pass

    def open_with(self, question, focus=None):
        if not self.isVisible() or self.width()==0:
            self.toggle()
        self.ask(question,focus)

    def open_settings(self):
        self.w.tabs.setCurrentIndex(5)
        leaf = self.w.settings.pages.get("全局助手")
        if leaf:
            self.w.settings.tree.setCurrentItem(leaf)

    def refresh_provider(self):
        self.provider.setText("使用："+assistant.describe(self.w.db)+"　·　只读：能看工作台的数据、流程、日志和程序源码，不会改动任何东西")

    def update_context(self):
        row = self.w.db.execute("SELECT created FROM projects WHERE id=?",(self.w.pid,)).fetchone()
        self.group = (self.w.pid,row["created"]) if row else None
        self.context_note.setText(f"当前：{self.w.project_title()}")
        self.show_progress()

    @property
    def future(self):
        request = self.pending.get(self.group)
        return request.future if request else None

    # ---- conversation ----
    def reset(self):
        if self.pending:
            return
        self.history = []
        assistant.forget(self.w.home)
        self.render()

    def ask(self, question=None, focus=None):
        if not self.group or self.group in self.pending:
            return
        question = (question if question is not None else self.input.toPlainText()).strip()
        if not question:
            return
        if focus is None:
            focus = self.w.assistant_focus()
        scope = {"group_id":self.group[0],"group_created":self.group[1],"group_title":self.w.project_title()}
        if self.w.tabs.currentIndex()==1 and self.w.decision_id:
            row = self.w.decision_rows.get(selected(self.w.queue))
            if row and row["decision_id"]==self.w.decision_id:
                scope["subject"] = f"{row['external_id']} · {row['title']}（决定 #{self.w.decision_id}）"
        self.input.clear()
        # Only completed exchanges in this group belong in a follow-up prompt.
        scoped = [m for m in self.history if (m.get("group_id"),m.get("group_created"))==self.group]
        past = []
        for previous,reply in zip(scoped,scoped[1:]):
            if previous["role"]=="user" and reply["role"]=="assistant" and not reply.get("error"):
                past.extend((previous,reply))
        self.history.append({"role":"user","content":question,**scope})
        assistant.remember(self.w.home,"user",question,**scope)
        request = self.pending[self.group] = Request(scope)
        # A transport may block until its timeout after cancellation. Give the next question its own worker.
        worker = ThreadPoolExecutor(max_workers=1,thread_name_prefix="assistant-question")
        request.future = worker.submit(assistant.ask,self.w.home,question,past,self.w.pid,focus,request.steps.append,request.cancel)
        worker.shutdown(wait=False)
        self.show_progress()
        self.timer.start(300)
        self.render()

    def stop(self):
        request = self.pending.pop(self.group,None)
        if not request:
            return
        request.cancel["stopped"] = True
        request.future.cancel()
        process = request.cancel.get("process")
        if process and process.poll() is None:
            try:
                process.kill()
            except OSError:
                pass  # Its result is already detached, even if the process cannot be interrupted.
        self.history.append({"role":"status","content":"已停止",**request.scope})
        assistant.remember(self.w.home,"status","已停止",**request.scope)
        self.show_progress()
        self.render()

    def show_progress(self):
        request = self.pending.get(self.group)
        self.send_button.setEnabled(request is None and self.group is not None)
        self.clear_button.setEnabled(not self.pending)
        self.stop_button.setVisible(bool(request))
        self.status.setVisible(bool(request))
        if request:
            elapsed = int(time.monotonic()-request.started)
            self.status.setText(f"正在查看…　{elapsed} 秒" + (f"　·　{request.steps[-1]}" if request.steps else ""))
        if not self.pending:
            self.timer.stop()

    def poll(self):
        changed = False
        for group,request in list(self.pending.items()):
            if not request.future.done():
                continue
            del self.pending[group]
            changed = True
            try:
                answer = request.future.result() or "（没有回答）"
                message = {"role":"assistant","content":answer,**request.scope}
                assistant.remember(self.w.home,"assistant",answer,**request.scope)
            except Exception as exc:
                answer = str(exc) if isinstance(exc,assistant.AssistantError) else f"出错了：{exc}"
                message = {"role":"assistant","content":answer,"error":True,**request.scope}
            self.history.append(message)
        self.show_progress()
        if changed:
            self.render()

    def render(self):
        muted,accent = T["muted"],T["accent_s"]
        parts = []
        if not self.history:
            parts.append(f"<p style='color:{muted}'>我是 {assistant.NAME}，工作台的全局助手。模型工人在流程里干活，"
                         "我负责在流程之外帮你排查：为什么卡住、某个决定该怎么处理、流程或设置哪里不对。<br><br>"
                         "我能读工作台的数据库、流程包、运行记录、日志和程序源码，只读不写；需要改动时会告诉你在界面里怎么操作。</p>")
        for m in self.history:
            label = f"{m['group_title']}（组 #{m['group_id']}）" if m.get("group_title") else "早期对话 · 任务组未记录"
            if m.get("subject"):
                label += "　·　"+m["subject"]
            parts.append(f"<p style='color:{muted}'>{html.escape(label)}</p>")
            if m["role"]=="user":
                parts.append(f"<table width='100%' cellpadding='9' cellspacing='0'><tr><td bgcolor='{accent}'>"
                             f"{html.escape(m['content']).replace(chr(10),'<br>')}</td></tr></table><p></p>")
            elif m["role"]=="status":
                parts.append(f"<p style='color:{muted}'>{html.escape(m['content'])}</p>")
            elif m.get("error"):
                parts.append(f"<p style='color:{T['danger']}'>⚠ {html.escape(m['content'])}</p>")
            else:
                parts.append(markdown_html(m["content"])+"<p></p>")
        self.view.setHtml("".join(parts))
        self.view.verticalScrollBar().setValue(self.view.verticalScrollBar().maximum())
        self.quick.setVisible(not self.history)


def build_settings(panel, window):
    """设置 → 应用 → 全局助手。"""
    from PySide6.QtWidgets import QComboBox,QFormLayout,QLineEdit
    from .widgets import bar
    page = panel.page("应用","全局助手","全局助手")
    intro = QLabel(f"{assistant.NAME} 是工作台的兜底助手：流程卡住、决定看不懂、配置出错时找它。它和模型工人分开："
                   "工人只在流程里干活，助手能读整个工作台（数据库、流程包、运行记录、日志和程序源码），只读不写。")
    intro.setWordWrap(True)
    intro.setObjectName("muted")
    page.addWidget(intro)
    cfg = assistant.config(window.db)
    from .widgets import ElidedComboBox
    provider = ElidedComboBox(minimum=14)
    for key,label in assistant.PROVIDERS.items():
        provider.addItem(label,key)
    provider.setCurrentIndex(max(0,provider.findData(cfg["provider"])))
    model = QLineEdit(cfg["model"])
    base = QLineEdit(cfg["base_url"])
    key = QLineEdit()
    key.setEchoMode(QLineEdit.EchoMode.Password)
    from .accounts import masked
    key.setPlaceholderText(f"已保存 {masked(cfg['api_key'])}，留空则不改" if cfg["api_key"] else "粘贴 API Key，加密保存在本机")
    form = QFormLayout()
    form.addRow("接入方式",provider)
    form.addRow("模型",model)
    form.addRow("接口地址",base)
    form.addRow("API Key",key)
    page.addLayout(form)
    hint = QLabel()
    hint.setObjectName("muted")
    hint.setWordWrap(True)
    page.addWidget(hint)
    result = QLabel()
    result.setWordWrap(True)
    page.addWidget(result)
    def sync(*_):
        kind = provider.currentData()
        api = kind in ("openai","anthropic")
        for widget in (base,key):
            widget.setEnabled(api)
            form.labelForField(widget).setEnabled(api)
        model.setPlaceholderText(assistant.DEFAULT_MODELS.get(kind,"留空用命令行工具的默认模型"))
        base.setPlaceholderText(assistant.DEFAULT_BASE.get(kind,"命令行模式不需要"))
        hint.setText({"auto":"优先用已经有工人在用的命令行工具（Codex 或 Claude Code），沿用那名工人的登录账号；工具自己读文件，以只读模式运行。",
                      "codex":"用 Codex 命令行（只读沙箱），沿用 Codex 工人的登录账号。",
                      "claude":"用 Claude Code 命令行（计划模式，只读），沿用本机登录。",
                      "openai":"任何 OpenAI 兼容接口：DeepSeek https://api.deepseek.com/v1 · Kimi https://api.moonshot.cn/v1 · "
                               "通义千问 https://dashscope.aliyuncs.com/compatible-mode/v1 · OpenRouter https://openrouter.ai/api/v1。"
                               "模型需支持工具调用（function calling）。",
                      "anthropic":"Anthropic 官方接口，模型例如 claude-sonnet-5-5。"}[kind])
    provider.currentIndexChanged.connect(sync)
    sync()
    def save():
        assistant.save_config(window.db,provider.currentData(),model.text(),base.text(),key.text() if key.text() else None)
        key.clear()
        fresh = assistant.config(window.db)
        key.setPlaceholderText(f"已保存 {masked(fresh['api_key'])}，留空则不改" if fresh["api_key"] else "粘贴 API Key，加密保存在本机")
        window.assistant.refresh_provider()
        return "已保存全局助手设置："+assistant.describe(window.db)
    state = {"future":None}
    timer = QTimer(page.parentWidget())
    def test():
        save()
        result.setText("正在测试…")
        state["future"] = POOL.submit(assistant.test_connection,window.home)
        timer.start(300)
        return None
    def poll():
        future = state["future"]
        if not future or not future.done():
            return
        timer.stop()
        try:
            result.setText("✓ "+future.result())
        except Exception as exc:
            result.setText("✗ "+str(exc))
    timer.timeout.connect(poll)
    page.addLayout(bar(button("保存",window.do(save),True),button("测试连接",window.do(test)),None))
    page.addStretch()

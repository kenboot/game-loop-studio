"""客户版的两页：「输入需求」和「结果与意见」。界面里只有需求、原稿、问题、成品和意见。
工人、阶段、额度、决定这些都不出现，后台逻辑全部在 customer.py。"""
import atexit
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from PySide6.QtCore import QTimer,QUrl,Qt
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import (QComboBox,QFileDialog,QFormLayout,QFrame,QHBoxLayout,QInputDialog,QLabel,QLineEdit,
    QListWidget,QListWidgetItem,QMessageBox,QPlainTextEdit,QProgressBar,QTableWidget,QTableWidgetItem,QVBoxLayout,
    QWidget)

from . import briefs,customer,studio
from .widgets import bar,button,heading

POOL = ThreadPoolExecutor(max_workers=2,thread_name_prefix="customer")
atexit.register(POOL.shutdown,wait=False,cancel_futures=True)


def muted(text=""):
    label = QLabel(text)
    label.setObjectName("muted")
    label.setWordWrap(True)
    return label


class SlotRow(QWidget):
    """One input slot of the template: the files picked for it so far."""
    def __init__(self, slot):
        super().__init__()
        self.slot = slot
        self.paths = []
        row = QHBoxLayout(self)
        row.setContentsMargins(0,0,0,0)
        kinds = "、".join(slot.get("kinds",[])) or "任意文件"
        self.summary = muted()
        row.addWidget(self.summary,1)
        row.addWidget(button("添加文件…",self.add_files))
        row.addWidget(button("添加文件夹…",self.add_folder))
        row.addWidget(button("清空",self.clear))
        self.kinds = kinds
        self.show_state()

    def add_files(self):
        pattern = " ".join("*"+k for k in self.slot.get("kinds",[])) or "*"
        paths,_ = QFileDialog.getOpenFileNames(self,self.slot.get("label",self.slot["id"]),"",f"文件 ({pattern})")
        self.paths.extend(p for p in paths if p not in self.paths)
        self.show_state()

    def add_folder(self):
        path = QFileDialog.getExistingDirectory(self,self.slot.get("label",self.slot["id"]))
        if path and path not in self.paths:
            self.paths.append(path)
        self.show_state()

    def clear(self):
        self.paths = []
        self.show_state()

    def show_state(self):
        need = "必填" if self.slot.get("required") else "可选"
        if self.paths:
            names = "、".join(Path(p).name for p in self.paths[:4])+(" 等" if len(self.paths)>4 else "")
            self.summary.setText(f"{need} · 已选 {len(self.paths)} 项：{names}")
        else:
            self.summary.setText(f"{need} · 接受 {self.kinds}")


class RequestPanel(QWidget):
    """Pick a template, write or load the requirement, add the originals, press start; then answer once."""
    def __init__(self, window):
        super().__init__()
        self.w = window
        self.bid = None
        self.future = None
        self.slots = {}
        box = QVBoxLayout(self)
        box.setContentsMargins(2,4,2,4)
        box.setSpacing(10)
        box.addWidget(heading("输入需求"))
        box.addWidget(muted("选一个品类模板，写下需求或读取需求文档，把原稿放进来，点「开始拆解」。"
                            "AI 会按需求、原稿和工作室档案拆成一件件工作；只有真缺的信息会在开始前一次问完，之后不再打断。"))
        form = QFormLayout()
        self.template = QComboBox()
        for t in customer.templates():
            self.template.addItem(t["name"],t)
        self.template.currentIndexChanged.connect(self.show_slots)
        form.addRow("品类模板",self.template)
        self.title = QLineEdit()
        self.title.setPlaceholderText("例如：港口场景音效 第一批")
        form.addRow("这一批叫",self.title)
        box.addLayout(form)
        self.requirement = QPlainTextEdit()
        self.requirement.setPlaceholderText("写下这一批要做什么：数量、用途、风格、参考……也可以点「读取需求文档」")
        box.addWidget(self.requirement,2)
        self.source_name = ""
        self.slot_box = QVBoxLayout()
        box.addLayout(self.slot_box)
        self.profile = muted()
        box.addWidget(self.profile)
        self.progress = QProgressBar()
        self.progress.setRange(0,0)
        self.progress.setMaximumHeight(6)
        self.progress.hide()
        box.addWidget(self.progress)
        self.status = muted()
        box.addWidget(self.status)
        # One round of questions, shown after the breakdown
        self.ask = QFrame()
        self.ask.setObjectName("actionPanel")
        self.ask_box = QFormLayout(self.ask)
        self.ask.hide()
        box.addWidget(self.ask)
        self.answers = {}
        self.start_button = button("开始拆解",self.start,True)
        self.launch_button = button("开始制作",self.launch,True)
        self.launch_button.hide()
        self.again_button = button("重新拆解",self.replan)
        self.again_button.hide()
        box.addLayout(bar(button("读取需求文档…",self.load_file),button("重新填写",self.reset),None,
                          self.again_button,self.start_button,self.launch_button))
        self.timer = QTimer(self)
        self.timer.timeout.connect(self.poll)
        self.show_slots()

    def showEvent(self, event):
        self.show_profile()
        super().showEvent(event)

    def show_profile(self):
        data = studio.load(self.w.db)
        if data:
            keys = len(list(studio.flatten({k:v for k,v in data.items() if k!=customer.FEEDBACK_KEY})))
            comments = len(data.get(customer.FEEDBACK_KEY) or [])
            self.profile.setText(f"工作室档案：{keys} 项设定" + (f"，{comments} 条以往意见" if comments else "")
                                 +"，每一批都会照做")
        else:
            self.profile.setText("工作室档案还没填写（公司主体、技术规格、风格）。填好后每一批都会照做，不再问；"
                                 "可在「设置」里填写，或运行 game-loop-studio studio set 键 值")

    def show_slots(self):
        while self.slot_box.count():
            item = self.slot_box.takeAt(0)
            if item.widget():
                item.widget().deleteLater()
        self.slots = {}
        chosen = self.template.currentData() or {}
        for slot in chosen.get("inputs",[]):
            row = SlotRow(slot)
            self.slots[slot["id"]] = row
            line = QHBoxLayout()
            line.addWidget(QLabel(slot.get("label",slot["id"])))
            line.addWidget(row,1)
            holder = QWidget()
            holder.setLayout(line)
            self.slot_box.addWidget(holder)

    def load_file(self):
        path,_ = QFileDialog.getOpenFileName(self,"读取需求文档","",briefs.FILE_FILTER)
        if not path:
            return
        try:
            self.requirement.setPlainText(briefs.read_file(path))
        except (OSError,ValueError) as exc:
            QMessageBox.warning(self,"读取失败",str(exc))
            return
        self.source_name = Path(path).name
        if not self.title.text().strip():
            self.title.setText(Path(path).stem)

    def busy(self, text):
        self.status.setText(text)
        self.progress.show()
        for b in (self.start_button,self.launch_button,self.again_button):
            b.setEnabled(False)

    def idle(self, text):
        self.status.setText(text)
        self.progress.hide()
        for b in (self.start_button,self.launch_button,self.again_button):
            b.setEnabled(True)

    def start(self):
        chosen = self.template.currentData()
        if not chosen:
            QMessageBox.warning(self,"输入需求","没有可用的模板")
            return
        files = {sid:row.paths for sid,row in self.slots.items() if row.paths}
        try:
            _,self.bid = customer.start(self.w.db,self.w.home,chosen["key"],self.title.text(),
                                        self.requirement.toPlainText(),files,filename=self.source_name)
        except (OSError,ValueError) as exc:
            QMessageBox.warning(self,"输入需求",str(exc))
            return
        self.replan()

    def replan(self):
        if self.bid is None:
            return
        self.busy("AI 正在按需求、原稿和工作室档案拆解工作，通常需要 1–5 分钟…")
        self.future = POOL.submit(customer.plan,self.w.home,self.bid)
        self.timer.start(500)

    def poll(self):
        if self.future is None or not self.future.done():
            return
        self.timer.stop()
        future,self.future = self.future,None
        try:
            future.result()
        except (OSError,ValueError,RuntimeError) as exc:
            self.idle(f"拆解没有完成：{exc}")
            self.again_button.show()
            return
        self.show_questions()

    def show_questions(self):
        pending = customer.questions(self.w.db,self.bid)
        while self.ask_box.rowCount():
            self.ask_box.removeRow(0)
        self.answers = {}
        lines = [f"拆成 {pending['items']} 件工作。"]
        if pending["errors"]:
            lines.append("拆解结果有问题，请点「重新拆解」，或在需求里写清楚后再拆：")
            lines.extend(f"· {(t+'：') if t else ''}{m}" for t,m in pending["errors"])
        if pending["missing"]:
            lines.append("还缺输入文件，请在上面补上后点「开始制作」：")
            lines.extend("· "+m for m in pending["missing"])
        if pending["notes"]:
            lines.extend(f"· {(t+'：') if t else ''}{m}" for t,m in pending["notes"])
        for tid,q in pending["questions"].items():
            edit = QLineEdit()
            edit.setPlaceholderText("写下答复；留空则开工后按惯例处理")
            self.answers[tid] = edit
            label = QLabel(f"{q['title']}：{q['question']}")
            label.setWordWrap(True)
            self.ask_box.addRow(label,edit)
        if pending["questions"]:
            lines.append("下面这几处需求里没写、档案和惯例也推不出来，请一次答完：")
        self.ask.setVisible(bool(pending["questions"]))
        self.idle("\n".join(lines))
        self.start_button.hide()
        self.again_button.show()
        self.launch_button.setVisible(not pending["errors"])

    def launch(self):
        if self.bid is None:
            return
        files = {sid:row.paths for sid,row in self.slots.items() if row.paths}
        try:
            from . import library
            have = library.by_slot(self.w.db,self.bid)
            missing = {sid:paths for sid,paths in files.items() if sid not in have}
            if missing:
                library.attach_many(self.w.db,self.bid,missing,source="客户提交")
            message = customer.launch(self.w.db,self.bid,{t:e.text() for t,e in self.answers.items() if e.text().strip()})
        except (OSError,ValueError) as exc:
            QMessageBox.warning(self,"开始制作",str(exc))
            return
        QMessageBox.information(self,"开始制作",message+"\n\n做完会出现在「结果与意见」里，中途不会再打断你。")
        self.reset()
        open_results = getattr(self.w,"open_results",None)
        if open_results:
            open_results()

    def reset(self):
        self.bid = None
        self.title.clear()
        self.requirement.clear()
        self.source_name = ""
        self.ask.hide()
        self.launch_button.hide()
        self.again_button.hide()
        self.start_button.show()
        self.show_slots()
        self.idle("")


class ResultsPanel(QWidget):
    """Every batch in plain words; the finished items with their files; export; one sentence of feedback."""
    def __init__(self, window):
        super().__init__()
        self.w = window
        box = QVBoxLayout(self)
        box.setContentsMargins(2,4,2,4)
        box.setSpacing(10)
        box.addWidget(heading("结果与意见"))
        box.addWidget(muted("每一批做完都在这里：成品文件、交付报告、一键导出。对哪一件不满意，选中它写一句意见，"
                            "工作台自动返修这一件，并记进工作室档案，以后同一品类的每一批都照做。"))
        line = QHBoxLayout()
        self.batches = QListWidget()
        self.batches.setMaximumWidth(320)
        self.batches.currentItemChanged.connect(lambda *_:self.show_batch())
        line.addWidget(self.batches)
        right = QVBoxLayout()
        self.state = muted()
        right.addWidget(self.state)
        self.items = QTableWidget(0,4)
        self.items.setHorizontalHeaderLabels(["编号","名称","状态","成品"])
        self.items.horizontalHeader().setStretchLastSection(True)
        self.items.verticalHeader().hide()
        self.items.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        self.items.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.items.cellDoubleClicked.connect(lambda r,_:self.open_item(r))
        right.addWidget(self.items,1)
        right.addLayout(bar(button("打开交付报告",self.open_report),button("打开成品文件夹",lambda:self.open_item()),None,
                            button("补充说明后重做…",self.resume),button("对这一件提意见…",self.feedback),
                            button("导出到…",self.export,True)))
        line.addLayout(right,1)
        box.addLayout(line,1)
        self.current = None
        self.timer = QTimer(self)
        self.timer.timeout.connect(self.refresh)

    def showEvent(self, event):
        self.refresh()
        self.timer.start(5000)
        super().showEvent(event)

    def hideEvent(self, event):
        self.timer.stop()
        super().hideEvent(event)

    def refresh(self):
        selected = self.batches.currentItem().data(Qt.ItemDataRole.UserRole) if self.batches.currentItem() else None
        self.batches.blockSignals(True)
        self.batches.clear()
        for b in customer.batches(self.w.db):
            text = f"{b['title']}\n{b['text'] if b['started'] else '还没开始'} · {b['done']}/{b['total']} 件"
            item = QListWidgetItem(text)
            item.setData(Qt.ItemDataRole.UserRole,b["pid"])
            self.batches.addItem(item)
            if b["pid"]==selected:
                self.batches.setCurrentItem(item)
        if self.batches.currentItem() is None and self.batches.count():
            self.batches.setCurrentRow(0)
        self.batches.blockSignals(False)
        self.show_batch()

    def pid(self):
        item = self.batches.currentItem()
        return item.data(Qt.ItemDataRole.UserRole) if item else None

    def show_batch(self):
        pid = self.pid()
        if pid is None:
            self.state.setText("还没有任何一批。到「输入需求」开始第一批。")
            self.items.setRowCount(0)
            self.current = None
            return
        self.current = customer.results(self.w.db,self.w.home,pid)
        held = self.current["held"]
        self.state.setText(f"{self.current['text']} · 完成 {self.current['done']}/{self.current['total']} 件"
                           +(f"，{held} 件延后或冻结，鼠标停在状态上可查看原因" if held else ""))
        rows = self.current["items"]
        self.items.setRowCount(len(rows))
        for r,item in enumerate(rows):
            for c,value in enumerate((item["external_id"],item["title"],item["status"],
                                      "、".join(Path(f).name for f in item["files"][:3])+(" 等" if len(item["files"])>3 else ""))):
                cell = QTableWidgetItem(value)
                if c==2 and item["summary"]:
                    cell.setToolTip(item["summary"])
                cell.setData(Qt.ItemDataRole.UserRole,item["id"])
                self.items.setItem(r,c,cell)

    def selected_item(self, row=None):
        if self.current is None:
            return None
        row = self.items.currentRow() if row is None else row
        return self.current["items"][row] if 0<=row<len(self.current["items"]) else None

    def open_item(self, row=None):
        item = self.selected_item(row)
        if item and item["files"]:
            QDesktopServices.openUrl(QUrl.fromLocalFile(str(Path(item["files"][0]).parent)))

    def open_report(self):
        if self.current and self.current["report"]:
            self.w.open_handoff(self.pid())
        else:
            QMessageBox.information(self,"交付报告","这一批做完后自动生成交付报告")

    def export(self):
        pid = self.pid()
        if pid is None:
            return
        target = QFileDialog.getExistingDirectory(self,"导出到哪个文件夹")
        if not target:
            return
        try:
            items,files = customer.export(self.w.db,pid,target)
        except (OSError,ValueError) as exc:
            QMessageBox.warning(self,"导出",str(exc))
            return
        QMessageBox.information(self,"导出",f"已导出 {items} 件、{files} 个文件到 {target}")

    def resume(self):
        item = self.selected_item()
        if not item or item["status"]!="延后":
            QMessageBox.information(self,"补充说明","先在列表里选中一件「延后」的。它为什么停下写在交付报告里")
            return
        text,ok = QInputDialog.getText(self,"补充说明",f"{item['title']}\n{item['summary']}\n补充缺的信息，或写「按你的判断做」")
        if not ok or not text.strip():
            return
        try:
            customer.resume(self.w.db,item["id"],text)
        except ValueError as exc:
            QMessageBox.warning(self,"补充说明",str(exc))
            return
        self.refresh()

    def feedback(self):
        item = self.selected_item()
        if not item:
            QMessageBox.information(self,"提意见","先在列表里选中一件")
            return
        if item["status"]!="已完成":
            QMessageBox.information(self,"提意见","这一件还在制作，做完后再提意见")
            return
        text,ok = QInputDialog.getText(self,"提意见",f"{item['title']}：哪里需要改？（例如「再亮一点」「尾音太长」）")
        if not ok or not text.strip():
            return
        try:
            customer.feedback(self.w.db,item["id"],text)
        except ValueError as exc:
            QMessageBox.warning(self,"提意见",str(exc))
            return
        self.refresh()

"""「补齐验收标准」：列出本组缺标准的工作项，让 Loop 助手按工单和原稿起草，人逐条看过后一次保存。"""
import time

from PySide6.QtCore import QTimer,Qt
from PySide6.QtWidgets import (QDialog,QDialogButtonBox,QHeaderView,QLabel,QMessageBox,QTableWidget,QTableWidgetItem,
    QVBoxLayout)

from . import acceptance_gate as gate
from . import assistant
from .widgets import bar,button,heading

CHUNK = 12


class CriteriaDialog(QDialog):
    def __init__(self, window):
        super().__init__(window)
        self.w = window
        self.rows = gate.missing(window.db,window.pid)
        self.setWindowTitle("补齐验收标准 · "+window.project_title())
        self.resize(1000,680)
        layout = QVBoxLayout(self)
        layout.setSpacing(10)
        layout.addWidget(heading("补齐验收标准"))
        intro = QLabel(f"{len(self.rows)} 项还没有验收标准，在补齐之前不会派单。复核工人会逐条对照这些标准判断交付是否合格，"
                       "所以每条都要能直接检查。可以先让 Loop 助手按工单和原稿起草，再逐项修改；一行一条。")
        intro.setWordWrap(True)
        intro.setObjectName("muted")
        layout.addWidget(intro)
        self.table = QTableWidget(len(self.rows),3)
        self.table.setHorizontalHeaderLabels(["编号","工作项","验收标准（一行一条）"])
        self.table.verticalHeader().setVisible(False)
        self.table.setWordWrap(True)
        header = self.table.horizontalHeader()
        header.setSectionResizeMode(0,QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(1,QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(2,QHeaderView.ResizeMode.Stretch)
        for n,row in enumerate(self.rows):
            for column,text in ((0,row["external_id"]),(1,row["title"])):
                cell = QTableWidgetItem(text)
                cell.setFlags(cell.flags() & ~Qt.ItemFlag.ItemIsEditable)
                self.table.setItem(n,column,cell)
            self.table.setItem(n,2,QTableWidgetItem(""))
        layout.addWidget(self.table,1)
        self.status = QLabel()
        self.status.setObjectName("muted")
        self.status.setWordWrap(True)
        layout.addWidget(self.status)
        self.draft_button = button("让 Loop 助手起草",self.draft,True)
        self.stop_button = button("停止",self.stop)
        self.stop_button.hide()
        layout.addLayout(bar(self.draft_button,self.stop_button,None))
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Save|QDialogButtonBox.StandardButton.Cancel)
        buttons.button(QDialogButtonBox.StandardButton.Save).setText("保存验收标准")
        buttons.button(QDialogButtonBox.StandardButton.Cancel).setText("关闭")
        buttons.accepted.connect(self.save)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)
        self.future = None
        self.cancel = {}
        self.progress = []
        self.timer = QTimer(self)
        self.timer.timeout.connect(self.poll)
        self.result_message = None

    def draft(self):
        from .assistant_ui import POOL
        from .group_policy import prompt_context
        if self.future and not self.future.done():
            return
        empty = [n for n in range(len(self.rows)) if not self.table.item(n,2).text().strip()]
        if not empty:
            self.status.setText("每一项都已经填了，直接保存即可")
            return
        context = prompt_context(self.w.db,self.w.pid)
        targets = [self.rows[n] for n in empty]
        self.progress,self.cancel = [],{}
        home,pid,progress,cancel = self.w.home,self.w.pid,self.progress,self.cancel
        def work():
            drafts = {}
            for start in range(0,len(targets),CHUNK):
                if cancel.get("stopped"):
                    break
                chunk = targets[start:start+CHUNK]
                progress.append(f"起草第 {start+1}–{start+len(chunk)} 项（共 {len(targets)} 项）")
                answer = assistant.ask(home,gate.draft_request(chunk,context["standard"],context.get("evidence","")),[],pid,"",
                                       progress.append,cancel)
                drafts.update(gate.parse_draft(answer))
            return drafts
        self.started = time.monotonic()
        self.future = POOL.submit(work)
        self.draft_button.setEnabled(False)
        self.stop_button.show()
        self.timer.start(400)

    def stop(self):
        self.cancel["stopped"] = True
        process = self.cancel.get("process")
        if process and process.poll() is None:
            process.kill()

    def poll(self):
        self.status.setText(f"Loop 助手正在起草…　{int(time.monotonic()-self.started)} 秒"
                            +(f"　·　{self.progress[-1]}" if self.progress else ""))
        if not self.future or not self.future.done():
            return
        self.timer.stop()
        self.draft_button.setEnabled(True)
        self.stop_button.hide()
        try:
            drafts = self.future.result()
        except Exception as exc:     # the assistant explains its own failures (no key, quota, …)
            self.status.setText("起草没有完成："+str(exc))
            return
        filled = 0
        for n,row in enumerate(self.rows):
            lines = drafts.get(row["external_id"])
            if lines and not self.table.item(n,2).text().strip():
                self.table.item(n,2).setText("\n".join(lines))
                filled += 1
        self.table.resizeRowsToContents()
        self.status.setText(f"已起草 {filled} 项。请逐项看过，不合适的直接改，再点「保存验收标准」。"
                            +(f"还有 {len(self.rows)-filled} 项没有起草，可以再点一次或手工填写。" if filled<len(self.rows) else ""))

    def save(self):
        values = {self.rows[n]["id"]:self.table.item(n,2).text().splitlines() for n in range(len(self.rows))}
        saved = gate.save(self.w.db,self.w.pid,values)
        left = len(self.rows)-saved
        if left and QMessageBox.question(self,"还有工作项没有验收标准",
                f"保存了 {saved} 项，还有 {left} 项没有填写，它们会继续暂停派单。仍要关闭吗？")!=QMessageBox.StandardButton.Yes:
            return
        self.result_message = f"已保存 {saved} 项验收标准"+(f"，{left} 项仍待补齐" if left else "，可以派单了")
        self.accept()


def edit(window):
    if not gate.missing(window.db,window.pid):
        return "本组工作项都有验收标准"
    dlg = CriteriaDialog(window)
    dlg.exec()
    return dlg.result_message

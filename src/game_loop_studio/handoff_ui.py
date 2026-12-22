"""The task group's delivery report and file locations."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import json
from pathlib import Path
import sqlite3

from PySide6.QtCore import QTimer, QUrl
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import (QApplication, QComboBox, QLabel, QLineEdit, QPlainTextEdit, QSplitter,
                               QTabWidget, QVBoxLayout, QWidget)

from . import handoff, store
from .widgets import STATUS, bar, button, fill, heading, selected, table


REPORTS = ThreadPoolExecutor(max_workers=1,thread_name_prefix="delivery-report")


def generate(home, pid):
    with closing(store.connect(home)) as db:
        return handoff.write(db,home,pid)


class HandoffPanel(QWidget):
    def __init__(self, window):
        super().__init__(window)
        self.window = window
        self.pid = None
        self.folder = None
        self.report = None
        self.loaded = None
        self.pending = None
        self.timer = QTimer(self)
        self.timer.timeout.connect(self.finish_generation)

        layout = QVBoxLayout(self)
        self.generate_button = button("生成交付报告",window.do(self.generate,refresh=False),True)
        layout.addLayout(bar(heading("交付报告"),None,self.generate_button))
        self.status = QLabel("选择任务组以查看交付报告。")
        self.status.setWordWrap(True)
        layout.addWidget(self.status)
        self.manifest = QLineEdit()
        self.manifest.setReadOnly(True)
        self.manifest.setAccessibleName("项目接入清单路径")
        layout.addLayout(bar(QLabel("项目接入清单"),self.manifest))
        self.copy_manifest = button("复制接入清单路径",lambda:self.copy(self.manifest.text()))
        self.report_folder = button("打开报告文件夹",lambda:self.open_path(self.folder))
        self.read_report = button("打开可读报告",lambda:self.open_path(self.folder/"handoff.md"))
        layout.addLayout(bar(self.copy_manifest,self.report_folder,self.read_report,None))

        split = QSplitter()
        layout.addWidget(split,1)
        left = QWidget()
        left_box = QVBoxLayout(left)
        self.search = QLineEdit()
        self.search.setPlaceholderText("搜索工单编号或名称")
        self.search.setClearButtonEnabled(True)
        left_box.addWidget(self.search)
        self.items = table(["工单","名称","状态"],"暂无工单")
        left_box.addWidget(self.items,1)
        split.addWidget(left)

        right = QTabWidget()
        split.addWidget(right)
        split.setSizes([360,700])
        files_page = QWidget()
        files_box = QVBoxLayout(files_page)
        self.directory = QLineEdit()
        self.directory.setReadOnly(True)
        self.directory.setAccessibleName("工单交付目录")
        self.open_directory = button("打开交付目录",lambda:self.open_path(self.directory.text()))
        files_box.addLayout(bar(self.directory,self.open_directory))
        self.file_kind = QComboBox()
        self.file_kind.addItems(["正式成品","交付目录中的其他文件","验收与过程证据"])
        files_box.addWidget(self.file_kind)
        self.files = table(["文件","大小"],"本类没有文件")
        files_box.addWidget(self.files,1)
        self.file_path = QLineEdit()
        self.file_path.setReadOnly(True)
        self.file_path.setAccessibleName("选中文件的完整路径")
        files_box.addWidget(self.file_path)
        self.open_file = button("打开文件",lambda:self.open_path(self.file_path.text()))
        self.copy_file = button("复制文件路径",lambda:self.copy(self.file_path.text()))
        files_box.addLayout(bar(self.copy_file,self.open_file,None))
        right.addTab(files_page,"文件清单")
        self.todo = QPlainTextEdit()
        self.todo.setReadOnly(True)
        right.addTab(self.todo,"项目接入事项")
        self.search.textChanged.connect(self.fill_items)
        self.items.itemSelectionChanged.connect(self.fill_files)
        self.file_kind.currentIndexChanged.connect(self.fill_files)
        self.files.itemSelectionChanged.connect(self.select_file)
        self.files.itemDoubleClicked.connect(lambda _cell:self.open_path(self.file_path.text()))
        self.fill_items()

    def open_path(self, path):
        if path and Path(path).exists():
            QDesktopServices.openUrl(QUrl.fromLocalFile(str(path)))
        else:
            self.window.notice("文件或目录当前不可访问",6000,"⚠ ")

    def copy(self, path):
        if path:
            QApplication.clipboard().setText(path)
            self.window.notice("已复制路径")

    def load(self, pid):
        if not pid:
            return
        path = handoff.project_folder(self.window.db,self.window.home,pid)/"handoff.json"
        if pid != self.pid:
            self.loaded = None
            self.report = None
            self.pid = pid
        self.folder = path.parent
        self.manifest.setText(str(path))
        try:
            stamp = path.stat().st_mtime_ns
            if self.loaded != (pid,stamp):
                data = json.loads(path.read_text("utf-8-sig"))
                if data.get("task_group_id") != pid:
                    raise ValueError("报告属于其他任务组")
                self.report = data
                self.loaded = (pid,stamp)
                self.fill_items()
                self.todo.setPlainText("\n\n".join(data.get("next_steps",[])+data.get("after_delivery",[])))
            counts = self.report["counts"]
            self.status.setText(f"{self.report['task_group']} · {self.report['generated']} 生成"
                                f" · 已交付 {counts['done']}/{counts['total']} 件")
        except FileNotFoundError:
            self.clear_report("本任务组尚未生成交付报告。")
        except (ValueError,OSError,KeyError,TypeError) as exc:
            self.clear_report(f"报告读取失败，可重新生成。{exc}")
        self.copy_manifest.setEnabled(self.report is not None)
        self.report_folder.setEnabled(self.report is not None)
        self.read_report.setEnabled(self.report is not None)
        self.generate_button.setText("重新生成交付报告" if self.report else "生成交付报告")
        if self.pending and self.pending[0] == pid:
            self.status.setText("正在生成交付报告…")

    def clear_report(self, message):
        self.loaded = None
        self.report = None
        self.status.setText(message)
        self.todo.clear()
        self.fill_items()

    def fill_items(self):
        query = self.search.text().strip().casefold()
        self.visible_items = {item["id"]:item for item in (self.report or {}).get("items",[])
                              if query in f"{item['id']} {item['title']}".casefold()}
        fill(self.items,[(key,(key,item["title"],STATUS.get(item["status"],item["status"])))
                         for key,item in self.visible_items.items()])
        self.fill_files()

    def fill_files(self):
        item = self.visible_items.get(selected(self.items),{})
        directory = item.get("delivery_dir") or ""
        self.directory.setText(directory)
        self.open_directory.setEnabled(bool(directory))
        official = handoff.product_files(item)
        formal = {Path(entry["path"]) for entry in official}
        extras = [entry for entry in item.get("delivery_files",[]) if Path(entry["path"]) not in formal]
        evidence = [*item.get("evidence",[]),
                    *(entry for entry in item.get("delivered_files",[]) if Path(entry["path"]) not in formal)]
        files = (official,extras,evidence)[self.file_kind.currentIndex()]
        fill(self.files,[(entry["path"],(entry.get("relative",Path(entry["path"]).name),
             f"{entry['bytes']:,} 字节" if entry.get("exists") and "bytes" in entry else "记录中缺失"))
                         for entry in files])
        self.select_file()

    def select_file(self):
        path = selected(self.files) or ""
        self.file_path.setText(path)
        self.copy_file.setEnabled(bool(path))
        self.open_file.setEnabled(bool(path))

    def generate(self):
        if self.pid and not self.pending:
            self.pending = (self.pid,REPORTS.submit(generate,self.window.home,self.pid))
            self.status.setText("正在生成交付报告…")
            self.generate_button.setDisabled(True)
            self.timer.start(100)

    def finish_generation(self):
        if not self.pending:
            return
        pid,future = self.pending
        if not future.done():
            return
        self.timer.stop()
        self.pending = None
        self.generate_button.setEnabled(True)
        try:
            path = future.result()
        except (OSError,ValueError,sqlite3.Error) as exc:
            self.load(self.pid)
            self.window.notice("交付报告生成失败："+str(exc),10000,"⚠ ")
            return
        if pid == self.pid:
            self.load(pid)
        self.window.notice(f"交付报告已保存到 {path}",12000,"📦 ",lambda:self.window.open_handoff(pid))

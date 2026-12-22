"""「清理磁盘空间」与「交付报告」窗口。"""
from PySide6.QtWidgets import (QCheckBox,QComboBox,QDialog,QDialogButtonBox,QFrame,QLabel,QMessageBox,QVBoxLayout)

from . import cleanup
from .store import set_setting as put, transaction
from .widgets import bar,heading


def show_handoff(window):
    """Open the delivery page and generate the current group's report."""
    window.open_handoff(window.pid)
    window.handoff_panel.generate()


class CleanupDialog(QDialog):
    def __init__(self, window):
        super().__init__(window)
        self.w = window
        self.setWindowTitle("清理磁盘空间")
        self.resize(760,640)
        layout = QVBoxLayout(self)
        layout.setSpacing(10)
        layout.addWidget(heading("清理磁盘空间"))
        about = QLabel("只清理工作台自己生成、任务完成后不再需要的文件。外包交付目录、输入包、游戏工程、数据库、"
                       "工人账号文件夹，以及交付报告引用的证据都不会动。先看下面的预览，再勾选要清理的项。")
        about.setWordWrap(True)
        about.setObjectName("muted")
        layout.addWidget(about)
        self.scope = QComboBox()
        self.scope.addItem("全部任务组",None)
        self.scope.addItem("只看当前任务组："+window.project_title(),window.pid)
        self.scope.currentIndexChanged.connect(self.rescan)
        layout.addLayout(bar(QLabel("范围"),self.scope,None))
        self.box = QFrame()
        self.box.setObjectName("card")
        self.rows = QVBoxLayout(self.box)
        self.rows.setSpacing(6)
        from PySide6.QtWidgets import QScrollArea
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        scroll.setWidget(self.box)
        layout.addWidget(scroll,1)
        self.total = QLabel()
        self.total.setObjectName("section")
        layout.addWidget(self.total)
        self.auto = QCheckBox("任务组全部完成后，自动清理它的运行草稿（交付报告生成后进行）")
        self.auto.setChecked(cleanup.auto_enabled(window.db))
        self.auto.toggled.connect(self.save_auto)
        layout.addWidget(self.auto)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        buttons.button(QDialogButtonBox.StandardButton.Close).setText("关闭")
        buttons.rejected.connect(self.reject)
        self.clean_button = buttons.addButton("清理选中项",QDialogButtonBox.ButtonRole.AcceptRole)
        self.clean_button.clicked.connect(self.clean)
        rescan = buttons.addButton("重新扫描",QDialogButtonBox.ButtonRole.ActionRole)
        rescan.clicked.connect(self.rescan)
        layout.addWidget(buttons)
        self.checks = {}
        self.rescan()

    def save_auto(self, on):
        with transaction(self.w.db):
            put(self.w.db,"auto_cleanup","1" if on else "0")
        self.w.notice("任务组完成后会自动清理运行草稿" if on else "已关闭自动清理",3000)

    def rescan(self, *_):
        while self.rows.count():
            item = self.rows.takeAt(0)
            if item.widget():
                item.widget().deleteLater()
        self.plan = cleanup.scan(self.w.db,self.w.home,self.scope.currentData())
        self.checks = {}
        for key,info in self.plan.items():
            check = QCheckBox(f"{info['label']}　{cleanup.human(info['bytes'])}（{info['count']} 项）" if info["count"]
                              else f"{info['label']}　没有可清理的")
            check.setChecked(bool(info["bytes"]) and key!="worktrees")
            check.setEnabled(bool(info["count"]))
            check.toggled.connect(self.update_total)
            note = QLabel(info["about"] + ("。合并分支前先看交付报告" if key=="worktrees" else ""))
            note.setWordWrap(True)
            note.setObjectName("muted")
            note.setContentsMargins(26,0,0,0)
            self.rows.addWidget(check)
            self.rows.addWidget(note)
            self.checks[key] = check
        self.rows.addStretch()
        self.update_total()

    def chosen(self):
        return [k for k,c in self.checks.items() if c.isChecked() and c.isEnabled()]

    def update_total(self, *_):
        size = sum(self.plan[k]["bytes"] for k in self.chosen())
        self.total.setText(f"选中可释放 {cleanup.human(size)}")
        self.clean_button.setEnabled(bool(size))

    def clean(self):
        keys = self.chosen()
        size = sum(self.plan[k]["bytes"] for k in keys)
        names = "、".join(self.plan[k]["label"] for k in keys)
        if QMessageBox.question(self,"确认清理",f"清理 {names}，释放约 {cleanup.human(size)}？\n\n删除的文件不进回收站，无法恢复。"
                                ) != QMessageBox.StandardButton.Yes:
            return
        freed,problems = cleanup.apply(self.w.db,self.w.home,keys,self.scope.currentData())
        message = f"已释放 {cleanup.human(freed)}"
        if problems:
            QMessageBox.warning(self,"部分文件未能删除",message+"。以下文件可能正被占用：\n\n"+"\n".join(problems[:20]))
        self.w.notice(message,6000)
        self.rescan()


def run(window):
    CleanupDialog(window).exec()
    return None

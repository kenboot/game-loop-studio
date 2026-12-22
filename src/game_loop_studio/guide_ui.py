"""使用指南页：左侧主题与搜索，右侧按本机实际情况渲染的说明，可复制代码块并直接跳到相关操作。"""
from pathlib import Path

from PySide6.QtCore import Qt,QUrl
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import (QApplication,QComboBox,QLabel,QLineEdit,QListWidget,QListWidgetItem,
    QSplitter,QTextBrowser,QVBoxLayout,QWidget)

from . import guide
from .widgets import bar,button,heading

# Which page to open with F1 from each workbench page.
CONTEXT = {"任务板":"concepts","需你决定":"human","流程编排":"workflow","工人与额度":"prerequisites",
           "环境检测":"troubleshooting","设置":"start","工作汇报":"insights","复盘与绩效":"insights"}


class GuidePanel(QWidget):
    def __init__(self, window):
        super().__init__()
        self.w = window
        self.key = None
        self.markdown = ""
        layout = QVBoxLayout(self)
        layout.setContentsMargins(2,4,2,4)
        self.search = QLineEdit()
        self.search.setPlaceholderText("搜索指南，例如 收件箱、登录、验收标准")
        self.search.setClearButtonEnabled(True)
        self.search.textChanged.connect(self.filter)
        layout.addLayout(bar(heading("使用指南"),None,self.search))
        split = QSplitter()
        self.list = QListWidget()
        self.list.setMaximumWidth(250)
        for key,title,_ in guide.topics():
            item = QListWidgetItem(title)
            item.setData(Qt.ItemDataRole.UserRole,key)
            self.list.addItem(item)
        self.list.currentItemChanged.connect(lambda item,_:self.show_topic(item.data(Qt.ItemDataRole.UserRole)) if item else None)
        split.addWidget(self.list)
        right = QWidget()
        box = QVBoxLayout(right)
        box.setContentsMargins(8,0,0,0)
        self.snippet = QComboBox()
        self.snippet.setMinimumContentsLength(28)
        self.copy_button = button("复制",self.copy)
        self.action_button = button("",self.run_action,True)
        self.action_button.hide()
        self.refresh_button = button("重新检查",lambda:self.show_topic(self.key))
        box.addLayout(bar(QLabel("代码与提示词"),self.snippet,self.copy_button,None,self.refresh_button,self.action_button))
        self.view = QTextBrowser()
        self.view.setOpenLinks(False)
        self.view.anchorClicked.connect(self.follow)
        self.view.document().setDocumentMargin(18)
        self.view.setAccessibleName("使用指南正文")
        box.addWidget(self.view,1)
        split.addWidget(right)
        split.setSizes([220,880])
        layout.addWidget(split,1)
        self.list.setCurrentRow(0)

    def actions(self):
        w = self.w
        def inbox():
            row = w.db.execute("SELECT flow_key FROM projects WHERE id=?",(w.pid,)).fetchone()
            folder = Path(w.home)/"inbox"/row[0]
            folder.mkdir(parents=True,exist_ok=True)
            QDesktopServices.openUrl(QUrl.fromLocalFile(str(folder)))
        def export():
            from PySide6.QtWidgets import QFileDialog,QMessageBox
            from .projects import export_example
            folder = QFileDialog.getExistingDirectory(self,"选择示例保存目录")
            if folder:
                QMessageBox.information(self,"示例已导出",str(export_example(folder)))
        return {"briefs":("打开任务书收件箱",inbox),"workflow":("导出可运行示例",export),
                "prerequisites":("打开工人与额度",lambda:w.tabs.setCurrentIndex(3)),
                "templates":("从模板新建任务组",w.do(w.create_from_template)),
                "human":("开始集中处理",w.do(w.start_batch)),
                "insights":("打开复盘与绩效",lambda:w.tabs.setCurrentWidget(w.insights_view.parentWidget())),
                "troubleshooting":("打开环境检测",lambda:w.tabs.setCurrentIndex(4))}

    def show_topic(self, key):
        if not key:
            return
        self.key = key
        try:
            self.markdown = guide.render(key,self.w.db,self.w.home,self.w.pid)
        except (OSError,ValueError) as exc:
            self.markdown = f"# 无法打开\n\n{exc}"
        position = self.view.verticalScrollBar().value() if key==getattr(self,"shown",None) else 0
        self.view.setMarkdown(self.markdown)
        self.view.verticalScrollBar().setValue(position)
        self.shown = key
        self.snippet.clear()
        for block in guide.snippets(self.markdown):
            first = next((line for line in block.splitlines() if line.strip()),"")
            self.snippet.addItem(first[:70]+("…" if len(first)>70 else ""),block)
        self.snippet.setEnabled(bool(self.snippet.count()))
        self.copy_button.setEnabled(bool(self.snippet.count()))
        self.refresh_button.setVisible(key in ("prerequisites","templates","cli"))
        action = self.actions().get(key)
        self.action_button.setVisible(bool(action))
        if action:
            self.action_button.setText(action[0])

    def open(self, key):
        for n in range(self.list.count()):
            item = self.list.item(n)
            if item.data(Qt.ItemDataRole.UserRole)==key:
                item.setHidden(False)
                self.list.setCurrentItem(item)
                self.show_topic(key)
                return

    def filter(self, text):
        keys = set(guide.search(text))
        for n in range(self.list.count()):
            item = self.list.item(n)
            item.setHidden(item.data(Qt.ItemDataRole.UserRole) not in keys)
        visible = [self.list.item(n) for n in range(self.list.count()) if not self.list.item(n).isHidden()]
        if visible and (self.list.currentItem() is None or self.list.currentItem().isHidden()):
            self.list.setCurrentItem(visible[0])
        if text.strip():
            self.view.find(text.strip())

    def copy(self):
        block = self.snippet.currentData()
        if block:
            QApplication.clipboard().setText(block)
            self.w.notice("已复制："+self.snippet.currentText())

    def run_action(self):
        action = self.actions().get(self.key)
        if action:
            action[1]()

    def follow(self, url):
        if url.scheme()=="guide":
            self.open(url.path().strip("/") or url.host())
        elif url.scheme()=="gls":
            self.w.follow_project_link(url)
        elif url.scheme() in ("http","https","file"):
            QDesktopServices.openUrl(url)

"""Review evidence and record the operator's decision in one workbench window."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import csv
import sqlite3
from pathlib import Path

from PySide6.QtCore import QAbstractTableModel, QModelIndex, QTimer, Qt
from PySide6.QtWidgets import (QAbstractItemView, QComboBox, QDialog, QFileDialog, QInputDialog, QLabel, QLineEdit,
                               QMessageBox, QPlainTextEdit, QSplitter, QTableView, QTextBrowser, QVBoxLayout, QWidget)

from . import handoff, item_control, review_materials, store
from .widgets import EvidencePane, bar, button


REVIEW_WORKERS = ThreadPoolExecutor(max_workers=2,thread_name_prefix="review-submit")


def publish_report(home, project):
    with closing(store.connect(home)) as db:
        try:
            handoff.on_progress(db,home,project)
        except (OSError,ValueError,sqlite3.Error) as exc:
            store.event(db,"HANDOFF",f"签收已保存，交付报告待生成：{exc}",project)


def submit_decision(home, item, decision, action, target, notes, delivery_run, tables, expected):
    saved = None
    with closing(store.connect(home)) as db:
        try:
            if tables:
                saved = review_materials.save(db,item,decision,tables)
            message = item_control.control(db,item,action,target,notes,decision_id=decision,
                                           delivery_run=delivery_run,expected_materials=expected if saved is None else saved,
                                           defer_report=True)
        except (OSError,ValueError,sqlite3.Error) as exc:
            return saved,None,str(exc)
        try:
            report = db.execute("SELECT project FROM work_items WHERE id=? AND status='DONE'",(item,)).fetchone()
            if report and not store.daemon_online(db):
                REVIEW_WORKERS.submit(publish_report,home,report["project"])
        except (ValueError,RuntimeError,sqlite3.Error):
            pass  # The committed decision remains valid and the dispatcher can recover the report.
    return saved,message,None


class TableModel(QAbstractTableModel):
    def __init__(self, material, sheet, parent, *, editable=True):
        super().__init__(parent)
        self.material = material
        self.sheet = sheet
        self.editable = editable
        self.rows, self.columns = material.size(sheet)

    def rowCount(self, parent=QModelIndex()):
        return 0 if parent.isValid() else self.rows

    def columnCount(self, parent=QModelIndex()):
        return 0 if parent.isValid() else self.columns

    def data(self, index, role):
        if index.isValid() and role in (Qt.ItemDataRole.DisplayRole, Qt.ItemDataRole.EditRole):
            return self.material.value(self.sheet, index.row(), index.column())
        return None

    def headerData(self, section, orientation, role):
        if role == Qt.ItemDataRole.DisplayRole:
            if orientation == Qt.Orientation.Horizontal and self.material.workbook is None and self.rows:
                return self.material.value(self.sheet, 0, section)
            return section + 1
        return None

    def flags(self, index):
        flags = super().flags(index)
        if self.editable and index.isValid() and self.material.editable(self.sheet, index.row(), index.column()):
            flags |= Qt.ItemFlag.ItemIsEditable
        return flags

    def setData(self, index, value, role=Qt.ItemDataRole.EditRole):
        if role != Qt.ItemDataRole.EditRole or not self.flags(index) & Qt.ItemFlag.ItemIsEditable:
            return False
        self.material.edit(self.sheet, index.row(), index.column(), str(value))
        self.dataChanged.emit(index, index, [Qt.ItemDataRole.DisplayRole, Qt.ItemDataRole.EditRole])
        return True


class TablePreview(QWidget):
    def __init__(self, material, *, editable=True):
        super().__init__()
        self.material = material
        self.editable = editable
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        self.sheet = QComboBox()
        self.sheet.addItems(material.sheets)
        self.sheet.setVisible(len(material.sheets) > 1)
        self.grid = QTableView()
        self.grid.setAlternatingRowColors(True)
        self.grid.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.grid.horizontalHeader().setDefaultSectionSize(148)
        self.grid.verticalHeader().setDefaultSectionSize(27)
        if editable:
            self.fill_cells = button("批量填入所选格", self.fill)
            self.fill_cells.setEnabled(False)
            layout.addLayout(bar(self.sheet, None, self.fill_cells))
        elif len(material.sheets) > 1:
            layout.addLayout(bar(self.sheet, None))
        else:
            self.sheet.setParent(self)
        layout.addWidget(self.grid, 1)
        if editable:
            label = QLabel("双击可编辑单元格。按住 Shift 选择连续区域，再批量填入。")
            label.setObjectName("muted")
            label.setWordWrap(True)
            layout.addWidget(label)
        else:
            self.grid.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.sheet.currentTextChanged.connect(self.show_sheet)
        if material.sheets:
            self.show_sheet(material.sheets[0])

    def show_sheet(self, sheet):
        old = self.grid.model()
        model = TableModel(self.material, sheet, self.grid, editable=self.editable)
        self.grid.setModel(model)
        if old is not None:
            old.deleteLater()
        if model.rows and self.material.workbook is None:
            self.grid.setRowHidden(0, True)
        if not self.editable and model.columns <= 30:
            self.grid.horizontalHeader().setResizeContentsPrecision(20)
            self.grid.resizeColumnsToContents()
            for col in range(model.columns):
                self.grid.setColumnWidth(col, min(330, max(64, self.grid.columnWidth(col))))
        if self.editable:
            self.fill_cells.setEnabled(False)
            self.grid.selectionModel().selectionChanged.connect(
                lambda *_: self.fill_cells.setEnabled(self.grid.selectionModel().hasSelection()))

    def fill(self):
        model = self.grid.model()
        selected = [i for i in self.grid.selectedIndexes() if model.flags(i) & Qt.ItemFlag.ItemIsEditable]
        if not selected:
            QMessageBox.information(self, "没有可填写的单元格", "请选择可编辑的单元格。公式和合并占位格不能填写。")
            return
        value, accepted = QInputDialog.getText(self, "批量填写", f"输入要填入所选 {len(selected)} 格的内容")
        if accepted:
            for index in selected:
                model.setData(index, value)


class ReviewDialog(QDialog):
    def __init__(self, window, item, decision, title, issue, files, actions, targets, default_target, *,
                 external_evidence=False, republish_run=None):
        super().__init__(window)
        self.db, self.item, self.decision = window.db, item, decision
        self.actions = actions
        self.external_evidence = external_evidence
        self.republish_run = republish_run
        self.files = list(dict.fromkeys(Path(p).resolve() for p in files if p))
        self.prior = review_materials.submitted(self.db, item)
        self.current = review_materials.revisions(self.db, decision)
        self.saved = {**self.prior, **self.current}
        self.tables = {}
        self.message = None
        self.evidence = None
        self.pending_submission = None
        self.submit_timer = QTimer(self)
        self.submit_timer.timeout.connect(self.finish_submission)
        self.setWindowTitle(f"核对与处理 · {title}")
        self.resize(1140, 760)
        root = QVBoxLayout(self)
        split = QSplitter()
        root.addWidget(split, 1)

        left = QWidget()
        left.setMinimumWidth(270)
        left_layout = QVBoxLayout(left)
        heading = QLabel("工单与验收要求")
        heading.setObjectName("section")
        left_layout.addWidget(heading)
        context = QTextBrowser()
        context.setOpenLinks(False)
        context.setHtml(issue)
        left_layout.addWidget(context, 1)
        split.addWidget(left)

        right = QWidget()
        self.materials_layout = QVBoxLayout(right)
        heading = QLabel("验收材料")
        heading.setObjectName("section")
        self.withdraw_button = button("撤销本次补录", self.withdraw)
        self.materials_layout.addLayout(bar(heading, None, self.withdraw_button, button("补充本地文件…", self.add_files)))
        self.search = QLineEdit()
        self.search.setPlaceholderText("按文件名查找材料")
        self.search.setClearButtonEnabled(True)
        self.search.textChanged.connect(self.find_materials)
        self.materials_layout.addWidget(self.search)
        self.show_materials()
        split.addWidget(right)
        split.setStretchFactor(1, 1)
        split.setSizes([370, 740])
        split.setChildrenCollapsible(False)

        self.action = QComboBox()
        self.action.setPlaceholderText("选择如何处理")
        for key, label, effect in actions:
            self.action.addItem(label, key)
        self.action.setCurrentIndex(-1)
        self.target = QComboBox()
        for stage in targets:
            self.target.addItem(f"{stage['name']} · {stage['id']}", stage["id"])
        index = self.target.findData(default_target)
        if index >= 0:
            self.target.setCurrentIndex(index)
        root.addLayout(bar(QLabel("处理决定"), self.action, self.target, None))
        self.effect = QLabel()
        self.effect.setWordWrap(True)
        root.addWidget(self.effect)
        self.notes = QPlainTextEdit()
        self.notes.setFixedHeight(80)
        root.addWidget(self.notes)
        self.status = QLabel()
        self.status.setWordWrap(True)
        self.status.setObjectName("muted")
        root.addWidget(self.status)
        self.confirm = button("提交决定", self.submit, True)
        root.addLayout(bar(button("保存补录", self.save), None, button("关闭", self.reject), self.confirm))
        self.action.currentIndexChanged.connect(self.show_action)
        self.show_action()
        self.saved_status()

    def show_action(self):
        action = self.action.currentData()
        self.confirm.setEnabled(bool(action))
        self.target.setVisible(action == "return")
        required = action in ("answer", "return", "accept", "project_review")
        self.notes.setPlaceholderText("补充文件，或在此填写签认结论" if self.external_evidence and action=="answer"
                                      else "填写处理意见" + ("（必填）" if required else "（选填）"))
        self.effect.setText(self.actions[self.action.currentIndex()][2] if action else "可先保存补录，稍后再提交决定。")

    def selected_file(self):
        return self.evidence.choose.currentData() if isinstance(self.evidence, EvidencePane) else None

    def source_for(self, path):
        return next((source for source, version in self.saved.items() if version == path), path)

    def show_materials(self, source=None):
        if self.evidence is not None:
            self.materials_layout.removeWidget(self.evidence)
            self.evidence.deleteLater()
        originals = self.saved.keys()
        paths = list(dict.fromkeys([*(Path(p) for p in originals), *self.files]))
        paths.sort(key=lambda p: (str(p) not in self.saved, p.suffix.lower() not in review_materials.TABLE_FILES))
        if paths:
            display = [Path(self.saved.get(str(p), str(p))) for p in paths]
            labels = {Path(path): ["已补录"] for path in self.saved.values()}
            # Keep the selected file when saving a new version of it.
            wanted = Path(self.saved.get(source, source)) if source else None
            index = display.index(wanted) if wanted in display else 0
            self.evidence = EvidencePane(display, labels, index, table_preview=self.preview)
            for i, path in enumerate(display):
                if path in labels:
                    self.evidence.choose.setItemText(i, f"{self.evidence.choose.itemText(i)}（已补录）")
            self.evidence.choose.currentIndexChanged.connect(self.update_withdraw)
        else:
            self.evidence = QLabel("这项决定还没有附件。可补充文件，或直接填写处理意见。")
            self.evidence.setWordWrap(True)
        self.materials_layout.insertWidget(2, self.evidence, 1)
        self.search.setVisible(len(paths) > 1)
        self.find_materials(self.search.text())
        self.update_withdraw()

    def find_materials(self, text):
        if not isinstance(self.evidence, EvidencePane):
            return
        count = self.evidence.filter_by_name(text)
        self.search.setToolTip(f"找到 {count} 份材料" if count else "没有匹配的材料")

    def update_withdraw(self, *_):
        self.withdraw_button.setEnabled(self.selected_file() in self.current.values())

    def preview(self, path):
        if path.suffix.lower() not in review_materials.TABLE_FILES:
            return None
        source = self.source_for(str(path))
        try:
            if source not in self.tables:
                self.tables[source] = review_materials.MaterialTable(source, self.saved.get(source))
            return TablePreview(self.tables[source])
        except (csv.Error, ImportError) as exc:
            raise ValueError(f"无法在工作台内打开此表格：{exc}") from exc

    def saved_status(self):
        count = len(self.current)
        self.status.setText(f"本次已保存 {count} 份补录材料，提交决定时会随意见交给后续工人。"
                            if count else "补录会另存一份，保留原始回件。")

    def save(self, *, additions=()):
        changed = [key for key, table in self.tables.items() if table.edits]
        if not (changed or additions):
            return True
        source = str(Path(additions[0]).resolve()) if additions else self.source_for(self.selected_file())
        try:
            new = review_materials.save(self.db, self.item, self.decision, self.tables.values(), additions)
        except (OSError, ValueError, sqlite3.Error) as exc:
            QMessageBox.warning(self, "补录未保存", str(exc))
            return False
        self.saved = new
        self.current = review_materials.revisions(self.db, self.decision)
        for key in changed:
            del self.tables[key]
        self.show_materials(source)
        self.saved_status()
        return True

    def withdraw(self):
        path = self.selected_file()
        source = self.source_for(path)
        if QMessageBox.question(self, "撤销补录", f"撤销本次对「{Path(path).name}」的补录？") != QMessageBox.StandardButton.Yes:
            return
        try:
            review_materials.withdraw(self.db, self.item, self.decision, path)
        except (OSError, ValueError, sqlite3.Error) as exc:
            QMessageBox.warning(self, "补录未撤销", str(exc))
            return
        self.tables.pop(source, None)
        del self.current[source]
        self.saved = {**self.prior, **self.current}
        self.show_materials(source)
        self.saved_status()

    def add_files(self):
        files, _ = QFileDialog.getOpenFileNames(self, "选择要补充的验收材料")
        if files:
            self.save(additions=[p for p in files if str(Path(p).resolve()) not in self.saved])

    def submit(self):
        if self.pending_submission is not None:
            return
        action = self.action.currentData()
        notes = self.notes.toPlainText().strip()
        external_answer = self.external_evidence and action=="answer"
        if action in ("answer", "return", "accept", "project_review") and not (notes or external_answer):
            self.notes.setFocus()
            self.status.setText("请先填写处理意见，再提交决定。")
            return
        tables = [table for table in self.tables.values() if table.edits]
        if external_answer and not (notes or self.current or tables):
            self.notes.setFocus()
            self.status.setText("请补充本次所缺的文件，或填写签认结论。")
            return
        target = self.target.currentData() if action == "return" else None
        self.status.setText("正在提交决定…")
        self.setEnabled(False)
        self.pending_submission = REVIEW_WORKERS.submit(
            submit_decision,store.data_dir(self.db),self.item,self.decision,action,target,notes,
            self.republish_run if action=="republish" else None,tables,dict(self.saved))
        self.submit_timer.start(50)

    def finish_submission(self):
        if not self.pending_submission or not self.pending_submission.done():
            return
        future = self.pending_submission
        self.pending_submission = None
        self.submit_timer.stop()
        self.setEnabled(True)
        try:
            saved,self.message,error = future.result()
        except Exception as exc:
            saved,error = None,str(exc)
        if error:
            if saved is not None:
                self.saved = saved
                self.current = review_materials.revisions(self.db,self.decision)
                self.tables = {key:table for key,table in self.tables.items() if not table.edits}
                self.show_materials()
                self.saved_status()
            else:
                self.status.setText("提交未完成，可核对后重试。")
            QMessageBox.warning(self,"决定未提交",error)
            return
        self.accept()

    def reject(self):
        if self.pending_submission is not None:
            return
        if any(table.edits for table in self.tables.values()):
            result = QMessageBox.question(self, "关闭核对窗口", "还有未保存的补录。确定放弃这些编辑并关闭？",
                                          QMessageBox.StandardButton.Discard | QMessageBox.StandardButton.Cancel,
                                          QMessageBox.StandardButton.Cancel)
            if result != QMessageBox.StandardButton.Discard:
                return
        super().reject()

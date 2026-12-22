"""The completed work item's accepted files, material revisions and human decisions."""
import csv
import json
import re
from datetime import datetime
from html import escape
from pathlib import Path

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QDialog, QLabel, QLineEdit, QSplitter, QTabWidget, QTextBrowser, QVBoxLayout, QWidget

from . import delivery_gate, review_materials
from .item_control import EXTERNAL_EVIDENCE
from .publication import review_attachments
from .review_ui import TablePreview
from .widgets import EvidencePane, bar, button
from .workflow import absolute_delivery


SIGNOFF = re.compile(r"sign[-_ ]?off|approval|签收|签认|定调", re.I)
APPROVALS = {"approve": "项目方批准", "accept": "人工判断通过", "project_review": "项目方签收本阶段"}


def date_text(stamp):
    return datetime.fromtimestamp(stamp).strftime("%Y-%m-%d %H:%M") if stamp else ""


def delivery_materials(flow, metadata, runs):
    meta = absolute_delivery(flow, metadata)
    official, snapshots = {}, {}
    delivery = meta.get("delivery")
    if isinstance(delivery, str) and delivery.strip():
        root = Path(delivery).resolve()
        recorded = meta.get("accepted_files") or {}
        saved_text = meta.get("accepted_text") or {}
        for name in dict.fromkeys([*recorded, *saved_text]):
            path = (root / name).resolve()
            if path.is_relative_to(root):
                official[path] = ["已验收"]
                text = saved_text.get(name)
                if isinstance(text, str):
                    snapshots[path] = text
        for name in delivery_gate.inspect(flow, meta, all_matches=True)[0]:
            official.setdefault(Path(name).resolve(), ["工单交付"])
        outputs = meta.get("outputs") or []
        for name in outputs if isinstance(outputs, list) else [outputs]:
            if isinstance(name, str) and name.strip() and not any(char in name for char in "*?[]"):
                path = (root / name).resolve()
                if path.is_relative_to(root):
                    official.setdefault(path, ["工单交付"])
    for run in runs:
        result = json.loads(run["result"] or "{}")
        for published in result.get("publication", []):
            official.setdefault(Path(published["target"]), ["正式发布"])
    evidence = official.copy()
    for run in runs:
        result = json.loads(run["result"] or "{}")
        for name in review_attachments(result):
            if isinstance(name, str) and name.strip():
                evidence.setdefault(Path(name).absolute(), [f"历史回件 · 运行 {run['id']}"])
    return official, evidence, snapshots


def description(path, snapshot):
    header = snapshot.split("\n", 1)[0] if snapshot else ""
    if "商务核实" in header and "报价" in header:
        return "报价与商务核实"
    if SIGNOFF.search(path.name) or "project-review" in path.parts:
        return "签收记录" if path.suffix.lower() in (".md", ".txt") else "签认明细"
    if re.search(r"quote|quotation|报价", path.name, re.I):
        return "报价"
    return ""


class ArchivedFiles(QWidget):
    def __init__(self, sources, empty, *, snapshots=None, searchable=True):
        super().__init__()
        self.snapshots = snapshots or {}
        self.evidence = None
        layout = QVBoxLayout(self)
        if not sources:
            label = QLabel(empty)
            label.setWordWrap(True)
            layout.addWidget(label)
            layout.addStretch()
            return
        paths = list(sources)
        self.evidence = EvidencePane(paths, sources, 0, table_preview=self.preview, snapshots=self.snapshots)
        for index, path in enumerate(paths):
            title = description(path, self.snapshots.get(path))
            source = sources[path][0]
            label = " · ".join(part for part in (title, path.name, source) if part)
            self.evidence.choose.setItemText(index, label)
        if searchable and len(paths) > 1:
            search = QLineEdit()
            search.setPlaceholderText("按文件名或材料名称查找")
            search.setClearButtonEnabled(True)
            search.textChanged.connect(lambda text: search.setToolTip(f"匹配 {self.evidence.filter_by_name(text)} 份材料"))
            layout.addWidget(search)
        layout.addWidget(self.evidence, 1)

    def preview(self, path):
        if path.suffix.lower() not in review_materials.TABLE_FILES:
            return None
        snapshot = self.snapshots.get(path) if path.suffix.lower() != ".xlsx" else None
        try:
            return TablePreview(review_materials.MaterialTable(path, snapshot=snapshot), editable=False)
        except csv.Error as exc:
            raise ValueError(f"无法读取这份表格：{exc}") from exc


class ArchiveDialog(QDialog):
    def __init__(self, window, item, runs, flow):
        super().__init__(window)
        self.setWindowTitle(f"{item['external_id']} · 验收归档")
        self.resize(1140, 740)
        root = QVBoxLayout(self)
        title = QLabel(f"{item['external_id']} · {item['title']}")
        title.setTextFormat(Qt.TextFormat.PlainText)
        title.setObjectName("heading")
        root.addWidget(title)
        tabs = QTabWidget()
        root.addWidget(tabs, 1)
        official, files, snapshots = delivery_materials(flow, json.loads(item["metadata"] or "{}"), runs)
        versions = {}
        for row in review_materials.history(window.db, item["id"]):
            if row["withdrawn"]:
                state = "已撤销"
            elif not row["latest"]:
                state = "旧版本"
            elif row["action"] in review_materials.SUBMITTED_ACTIONS:
                state = "已随决定提交"
            else:
                state = "仅保存"
            label = " · ".join(filter(None, [f"决定 #{row['decision']}", date_text(row["saved"]), state]))
            versions[Path(row["path"])] = [label]

        self.files = ArchivedFiles(files, "这个工单暂无已登记的交付材料。", snapshots=snapshots)
        tabs.addTab(self.files, "交付材料")
        self.versions = ArchivedFiles(versions, "这个工单没有在「核对与处理」保存过补录版本。已验收文件可在「交付材料」查看。")
        tabs.addTab(self.versions, "补录版本")

        split = QSplitter()
        self.decisions = QTextBrowser()
        self.decisions.setOpenLinks(False)
        records = []
        args = ", ".join("?" for _ in APPROVALS)
        for row in window.db.execute(f"""SELECT id,action,notes,resolved,reviewed_run
                FROM decisions WHERE item=? AND resolved IS NOT NULL AND
                (action IN ({args}) OR (reason=? AND action='answer'))
                ORDER BY resolved DESC,id DESC""", (item["id"], *APPROVALS, EXTERNAL_EVIDENCE)):
            label = APPROVALS.get(row["action"], "项目方补证或签认答复")
            record = f"#{row['id']} · {label} · {date_text(row['resolved'])}"
            reviewed = f"<p>关联回件 · 运行 {row['reviewed_run']}</p>" if row["reviewed_run"] is not None else ""
            notes = escape(row["notes"] or "已确认").replace("\n", "<br>")
            records.append(f"<h3>{escape(record)}</h3><p>{notes}</p>{reviewed}")
        self.decisions.setHtml("".join(records) or "<p>这个工单没有人工签收决定。</p>")
        self.decisions.setMinimumWidth(265)
        split.addWidget(self.decisions)
        documents = {path: official[path] for path in sorted(official, key=lambda p: p.suffix.lower() not in (".md", ".txt"))
                     if SIGNOFF.search(path.name) or "project-review" in path.parts}
        self.signoffs = ArchivedFiles(documents, "签收意见见左侧。工单未登记单独的签收文件。",
                                      snapshots=snapshots, searchable=False)
        split.addWidget(self.signoffs)
        split.setChildrenCollapsible(False)
        split.setSizes([380, 710])
        tabs.addTab(split, "签收记录")
        root.addLayout(bar(None, button("关闭", self.accept)))

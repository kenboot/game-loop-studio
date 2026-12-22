"""新建任务组：选所属项目（可新建）、任务组名称和流程来源（空白、模板或复制已有任务组的流程）。

层级：项目（例如一款游戏「纸上花园」）→ 任务组（例如一批外包「ICON-A」，各自一套流程）→ 工作项（任务板上的每一行）。"""
from collections import Counter

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (QComboBox,QDialog,QDialogButtonBox,QFormLayout,QLabel,QLineEdit,QVBoxLayout)

from . import projects,store


def umbrellas(db):
    """Projects in the order they were first created."""
    return list(dict.fromkeys(r[0] for r in db.execute("SELECT umbrella FROM projects ORDER BY id") if r[0]))


def sources(db):
    """[(label, source, description)] for the flow choice: blank, templates, then existing task groups."""
    found = [("先不定流程（拆分任务书后再推荐或设计）",("blank",None),
              "先放一个占位流程。导入任务书、拆分出工作项后，任务书预览会按拆分结果推荐合适的流程，"
              "或让 Loop 助手据此设计一套，开工前一键换上。已确定要用的模板或已有流程时再在这里选。")]
    for t in projects.templates():
        found.append((f"模板 · {t['name']}",("template",t["key"]),t["description"]))
    rows = db.execute("SELECT id,name,umbrella FROM projects ORDER BY id").fetchall()
    labels = [f"{row['umbrella']} / {store.group_label(row['name'])}" for row in rows]
    counts = Counter(labels)
    for row,label in zip(rows,labels):
        if counts[label]>1:
            label += f"（#{row['id']}）"
        found.append((f"复制任务组流程 · {label}",("copy",row["id"]),
                      "复制这个任务组当前运行的流程和流程包文件，不带工作项。"))
    return found


def new_group(window, umbrella=None, source=None, fresh_project=False):
    """Ask for project, task group name and flow source. Returns (pid, examples, title) or None if cancelled."""
    db = window.db
    dlg = QDialog(window)
    dlg.setWindowTitle("新建项目" if fresh_project else "新建任务组")
    dlg.setMinimumWidth(520)
    box = QVBoxLayout(dlg)
    intro = QLabel("项目是一款游戏或一部作品；任务组是项目里的一批工作（例如 ICON-A、第一卷），"
                   "每个任务组有自己的流程和任务板。")
    intro.setWordWrap(True)
    intro.setObjectName("muted")
    box.addWidget(intro)
    form = QFormLayout()
    form.setSpacing(10)
    project = QComboBox()
    project.setEditable(True)
    project.addItems(umbrellas(db))
    project.setCurrentText("" if fresh_project else (umbrella or ""))
    project.lineEdit().setPlaceholderText("例如 纸上花园（输入新名称即新建项目）")
    name = QLineEdit()
    name.setPlaceholderText("例如 ICON-B、第一卷、主菜单界面")
    flow = QComboBox()
    choices = sources(db)
    for label,value,_ in choices:
        flow.addItem(label,value)
    if source:
        flow.setCurrentIndex(max(0,next((i for i,(_,v,_) in enumerate(choices) if v==tuple(source)),0)))
    about = QLabel()
    about.setWordWrap(True)
    about.setObjectName("muted")
    default = {"name":""}
    def describe(*_):
        index = flow.currentIndex()
        about.setText(choices[index][2] if 0<=index<len(choices) else "")
        template = choices[index][1][0]=="template"
        default["name"] = choices[index][0].removeprefix("模板 · ") if template else ""
        name.setPlaceholderText(f"留空则用「{default['name']}」" if template else "例如 ICON-B、第一卷、主菜单界面")
    flow.currentIndexChanged.connect(describe)
    describe()
    form.addRow("所属项目",project)
    form.addRow("任务组名称",name)
    form.addRow("流程",flow)
    form.addRow("",about)
    box.addLayout(form)
    error = QLabel()
    error.setObjectName("error")
    error.setWordWrap(True)
    error.hide()
    box.addWidget(error)
    buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok|QDialogButtonBox.StandardButton.Cancel)
    buttons.button(QDialogButtonBox.StandardButton.Ok).setText("创建")
    buttons.button(QDialogButtonBox.StandardButton.Ok).setObjectName("primary")
    box.addWidget(buttons)
    result = {}
    def create():
        title = name.text().strip() or default["name"]
        try:
            pid,examples = projects.create_group(db,window.home,project.currentText(),title,flow.currentData())
        except (OSError,ValueError) as exc:
            error.setText(str(exc))
            error.show()
            return
        result.update(pid=pid,examples=examples,title=projects.full_name(project.currentText().strip(),title))
        dlg.accept()
    buttons.accepted.connect(create)
    buttons.rejected.connect(dlg.reject)
    (project if fresh_project or not umbrella else name).setFocus(Qt.FocusReason.OtherFocusReason)
    if dlg.exec()!=QDialog.DialogCode.Accepted:
        return None
    return result["pid"],result["examples"],result["title"]

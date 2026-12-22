"""「任务组设定」：交付方式、完成标准、本组规则、阶段分工。新建带游戏接入阶段的任务组时也会先打开它。"""
from PySide6.QtWidgets import (QDialog,QDialogButtonBox,QFrame,QHBoxLayout,QLabel,QLineEdit,
    QListWidget,QListWidgetItem,QMessageBox,QPlainTextEdit,QVBoxLayout,QWidget)
from PySide6.QtCore import Qt
import json

from . import group_policy as policy
from .widgets import button,heading


def section(text):
    label = QLabel(text)
    label.setObjectName("section")
    return label


def note(text):
    label = QLabel(text)
    label.setWordWrap(True)
    label.setObjectName("muted")
    return label


class GroupSettingsDialog(QDialog):
    def __init__(self, window, pid, intro=""):
        super().__init__(window)
        self.w,self.pid = window,pid
        self.data = policy.settings(window.db,pid)
        self.setWindowTitle("任务组设定 · "+window.project_title())
        self.resize(820,860)
        layout = QVBoxLayout(self)
        layout.setSpacing(10)
        layout.addWidget(heading("任务组设定"))
        layout.addWidget(note(intro or "这里定下本组的交付边界和规则。所有工人的交接说明、人工签收的问题都会附上这些内容，"
                                       "你不必在每个决定里重复说明。"))
        # 1 · delivery
        from .production_boundary import PROJECT_SIDE
        layout.addWidget(section("制作与验收边界"))
        layout.addWidget(note(PROJECT_SIDE))
        # what in the group contradicts the boundary, named one by one, and the one-click remedy
        self.conflicts = QFrame()
        cbox = QVBoxLayout(self.conflicts)
        cbox.setContentsMargins(0,0,0,0)
        cbox.addWidget(section("和交付边界的矛盾"))
        self.conflict_note = note("")
        cbox.addWidget(self.conflict_note)
        self.conflict_list = QListWidget()
        self.conflict_list.setWordWrap(True)
        self.conflict_list.setMaximumHeight(150)
        cbox.addWidget(self.conflict_list)
        # tasks only worded like project-side work: nothing is frozen until a person says whose they are
        self.guess_box = QWidget()
        gbox = QVBoxLayout(self.guess_box)
        gbox.setContentsMargins(0,0,0,0)
        gbox.addWidget(section("待确认归属"))
        gbox.addWidget(note("这些工作项的工单读起来像项目方自己的工作，但没有写明由谁执行。确认前照常派单，不会被冻结。"
                            "勾选后确认：是项目方的工作就冻结并列为交付后的项目方待办；是工人的活以后不再提醒。"))
        self.guess_list = QListWidget()
        self.guess_list.setWordWrap(True)
        self.guess_list.setMaximumHeight(130)
        gbox.addWidget(self.guess_list)
        guess_row = QHBoxLayout()
        guess_row.addStretch(1)
        guess_row.addWidget(button("勾选的是工人的活",lambda:self.confirm_owner("workbench")))
        guess_row.addWidget(button("勾选的是项目方的工作",lambda:self.confirm_owner("project")))
        gbox.addLayout(guess_row)
        cbox.addWidget(self.guess_box)
        self.fix_button = button("按边界处理",self.fix_conflicts)
        fix_row = QHBoxLayout()
        fix_row.addStretch(1)
        fix_row.addWidget(self.fix_button)
        cbox.addLayout(fix_row)
        layout.addWidget(self.conflicts)
        # 2 · completion standard
        layout.addWidget(section("完成标准"))
        layout.addWidget(note("本组怎样才算做完。复核工人按它判断，人工签收的问题后面也会附上它。"))
        self.standard = QPlainTextEdit(self.data["standard"] or policy.STANDARDS[policy.FILES])
        self.standard.setMaximumHeight(110)
        layout.addWidget(self.standard)
        layout.addWidget(section("复核认可的证据"))
        layout.addWidget(note("复核工人只按这些证据判断；范围以外的证据（例如本组不验收的游戏内实测）缺失，不会再成为找你确认的理由。"))
        self.evidence = QPlainTextEdit(policy.evidence_scope(window.db,pid))
        self.evidence.setMaximumHeight(80)
        layout.addWidget(self.evidence)
        # 3 · rules
        layout.addWidget(section("本组规则"))
        layout.addWidget(note("所有阶段的工人都会遵守。在「需你决定」处理时勾选「作为本组规则」，你的判断会自动加到这里。"))
        self.rules = QListWidget()
        self.rules.setWordWrap(True)
        layout.addWidget(self.rules,1)
        self.new_rule = QLineEdit()
        self.new_rule.setPlaceholderText("新增一条规则，例如：首轮只交 8 组首样，签收后再做余量变体")
        layout.addLayout(self.inline(self.new_rule,button("添加规则",self.add_rule),button("停用选中规则",self.drop_rule)))
        # 4 · who works which stage: the group's choice, never written into the flow
        layout.addWidget(section("阶段分工"))
        layout.addWidget(note("流程只写每个阶段需要什么能力；谁优先来做在这里定。偏好只决定先找谁，首选不可用时会自动换给其他具备能力的工人。"
                              "自动匹配时，限接指定阶段的工人（例如 Kimi Code）须在这里点名。单项指派可在工作项中设置。验收名单在「设置 → 验收指派」。"))
        self.prefs = QListWidget()
        self.prefs.setWordWrap(True)
        layout.addWidget(self.prefs,1)
        from PySide6.QtWidgets import QComboBox
        from .flows import project_flow
        from .assignments import is_review
        self.pref_stage = QComboBox()
        for stage in project_flow(window.db,pid)["stages"]:
            if stage["kind"]=="agent" and not is_review(stage):
                self.pref_stage.addItem(stage.get("name",stage["id"]),stage["id"])
        self.pref_worker = QComboBox()
        for w in window.db.execute("SELECT id,name,backend FROM workers WHERE backend!='script' ORDER BY id"):
            self.pref_worker.addItem(w["name"],w["id"])
        self.pref_when = QLineEdit()
        self.pref_when.setPlaceholderText("条件（可选）：字段=值，例如 ruling=定稿返修")
        layout.addLayout(self.inline(self.pref_when,self.pref_stage,self.pref_worker,
                                     button("添加偏好",self.add_preference),button("删除选中",self.drop_preference)))
        self.error = QLabel()
        self.error.setObjectName("error")
        self.error.setWordWrap(True)
        self.error.hide()
        layout.addWidget(self.error)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Save|QDialogButtonBox.StandardButton.Cancel)
        buttons.button(QDialogButtonBox.StandardButton.Save).setText("保存设定")
        buttons.button(QDialogButtonBox.StandardButton.Cancel).setText("取消")
        buttons.accepted.connect(self.save)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)
        self.result_message = None
        self.fixed = []
        self.load_rules()
        self.load_preferences()
        self.load_conflicts()
        self.sync()

    def load_conflicts(self):
        from .boundary import group_problems,unconfirmed
        try:
            problems = group_problems(self.w.db,self.pid,cli=False,guesses=False)
            guesses = unconfirmed(self.w.db,self.pid)
        except (ValueError,OSError) as exc:
            problems,guesses = [("error",f"体检没有完成：{exc}")],[]
        self.conflict_list.clear()
        for level,message in problems:
            self.conflict_list.addItem(QListWidgetItem(("错误：" if level=="error" else "提醒：")+message))
        self.conflict_list.setVisible(bool(problems))
        self.guess_list.clear()
        for item,why in guesses:
            entry = QListWidgetItem(f"{item['external_id']} {item['title']}（{why}）"
                                    +("　正在执行" if item["status"]=="RUNNING" else ""))
            entry.setFlags(entry.flags()|Qt.ItemFlag.ItemIsUserCheckable)
            entry.setCheckState(Qt.CheckState.Unchecked)
            entry.setData(Qt.ItemDataRole.UserRole,item["external_id"])
            self.guess_list.addItem(entry)
        self.problem_count,self.guess_count = len(problems),len(guesses)
        errors = sum(level=="error" for level,_ in problems)
        self.conflict_note.setText(f"{errors} 处矛盾会让相关工作一直卡住，另有 {len(problems)-errors} 条提醒"
                                   +(f"、{len(guesses)} 项待确认归属" if guesses else "")+"。"
                                   "「按边界处理」按已保存的交付方式冻结写明由项目方执行的工作（列为交付后的项目方待办），"
                                   "并把超出边界的验收标准移到交付后验收；只是读起来像的不会动，在「待确认归属」里由你确认。")
        self.fix_button.setVisible(bool(problems))
        self.show_conflicts()

    def show_conflicts(self):
        # a worded-like reading only matters where project-side work leaves the flow: a files-only group
        guesses = bool(self.guess_count)
        self.guess_box.setVisible(guesses)
        self.conflicts.setVisible(bool(self.problem_count) or guesses)

    def confirm_owner(self, who):
        from .boundary import set_owner
        picked = [self.guess_list.item(n).data(Qt.ItemDataRole.UserRole) for n in range(self.guess_list.count())
                  if self.guess_list.item(n).checkState()==Qt.CheckState.Checked]
        if not picked:
            QMessageBox.information(self,"确认归属","先勾选要确认的工作项")
            return
        if who=="project" and QMessageBox.question(self,"确认是项目方的工作",
                "、".join(picked)+" 会冻结，列为交付后的项目方待办，工作台不再执行（正在执行的等这一轮回件后再处理）。继续吗？"
                )!=QMessageBox.StandardButton.Yes:
            return
        try:
            done = set_owner(self.w.db,self.pid,{external:who for external in picked})
        except (ValueError,OSError) as exc:
            QMessageBox.warning(self,"没有确认完",str(exc))
            done = []
        self.fixed += done
        self.load_conflicts()

    def fix_conflicts(self):
        from .boundary import fix
        if QMessageBox.question(self,"按边界处理",
                "按已保存的交付方式处理未完成的工作项：项目方自己的工作会冻结并列为交付后的项目方待办，"
                "超出边界的验收标准移到交付后验收。上面列出的工作项都会受影响，继续吗？")!=QMessageBox.StandardButton.Yes:
            return
        try:
            done = fix(self.w.db,self.pid)
        except (ValueError,OSError) as exc:
            QMessageBox.warning(self,"没有处理完",str(exc))
            done = []
        self.fixed += done
        self.load_conflicts()
        QMessageBox.information(self,"按边界处理","\n".join(done) or "没有需要处理的工作项")

    def load_preferences(self):
        from . import stage_assignment
        from .assignments import BACKENDS
        names = {f"#{r['id']}":r["name"] for r in self.w.db.execute("SELECT id,name FROM workers")}
        stages = {self.pref_stage.itemData(i):self.pref_stage.itemText(i) for i in range(self.pref_stage.count())}
        self.prefs.clear()
        for row in stage_assignment.listing(self.w.db,self.pid):
            when = stage_assignment.describe_when(json.loads(row["conditions"]))
            worker = names.get(row["worker"]) or BACKENDS.get(row["worker"],row["worker"])
            item = QListWidgetItem(f"{stages.get(row['stage'],row['stage'])}：优先 {worker}"+(f"（{when} 时）" if when else ""))
            item.setData(Qt.ItemDataRole.UserRole,row["id"])
            self.prefs.addItem(item)
        if not self.prefs.count():
            placeholder = QListWidgetItem("没有偏好：每个阶段按能力、角色和优先级自动分配")
            placeholder.setFlags(Qt.ItemFlag.NoItemFlags)
            self.prefs.addItem(placeholder)

    def add_preference(self):
        from . import stage_assignment
        stage,worker = self.pref_stage.currentData(),self.pref_worker.currentData()
        if stage is None or worker is None:
            return
        conditions = {}
        for part in self.pref_when.text().replace("，",",").split(","):
            if "=" in part:
                key,_,value = part.partition("=")
                conditions[key.strip()] = value.strip()
        stage_assignment.add(self.w.db,self.pid,stage,worker,conditions)
        self.pref_when.clear()
        self.load_preferences()

    def drop_preference(self):
        from . import stage_assignment
        item = self.prefs.currentItem()
        preference = item.data(Qt.ItemDataRole.UserRole) if item else None
        if preference:
            stage_assignment.remove(self.w.db,preference)
            self.load_preferences()

    @staticmethod
    def inline(*widgets):
        row = QHBoxLayout()
        row.addWidget(widgets[0],1)
        for widget in widgets[1:]:
            row.addWidget(widget)
        return row

    def sync(self):
        self.show_conflicts()
        if not self.standard.toPlainText().strip():
            self.standard.setPlainText(policy.STANDARDS[policy.FILES])

    def load_rules(self):
        self.rules.clear()
        for rule in policy.settings(self.w.db,self.pid)["rules"]:
            vague = "\n太笼统，工人不会收到这条，建议停用" if policy.trivial(rule["text"]) else ""
            item = QListWidgetItem(rule["text"]+(f"\n来源：{rule['source']}" if rule["source"] else "")+vague)
            item.setData(Qt.ItemDataRole.UserRole,rule["id"])
            self.rules.addItem(item)
        if not self.rules.count():
            placeholder = QListWidgetItem("还没有规则")
            placeholder.setFlags(Qt.ItemFlag.NoItemFlags)
            self.rules.addItem(placeholder)

    def add_rule(self):
        text = self.new_rule.text().strip()
        if text:
            try:
                policy.add_rule(self.w.db,self.pid,text,"任务组设定")
            except ValueError as exc:
                QMessageBox.warning(self,"没有添加",str(exc))
                return
            self.new_rule.clear()
            self.load_rules()

    def drop_rule(self):
        item = self.rules.currentItem()
        rule = item.data(Qt.ItemDataRole.UserRole) if item else None
        if rule:
            policy.remove_rule(self.w.db,rule)
            self.load_rules()

    def save(self):
        try:
            messages = []
            if self.evidence.toPlainText().strip()!=policy.evidence_scope(self.w.db,self.pid):
                policy.set_evidence(self.w.db,self.pid,self.evidence.toPlainText())
                messages.append("证据范围已保存")
            if self.standard.toPlainText().strip()!=(policy.settings(self.w.db,self.pid)["standard"] or ""):
                policy.set_standard(self.w.db,self.pid,self.standard.toPlainText())
                messages.append("完成标准已保存")
        except (OSError,ValueError) as exc:
            self.error.setText(str(exc))
            self.error.show()
            return
        self.result_message = "；".join(self.fixed+messages) or "任务组设定没有变化"
        self.accept()


def edit(window, pid=None, intro=""):
    dlg = GroupSettingsDialog(window,pid or window.pid,intro)
    dlg.exec()
    # 「按边界处理」 already changed items even when the dialog is then cancelled
    return dlg.result_message or ("；".join(dlg.fixed) if dlg.fixed else None)

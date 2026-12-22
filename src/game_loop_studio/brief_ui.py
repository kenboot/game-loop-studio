"""任务书确认界面：确认前看清拆解结果、自动修正和问题。"""
import atexit
import json
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from html import escape
from pathlib import Path

from PySide6.QtCore import QTimer
from PySide6.QtGui import QColor
from PySide6.QtWidgets import (QComboBox,QFormLayout,QFrame,QHBoxLayout,QProgressBar,QScrollArea,QTableWidgetItem,QWidget,
    QDialog,QDialogButtonBox,QInputDialog,QLabel,QListWidget,QListWidgetItem,QMessageBox,QPlainTextEdit,QSplitter,
    QTabWidget,QTextBrowser,QVBoxLayout)
from PySide6.QtCore import Qt

from . import briefs,flows,motion,store
from .theme import T
from .assignments import availability,capacity_text
from .workflow import entry,stages
from .widgets import STATUS,bar,button,fill,heading,selected,table

MARKS = {"error":"✖ 错误","warn":"⚠ 提醒","info":"· 已处理"}
POOL = ThreadPoolExecutor(thread_name_prefix="brief-planner")
atexit.register(POOL.shutdown,wait=False,cancel_futures=True)


def text_editor(parent, title, value, hint=""):
    dlg = QDialog(parent)
    dlg.setWindowTitle(title)
    dlg.resize(760,560)
    layout = QVBoxLayout(dlg)
    if hint:
        label = QLabel(hint)
        label.setWordWrap(True)
        label.setObjectName("muted")
        layout.addWidget(label)
    edit = QPlainTextEdit(value)
    layout.addWidget(edit,1)
    buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok|QDialogButtonBox.StandardButton.Cancel)
    buttons.button(QDialogButtonBox.StandardButton.Ok).setText("预览任务" if not value else "保存修改")
    buttons.button(QDialogButtonBox.StandardButton.Cancel).setText("取消")
    buttons.accepted.connect(dlg.accept)
    buttons.rejected.connect(dlg.reject)
    layout.addWidget(buttons)
    return edit.toPlainText() if dlg.exec() else None


class TaskEditor(QDialog):
    """Pick one task's start stage and its dependencies (other tasks of this brief or existing work items)."""

    def __init__(self, parent, task, rows, flow, existing, locked):
        super().__init__(parent)
        self.setWindowTitle(f"修改 {task['id']} 的起始阶段与前置")
        self.resize(720,560)
        box = QVBoxLayout(self)
        title = QLabel(f"{task['id']}　{task['title']}")
        title.setObjectName("section")
        box.addWidget(title)
        form = QFormLayout()
        self.stage = QComboBox()
        first = entry(flow)
        names = {s["id"]:s["name"] for s in flow["stages"]}
        self.stage.addItem(f"入口阶段（{names.get(first,first)}）",None)
        for s in flow["stages"]:
            if s["kind"]!="terminal" or task.get("stage")==s["id"]:
                self.stage.addItem(f"{s['name']} · {s['id']}",s["id"])
        self.stage.setCurrentIndex(max(0,self.stage.findData(task.get("stage"))))
        if locked:
            self.stage.setEnabled(False)
            self.stage.setToolTip("这是已有工作项的更新，导入时保留它当前所在的阶段")
        form.addRow("起始阶段",self.stage)
        box.addLayout(form)
        hint = QLabel("勾选要等待的前置任务，并选择等到什么时候：整项完成，或某个阶段通过后即可开工。")
        hint.setWordWrap(True)
        hint.setObjectName("muted")
        box.addWidget(hint)
        self.grid = table(["前置","名称","来源","等到"])
        self.grid.setSelectionMode(self.grid.SelectionMode.NoSelection)
        current = {}
        for tid,milestone in task["depends_on"]:
            current.setdefault(tid,[]).append(milestone)
        candidates = [(r["id"],r["title"],"本任务书") for r in rows if r["id"]!=task["id"]]
        batch = {r["id"] for r in rows}
        candidates += [(eid,name,"已有工作项") for eid,name in existing if eid not in batch]
        known = {tid for tid,_,_ in candidates}
        candidates += [(tid,"自身依赖" if tid==task["id"] else "找不到此任务","待修正") for tid in current if tid not in known]
        waits = [(tid,name,origin,milestone) for tid,name,origin in candidates
                 for milestone in current.get(tid,["DONE"])]
        self.grid.setRowCount(len(waits))
        self.waits = []
        for n,(tid,name,origin,milestone) in enumerate(waits):
            check = QTableWidgetItem(tid)
            check.setFlags(check.flags()|Qt.ItemFlag.ItemIsUserCheckable)
            check.setCheckState(Qt.CheckState.Checked if tid in current else Qt.CheckState.Unchecked)
            check.setData(Qt.ItemDataRole.UserRole,tid)
            self.grid.setItem(n,0,check)
            self.grid.setItem(n,1,QTableWidgetItem(name))
            self.grid.setItem(n,2,QTableWidgetItem(origin))
            wait = QComboBox()
            wait.addItem("整项完成","DONE")
            for s in flow["stages"]:
                if s["kind"]!="terminal":
                    wait.addItem(f"「{s['name']}」通过后",s["id"])
            if wait.findData(milestone)<0:
                wait.addItem(names.get(milestone,f"找不到阶段 · {milestone}"),milestone)
            wait.setCurrentIndex(wait.findData(milestone))
            self.grid.setCellWidget(n,3,wait)
            self.waits.append(wait)
        box.addWidget(self.grid,1)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok|QDialogButtonBox.StandardButton.Cancel)
        buttons.button(QDialogButtonBox.StandardButton.Ok).setText("保存并重新校验")
        buttons.button(QDialogButtonBox.StandardButton.Ok).setObjectName("primary")
        buttons.button(QDialogButtonBox.StandardButton.Cancel).setText("取消")
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        box.addWidget(buttons)

    def result_values(self):
        deps = [[self.grid.item(n,0).data(Qt.ItemDataRole.UserRole),self.waits[n].currentData()]
                for n in range(self.grid.rowCount()) if self.grid.item(n,0).checkState()==Qt.CheckState.Checked]
        return self.stage.currentData(),deps


class BriefDialog(QDialog):
    def __init__(self, window, bid):
        super().__init__(window)
        self.w,self.bid = window,bid
        self.result_message = None
        self.future = None
        self.setWindowTitle("需求入队预览")
        self.resize(1040,680)
        layout = QVBoxLayout(self)
        self.header = QLabel()
        self.header.setWordWrap(True)
        self.header.setTextFormat(Qt.TextFormat.RichText)
        layout.addWidget(self.header)
        # Which flow this brief should run: shown only when the group's current flow is not the right one.
        from .flow_design_ui import FlowPanel
        self.flow_panel = FlowPanel(self)
        layout.addWidget(self.flow_panel)
        split = QSplitter(Qt.Orientation.Vertical)
        self.grid = table(["编号","名称","分组","起始阶段","前置","优先级","提示"])
        self.grid.itemSelectionChanged.connect(self.show_task)
        split.addWidget(self.grid)
        self.tabs = QTabWidget()
        self.details = QTextBrowser()
        self.notes = QTextBrowser()
        self.tabs.addTab(self.details,"任务详情")
        self.tabs.addTab(self.notes,"校验与来源")
        # Pre-start questions are answered here, in one sitting, instead of interrupting later per task.
        self.qa_host = QWidget()
        self.qa_form = QFormLayout(self.qa_host)
        qa_scroll = QScrollArea()
        qa_scroll.setWidgetResizable(True)
        qa_scroll.setWidget(self.qa_host)
        self.qa_index = self.tabs.addTab(qa_scroll,"开工前问题")
        self.tabs.setTabVisible(self.qa_index,False)
        self.answer_edits = {}
        self.question_revision = None
        self.question_bindings = {}
        self.answer_baseline = {}
        self.qa_shown = False
        split.addWidget(self.tabs)
        split.setSizes([265,270])
        layout.addWidget(split,1)
        # What the AI planner is doing, and what it did: visible while it runs and after it finishes.
        self.banner = QFrame()
        self.banner.setObjectName("actionPanel")
        line = QHBoxLayout(self.banner)
        line.setContentsMargins(12,8,10,8)
        texts = QVBoxLayout()
        self.banner_title = QLabel()
        self.banner_title.setObjectName("section")
        self.banner_text = QLabel()
        self.banner_text.setWordWrap(True)
        self.banner_text.setTextFormat(Qt.TextFormat.PlainText)
        self.progress = QProgressBar()
        self.progress.setRange(0,0)
        self.progress.setMaximumHeight(6)
        texts.addWidget(self.banner_title)
        texts.addWidget(self.banner_text)
        texts.addWidget(self.progress)
        line.addLayout(texts,1)
        self.undo_button = button("恢复规划前的版本",self.guard(self.undo_plan))
        line.addWidget(self.undo_button)
        self.banner.hide()
        layout.addWidget(self.banner)
        self.planning = None
        self.task_button = button("改起始阶段与前置…",self.guard(self.edit_task))
        self.task_button.setToolTip("修改选中任务从哪个阶段开始、要等哪些任务；也可以双击表格中的任务")
        self.grid.cellDoubleClicked.connect(lambda *_:self.guard(self.edit_task)())
        self.edit_button = button("编辑任务书",self.guard(self.edit))
        self.planner = QComboBox()
        self.planner.setAccessibleName("规划工人")
        self.planner_options = None
        self.plan_button = button("AI 重新规划整份",self.guard(self.plan))
        self.planner.currentIndexChanged.connect(self.update_plan_button)
        self.discard_button = button("放弃",self.guard(self.discard))
        self.move_button = button("移到其他任务组…",self.guard(self.move))
        self.move_button.setToolTip("任务书投错了任务组时，移到正确的任务组并按那里的流程和工作项重新校验")
        self.confirm_button = button("确认并导入",self.guard(self.confirm),True)
        layout.addLayout(bar(self.task_button,self.edit_button,self.planner,self.plan_button,None,self.move_button,self.discard_button,
                             button("稍后处理",self.reject),self.confirm_button))
        self.timer = QTimer(self)
        self.timer.timeout.connect(self.poll)
        self.worker_timer = QTimer(self)
        self.worker_timer.timeout.connect(self.refresh_planners)
        self.load()
        if self.row["status"]=="PLANNING":
            self.show_progress()  # reopened while a planning run started earlier is still going

    def guard(self, fn):
        def run():
            try:
                fn()
            except (ValueError,OSError,KeyError) as exc:
                QMessageBox.warning(self,"任务书",str(exc))
                self.load()
        return run

    def showEvent(self,event):
        super().showEvent(event)
        self.refresh_planners()
        self.worker_timer.start(3000)

    def hideEvent(self,event):
        self.worker_timer.stop()
        super().hideEvent(event)

    def load(self):
        briefs.recover_planning(self.w.db,self.w.home,self.bid)
        row = briefs.preview(self.w.db,self.bid)
        self.row = row
        rows,issues = json.loads(row["plan"]),json.loads(row["issues"])
        flow = flows.project_flow(self.w.db,row["project"])
        names = {k:v["name"] for k,v in stages(flow).items()}
        self.rows = rows
        self.base = json.loads(row["review_base"] or "{}")
        current_stages = dict(self.w.db.execute("SELECT external_id,stage FROM work_items WHERE project=?",(row["project"],)))
        by_task = {}
        for i in issues:
            if i["task"] and i["level"]!="info":
                by_task.setdefault(i["task"],[]).append(MARKS[i["level"]][:1]+" "+i["message"])
        fill(self.grid,[(r["id"],(r["id"]+("（更新）" if r["id"] in self.base else ""),r["title"],r["group"] or "—",
            ("保留 · "+names.get(current_stages.get(r["id"]),"当前阶段") if r["id"] in self.base
             else names.get(r.get("stage"),"入口阶段")),
            "、".join(d[0]+("" if d[1]=="DONE" else "@"+names.get(d[1],d[1])) for d in r["depends_on"]) or "—",
            r["priority"],"；".join(by_task.get(r["id"],[])) or "✓")) for r in rows])
        for n,r in enumerate(rows):
            marks = by_task.get(r["id"],[])
            if marks:
                self.grid.item(n,6).setForeground(QColor(T["danger"] if any(m.startswith("✖") for m in marks) else T["warn"]))
        errors = sum(i["level"]=="error" for i in issues)
        warns = sum(i["level"]=="warn" for i in issues)
        new = len(rows)-len(self.base)
        planning = row["status"]=="PLANNING" or self.future is not None
        state = "规划中…" if planning else STATUS.get(row["status"],row["status"]) if row["status"]!="DRAFT" else "草稿"
        origin = row["origin"].replace("inbox:","收件箱 · ").replace("file:","文件 · ")
        origin = {"manual":"手动录入","cli":"命令行"}.get(origin,origin or "手动录入")
        group = self.w.db.execute("SELECT name,umbrella FROM projects WHERE id=?",(row["project"],)).fetchone()
        target = f"{group['umbrella']} / {store.group_label(group['name'])}（#{row['project']}）" if group else str(row["project"])
        self.header.setText(
            f"<h2 style='margin:2px 0'>{escape(row['title'])}</h2>"
            f"<p>进入任务组 <b>{escape(target)}</b>　·　{state}　·　{escape(row['source'] or origin)}　·　"
            f"{datetime.fromtimestamp(row['created']).strftime('%m-%d %H:%M')} 收到</p>"
            f"<p><b>新增 {new} 项，更新 {len(rows)-new} 项</b>　"
            + (f"<span style='color:{T["danger"]}'>{errors} 个错误需修正后才能确认</span>　" if errors else "")
            + (f"<span style='color:{T["warn"]}'>{warns} 条提醒</span>" if warns else "")
            + (f"<br>{escape(row['note'])}" if row["note"] else "")+"</p>"
            + error_list(issues,rows))
        lines = [f"{MARKS[i['level']]}　{where(i,rows)}：{i['message']}"
                 for i in sorted(issues,key=lambda i:("error","warn","info").index(i["level"]))]
        request = row["request"].strip()
        self.notes.setPlainText("\n".join(lines or ["校验通过。"])+("\n\n收到的原文\n"+request if request else ""))
        self.show_task()
        if errors:
            self.tabs.setCurrentWidget(self.notes)
        editable = row["status"]=="DRAFT" and not planning
        self.flow_panel.refresh(row,editable)
        self.refresh_planners()
        self.edit_button.setEnabled(editable)
        self.task_button.setEnabled(editable and bool(rows))
        self.undo_button.setVisible(bool(row["prior_raw"]) and editable)
        self.discard_button.setEnabled(editable)
        self.move_button.setEnabled(editable and self.w.db.execute("SELECT count(*) FROM projects").fetchone()[0]>1)
        self.confirm_button.setText(f"确认 {len(rows)} 项入队" if new==len(rows) else "确认导入与更新")
        self.load_questions(briefs.prestart_questions(rows,self.base),briefs.stored_answers(row),editable)
        if self.answer_edits and not errors and not self.qa_shown:
            self.tabs.setCurrentIndex(self.qa_index)
            self.qa_shown = True
        self.confirm_button.setEnabled(editable and not errors and bool(rows))
        self.confirm_button.setToolTip("" if not errors else "先修正标为错误的项")
        if planning and not self.timer.isActive():
            self.timer.start(700)

    def refresh_planners(self):
        options = []
        now = time.time()
        for w in briefs.planner_workers(self.w.db):
            reason = availability(w,now,planning=True)
            name = w["name"]
            detail = reason
            if reason and "冷却至" in reason and w["error"]:
                detail += "\n"+w["error"][:240]
            elif not reason and (production:=availability(w,now)):
                name += " · 可做文本规划"
                detail = "可进行文本规划。需要执行命令的制作任务"+production
            if not reason.startswith("并发已满"):
                detail = "\n".join(filter(None,(detail,capacity_text(w))))
            options.append((w["id"],name,reason,detail))
        if options!=self.planner_options:
            chosen = self.planner.currentData()
            self.planner_options = options
            self.planner.blockSignals(True)
            self.planner.clear()
            for wid,name,reason,detail in options:
                self.planner.addItem(name+(" · "+reason.split(" · ")[0] if reason else ""),wid)
                self.planner.setItemData(self.planner.count()-1,detail,Qt.ItemDataRole.ToolTipRole)
            if not options:
                self.planner.addItem("暂无规划工人",None)
            index = self.planner.findData(chosen)
            if index<0:
                index = next((n for n,(_,_,reason,_) in enumerate(options) if not reason),0)
            self.planner.setCurrentIndex(index)
            self.planner.blockSignals(False)
        self.update_plan_button()

    def update_plan_button(self):
        editable = self.row["status"]=="DRAFT" and self.future is None
        reason = self.planner_options[self.planner.currentIndex()][2] if self.planner_options else ""
        self.planner.setEnabled(editable and bool(self.planner_options))
        self.plan_button.setEnabled(self.planner.isEnabled() and not reason)
        self.planner.setToolTip(self.planner.currentData(Qt.ItemDataRole.ToolTipRole) or "选择规划工人")
        self.plan_button.setToolTip(reason or (f"把整份任务书（{len(self.rows)} 项）交给所选工人重新规划拆解，完成后可恢复原草稿"
                                    if self.planner_options else "暂无已配置的规划工人"))

    def show_task(self):
        index = self.grid.currentRow()
        if not 0<=index<len(self.rows):
            self.details.setPlainText("暂无可预览的任务。")
            return
        task = self.rows[index]
        meta = task["metadata"]
        lines = [task["id"]+"　"+task["title"],"","执行说明",display(meta.get("instruction")),
                 "","验收标准",display(meta.get("acceptance"))]
        if task.get("question"):
            lines.extend(["","入队后需要回答",task["question"]] if task["id"] not in self.base else
                         ["","此项沿用已有决定，导入时仅更新任务资料。"])
        before = self.base.get(task["id"])
        if before is not None:
            lines.extend(["","本次更新的差异",*differences(before,task)])
        else:
            for key,value in meta.items():
                if key not in ("instruction","acceptance"):
                    lines.extend(["",FIELDS.get(key,key),display(value)])
        self.details.setPlainText("\n".join(lines))

    def edit(self):
        source = text_editor(self,"编辑任务书",self.row["raw"],
            "修改需求、验收标准或任务依赖，保存后查看本次入队预览。")
        if source is not None:
            self.keep_answers()
            briefs.revise(self.w.db,self.bid,source,note="已手动修改",expected=self.row["updated"])
            self.load()

    def plan(self):
        worker = self.planner.currentText()
        if QMessageBox.question(self,"AI 重新规划整份任务书",
                f"把整份任务书（当前 {len(self.rows)} 项，含收到的原文和当前草稿）交给 {worker} 重新规划拆解。\n\n"
                "· 规划通常需要几分钟，会消耗该工人一次调用额度；\n"
                "· 完成后替换当前草稿，可以用「恢复规划前的版本」撤销；\n"
                "· 可以关掉此窗口，规划在后台继续，完成后右上角会提示。\n\n"
                "只想改个别任务的阶段或前置，请改用「改起始阶段与前置」。开始规划吗？")!=QMessageBox.StandardButton.Yes:
            return
        self.keep_answers()
        self.planning = {"worker":worker,"before":self.rows,"started":time.time()}
        self.future = POOL.submit(briefs.plan_with_agent,self.w.home,self.bid,self.planner.currentData(),
                                  expected=self.row["updated"])
        track = getattr(self.w,"track_planning",None)
        if track:
            track(self.future,self.row)
        self.show_progress()
        self.load()
        self.timer.start(700)

    def show_progress(self):
        state = self.planning or {}
        run = self.w.db.execute("""SELECT e.started,e.activity,w.name FROM executions e LEFT JOIN workers w ON w.id=e.worker
                                   WHERE e.id=?""",(self.row["planning_execution"],)).fetchone()
        started = run["started"] if run else state.get("started",time.time())
        seconds = int(time.time()-started)
        worker = (run["name"] if run else None) or state.get("worker","模型工人")
        self.banner_title.setText(f"{worker} 正在重新规划整份任务书 · 已用 {seconds//60}:{seconds%60:02d}")
        activity = (run["activity"] if run else "") or "准备中"
        self.banner_text.setText(f"当前进展：{activity}\n通常需要几分钟。可以关掉此窗口，规划在后台继续，完成后右上角会提示。")
        self.progress.show()
        self.undo_button.hide()
        motion.repolish(self.banner,ready=False)
        motion.expand(self.banner)

    def show_result(self, ok, message):
        self.progress.hide()
        before = (self.planning or {}).get("before") or []
        self.planning = None
        if ok:
            old = {r["id"]:r for r in before}
            new = {r["id"]:r for r in self.rows}
            added = [t for t in new if t not in old]
            removed = [t for t in old if t not in new]
            changed = [t for t in new if t in old and any(new[t].get(k)!=old[t].get(k)
                       for k in ("title","stage","depends_on","metadata","group","priority"))]
            detail = (f"原 {len(old)} 项 → 现 {len(new)} 项：新增 {len(added)}、去掉 {len(removed)}、改动 {len(changed)}、未变 "
                      f"{len(new)-len(added)-len(changed)}。")
            if added or removed or changed:
                detail += "\n"+"；".join(filter(None,[("新增 "+"、".join(added[:8])) if added else "",
                                                     ("去掉 "+"、".join(removed[:8])) if removed else "",
                                                     ("改动 "+"、".join(changed[:8])) if changed else ""]))
            else:
                detail += "\n规划结果与原草稿一致，没有需要额外核对的变化。"
            self.banner_title.setText("✓ "+message)
            self.banner_text.setText(detail+"\n核对无误后点「确认入队」；不满意可以恢复规划前的版本。")
            motion.repolish(self.banner,ready=False)
        else:
            self.banner_title.setText("⚠ 规划没有完成")
            self.banner_text.setText(message+"\n原草稿已保留，可以直接确认、修改后再规划，或换一名工人。")
            motion.repolish(self.banner,ready=True)
        self.banner.show()

    def undo_plan(self):
        self.keep_answers()
        briefs.restore_prior(self.w.db,self.bid,expected=self.row["updated"])
        self.banner_title.setText("已恢复规划前的版本")
        self.banner_text.setText("任务书回到 AI 规划之前的内容，已重新校验。")
        self.load()

    def edit_task(self):
        tid = selected(self.grid)
        if not tid or self.row["status"]!="DRAFT" or self.future is not None:
            return
        task = next(r for r in self.rows if r["id"]==tid)
        flow = flows.project_flow(self.w.db,self.row["project"])
        existing = list(self.w.db.execute("SELECT external_id,title FROM work_items WHERE project=? ORDER BY id",
                                          (self.row["project"],)))
        editor = TaskEditor(self,task,self.rows,flow,existing,tid in self.base)
        if editor.exec()!=QDialog.DialogCode.Accepted:
            return
        stage,deps = editor.result_values()
        self.keep_answers()
        rows,issues = briefs.edit_task(self.w.db,self.bid,tid,stage=stage,depends_on=deps,expected=self.row["updated"])
        self.load()
        errors = [i["message"] for i in issues if i["level"]=="error"]
        self.banner_title.setText(f"已修改 {tid}" + ("，但有错误需要处理" if errors else "，已重新校验"))
        self.banner_text.setText("；".join(errors) if errors else "起始阶段与前置已写回任务书。")
        self.progress.hide()
        self.undo_button.setVisible(False)
        motion.repolish(self.banner,ready=bool(errors))
        self.banner.show()

    def poll(self):
        if not self.w.db.execute("SELECT 1 FROM briefs WHERE id=?",(self.bid,)).fetchone():
            self.timer.stop()
            self.reject()
            return
        if self.future is None:
            # Planning started from an earlier window: follow it through the database.
            was = self.row["status"]=="PLANNING"
            self.timer.stop()
            self.load()
            if self.row["status"]=="PLANNING":
                self.show_progress()
            elif was:
                message = self.row["note"] or "规划已结束"
                self.show_result("已规划为" in message,message)
            return
        if not self.future.done():
            self.show_progress()
            return
        future,self.future = self.future,None
        self.timer.stop()
        try:
            ok,message = future.result()
        except (ValueError,OSError) as exc:
            ok,message = False,str(exc)
        self.load()
        self.show_result(ok,message)
        if not ok:
            self.tabs.setCurrentWidget(self.notes)
            if message not in self.notes.toPlainText():
                self.notes.append(escape(message))

    def discard(self):
        note,ok = QInputDialog.getText(self,"放弃任务书","原因（可选，会写入事件记录）")
        if ok:
            self.result_message = briefs.discard(self.w.db,self.bid,note.strip())
            self.accept()

    def move(self):
        rows = self.w.db.execute("SELECT id,name,umbrella FROM projects WHERE id!=? ORDER BY umbrella,id",
                                 (self.row["project"],)).fetchall()
        dlg = QDialog(self)
        dlg.setWindowTitle("移到其他任务组")
        layout = QVBoxLayout(dlg)
        layout.addWidget(QLabel("目标任务组"))
        choices = QComboBox(dlg)
        choices.setAccessibleName("目标任务组")
        for group in rows:
            choices.addItem(f"{group['umbrella']} / {store.group_label(group['name'])}（#{group['id']}）",group["id"])
        layout.addWidget(choices)
        layout.addWidget(QLabel("移入后会重新校验编号、起始阶段与前置，已填写的答复随对应问题转移。"))
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok|QDialogButtonBox.StandardButton.Cancel)
        buttons.button(QDialogButtonBox.StandardButton.Ok).setText("移入并预览")
        buttons.button(QDialogButtonBox.StandardButton.Cancel).setText("取消")
        buttons.accepted.connect(dlg.accept)
        buttons.rejected.connect(dlg.reject)
        layout.addWidget(buttons)
        if dlg.exec()!=QDialog.DialogCode.Accepted or choices.currentData() is None:
            return
        briefs.move(self.w.db,self.bid,choices.currentData(),expected=self.row["updated"],answers=self.answers(),
                    original_answers=self.answer_baseline)
        self.load()
        self.w.notice(self.row["note"])

    def load_questions(self, questions, saved, editable):
        typed = {self.question_bindings[tid]:value for tid,value in self.answers().items()
                 if value.strip()!=self.answer_baseline.get(tid,"")}
        bindings = briefs.question_bindings(self.rows,self.base,json.loads(self.row["generated_ids"]))
        if self.row["updated"]!=self.question_revision:
            self.question_revision = self.row["updated"]
            while self.qa_form.rowCount():
                self.qa_form.removeRow(0)
            self.answer_edits = {}
            if questions:
                hint = QLabel("现在答完，任务入队后就不会再停下来问你；留空的问题会进入下一次集中处理。")
                hint.setWordWrap(True)
                hint.setObjectName("muted")
                self.qa_form.addRow(hint)
            for tid,question in questions.items():
                label = QLabel(f"{tid}　{question}")
                label.setWordWrap(True)
                label.setTextFormat(Qt.TextFormat.PlainText)
                edit = QPlainTextEdit(typed.pop(bindings[tid],saved.get(tid,"")))
                edit.setPlaceholderText("你的答复，会交给执行这项任务的工人")
                edit.setMaximumHeight(72)
                edit.textChanged.connect(self.count_answers)
                self.qa_form.addRow(label)
                self.qa_form.addRow(edit)
                self.answer_edits[tid] = edit
            for (_,title,question),answer in typed.items():
                if answer.strip():
                    self.notes.append(escape(f"未沿用的答复 · {title} · {question}　{answer}"))
        else:
            for tid,edit in self.answer_edits.items():
                if bindings[tid] not in typed and saved.get(tid,"")!=edit.toPlainText().strip():
                    edit.setPlainText(saved.get(tid,""))
        self.question_bindings = bindings
        self.answer_baseline = saved
        for edit in self.answer_edits.values():
            edit.setReadOnly(not editable)
        self.tabs.setTabVisible(self.qa_index,bool(self.answer_edits))
        self.count_answers()

    def count_answers(self):
        done = sum(bool(v.strip()) for v in self.answers().values())
        self.tabs.setTabText(self.qa_index,f"开工前问题 · {done}/{len(self.answer_edits)}")

    def answers(self):
        return {tid:edit.toPlainText() for tid,edit in self.answer_edits.items()}

    def keep_answers(self):
        typed = self.answers()
        if self.row["status"]=="DRAFT" and any(value.strip()!=self.answer_baseline.get(tid,"") for tid,value in typed.items()):
            saved = briefs.save_answers(self.w.db,self.bid,typed,expected=self.row["updated"],original=self.answer_baseline)
            self.load_questions(briefs.prestart_questions(self.rows,self.base),saved,True)

    def confirm(self):
        self.result_message = briefs.confirm(self.w.db,self.bid,expected=self.row["updated"],answers=self.answers(),
                                             original_answers=self.answer_baseline)
        self.accept()

    def reject(self):
        self.timer.stop()
        try:
            self.keep_answers()
        except ValueError as exc:
            self.load()
            QMessageBox.warning(self,"开工前答复",str(exc))
            return
        super().reject()


FIELDS = {"brief_goal":"总体目标（goal）","split_basis":"拆分依据（原文）","source_task":"来自原任务",
          "confirm":"完成前需项目方确认","after_delivery":"交付后项目方自行验收","executor":"执行方",
          "delivery":"交付目录","outputs":"交付文件","input":"输入"}


def where(issue, rows):
    """Where an issue is: the task with its title, or the brief as a whole. A count alone with every row marked ✓
    left people looking for an error they could not find (a sample order)."""
    task = issue.get("task")
    if not task:
        return "整份任务书"
    title = next((r["title"] for r in rows if r["id"]==task),"")
    return f"{task}「{title}」" if title else task


def error_list(issues, rows, limit=3):
    """The errors themselves at the top of the window, each with where it is, so nobody has to hunt for them."""
    errors = [i for i in issues if i["level"]=="error"]
    if not errors:
        return ""
    lines = [f"✖ <b>{escape(where(i,rows))}</b>：{escape(i['message'])}" for i in errors[:limit]]
    if len(errors)>limit:
        lines.append(f"另有 {len(errors)-limit} 个错误，全部列在下方「校验与来源」")
    return f"<p style='color:{T['danger']};margin:2px 0'>"+"<br>".join(lines)+"</p>"


def display(value):
    if value is None or value=="" or value==[] or value=={}:
        return "（空）"
    if isinstance(value,list) and all(isinstance(v,str) for v in value):
        return "\n".join("• "+v for v in value)
    if isinstance(value,(list,dict)):
        return json.dumps(value,ensure_ascii=False,indent=2)
    return str(value)


def differences(before, after):
    def dependencies(pairs):
        return [key+" · "+("整项完成" if milestone=="DONE" else milestone) for key,milestone in sorted(pairs)]
    fields = [("标题",before["title"],after["title"]),("分组",before["group"],after["group"]),
              ("优先级",before["priority"],after["priority"]),
              ("前置任务",dependencies(before["depends_on"]),dependencies(after["depends_on"]))]
    labels = {"instruction":"执行说明","acceptance":"验收标准","brief_goal":"总体目标"}
    old,new = before["metadata"],after["metadata"]
    missing = object()
    for key in sorted(old.keys()|new.keys()):
        fields.append((labels.get(key,"资料 · "+key),old.get(key,missing),new.get(key,missing)))
    changes = []
    for label,previous,value in fields:
        if previous!=value:
            changes.append(f"{label}\n  原有　{display(previous) if previous is not missing else '（无此字段）'}"
                           f"\n  更新为　{display(value) if value is not missing else '（移除）'}")
    return changes or ["导入字段与当前资料一致。"]


def review(window, bid):
    dlg = BriefDialog(window,bid)
    dlg.exec()
    return dlg.result_message or "任务书已保存为草稿，可在任务板「任务书」中继续确认"


def choose(window):
    rows = briefs.pending(window.db,window.pid)
    if not rows:
        raise ValueError("当前任务组没有待确认的任务书。可「导入任务书」、「新建任务书」或把文件拖进窗口，外部 Agent 可投递到收件箱："
                         +str(briefs.inbox_dir(window.home,window.db.execute(
                             "SELECT flow_key FROM projects WHERE id=?",(window.pid,)).fetchone()[0])))
    if len(rows)==1:
        return review(window,rows[0]["id"])
    dlg = QDialog(window)
    dlg.setWindowTitle("待确认的任务书")
    dlg.resize(560,380)
    layout = QVBoxLayout(dlg)
    layout.addWidget(heading("待确认的任务书"))
    listing = QListWidget()
    for r in rows:
        plan,issues = json.loads(r["plan"]),json.loads(r["issues"])
        item = QListWidgetItem(f"{r['title']}　·　{len(plan)} 项{briefs.summary(issues)}　·　"
                               f"{r['source'] or r['origin'] or '手动'}　·　{datetime.fromtimestamp(r['created']).strftime('%m-%d %H:%M')}")
        item.setData(Qt.ItemDataRole.UserRole,r["id"])
        listing.addItem(item)
    listing.setCurrentRow(0)
    layout.addWidget(listing,1)
    buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Open|QDialogButtonBox.StandardButton.Cancel)
    buttons.accepted.connect(dlg.accept)
    buttons.rejected.connect(dlg.reject)
    listing.itemDoubleClicked.connect(lambda *_:dlg.accept())
    layout.addWidget(buttons)
    if dlg.exec() and listing.currentItem():
        return review(window,listing.currentItem().data(Qt.ItemDataRole.UserRole))
    return None


def import_file(window, path=None):
    """Read a brief file (Markdown, text, JSON, YAML, CSV in any common encoding) into the current task group."""
    from PySide6.QtWidgets import QFileDialog
    if path is None:
        path,_ = QFileDialog.getOpenFileName(window,"导入任务书到 "+window.project_title(),"",briefs.FILE_FILTER)
        if not path:
            return None
    path = Path(path)
    raw = briefs.read_file(path)
    if not raw.strip():
        raise ValueError(f"{path.name} 是空文件")
    bid = briefs.create(window.db,window.pid,raw,source=path.stem,filename=path.name,origin="file:"+path.name)
    window.tabs.setCurrentIndex(0)
    return review(window,bid)


def new_brief(window):
    """Paste a brief, or load it from a file first; both end in the same preview."""
    from PySide6.QtWidgets import QFileDialog
    dlg = QDialog(window)
    dlg.setWindowTitle("新建任务书 · "+window.project_title())
    dlg.resize(820,600)
    layout = QVBoxLayout(dlg)
    hint = QLabel("粘贴需求，或点「从文件导入」读取 .md / .txt / .json / .yaml / .csv 文件（UTF-8 和 GBK 编码都可以）。"
                  "Markdown 的标题和列表会拆成任务；整篇需求文档可以在预览里交给 AI 拆分。也可以把文件直接拖进工作台窗口。")
    hint.setWordWrap(True)
    hint.setObjectName("muted")
    layout.addWidget(hint)
    source = QLabel()
    source.setObjectName("muted")
    source.hide()
    layout.addWidget(source)
    edit = QPlainTextEdit()
    edit.setPlaceholderText("例如：\n# 主菜单界面\n## 按钮与页签\n- 四态：normal / pressed / disabled / focus\n## 设置面板\n- 音量、画质、语言三页")
    layout.addWidget(edit,1)
    picked = {"name":""}
    def load():
        path,_ = QFileDialog.getOpenFileName(dlg,"选择任务书文件","",briefs.FILE_FILTER)
        if not path:
            return
        try:
            edit.setPlainText(briefs.read_file(path))
        except (OSError,ValueError) as exc:
            QMessageBox.warning(dlg,"读取失败",str(exc))
            return
        picked["name"] = Path(path).name
        source.setText(f"已读取 {picked['name']}，可以先修改再预览")
        source.show()
    buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok|QDialogButtonBox.StandardButton.Cancel)
    buttons.button(QDialogButtonBox.StandardButton.Ok).setText("预览任务")
    buttons.button(QDialogButtonBox.StandardButton.Cancel).setText("取消")
    from_file = buttons.addButton("从文件导入…",QDialogButtonBox.ButtonRole.ActionRole)
    from_file.clicked.connect(load)
    buttons.accepted.connect(dlg.accept)
    buttons.rejected.connect(dlg.reject)
    layout.addWidget(buttons)
    if not dlg.exec() or not edit.toPlainText().strip():
        return None
    name = picked["name"]
    bid = briefs.create(window.db,window.pid,edit.toPlainText(),source=Path(name).stem if name else "",
                        filename=name,origin=("file:"+name) if name else "manual")
    return review(window,bid)

import copy
import difflib
import math
import re
import secrets
import sqlite3
from pathlib import Path

import yaml
from PySide6.QtCore import QPointF,QRectF,QTimer,Qt
from PySide6.QtGui import QColor,QFontMetricsF,QKeySequence,QPainter,QPen,QShortcut
from PySide6.QtWidgets import (QComboBox,QDialog,QDialogButtonBox,QFormLayout,QFrame,QGraphicsItem,QGraphicsScene,
    QGraphicsView,QHBoxLayout,QLabel,QLineEdit,QListWidget,QMessageBox,QPlainTextEdit,QSpinBox,QSplitter,QVBoxLayout,QWidget)

from . import motion
from .flows import activate
from .store import group_label, transaction
from .workflow import parse,validate
from .widgets import bar,button,heading
from .graph_items import Canvas,Edge,Node,KINDS,ROUTES,WIDTH,HEIGHT
from .theme import route_color
from .graph_routes import routes as route_graph
from .assignments import BACKENDS,assignment_text,effective_flow,is_review


class Designer(QWidget):
    def __init__(self,db,notify):
        super().__init__()
        self.db,self.notify=db,notify
        self.pid=None
        self.nodes,self.edges={},[]
        self.flow={}
        self.loading=False
        self.wiring=self.wire=None
        self.undo_stack,self.redo_stack=[],[]
        self.history_by_project={}
        self.draft_revision=None
        self.draft_conflict=False
        self.draft_error=""
        self.typing_field=None
        self.configure_review=None
        self.route_conflicts=[]
        self.preview_state=None
        self.create_group=None  # set by the window: create a task group from ("template",key) / ("copy",pid)
        self.import_brief=None  # set by the window: import a brief into this task group
        self.home=None          # set by the window: data folder, needed to swap a blank group's flow in place
        self.flow_replaced=None # set by the window: called with a message after this group's flow was swapped
        layout=QVBoxLayout(self)
        self.apply_button=button("校验并应用",self.save,True)
        self.add_button=button("新增阶段",self.add_stage)
        self.delete_button=button("删除所选",self.delete_selection)
        # Which flow is on the canvas: this task group's (editable), another task group's, or a template (read-only).
        self.flow_choice=QComboBox()
        self.flow_choice.setMinimumWidth(300)
        self.flow_choice.setAccessibleName("查看的流程")
        self.flow_choice.setToolTip("每个任务组有自己的流程。可以只读查看其他任务组的流程和全部模板，再用它新建任务组")
        self.flow_choice.activated.connect(self.choose_flow)
        flow_label=QLabel("流程")
        flow_label.setObjectName("muted")
        layout.addLayout(bar(heading("流程编排"),flow_label,self.flow_choice,None,self.add_button,
            self.delete_button,self.apply_button))
        self.banner=QFrame()
        self.banner.setObjectName("actionPanel")
        self.banner.setProperty("ready","true")
        line=QHBoxLayout(self.banner)
        line.setContentsMargins(12,8,10,8)
        self.banner_text=QLabel()
        self.banner_text.setWordWrap(True)
        line.addWidget(self.banner_text,1)
        self.adopt_button=button("本任务组改用这套流程",self.adopt_preview,True)
        line.addWidget(self.adopt_button)
        self.use_button=button("用这个流程新建任务组…",self.use_preview,True)
        line.addWidget(self.use_button)
        line.addWidget(button("回到本任务组的流程",self.end_preview))
        self.banner.hide()
        layout.addWidget(self.banner)
        # A blank task group's flow is a placeholder; say so, and point at where a real flow comes from.
        self.starter=QFrame()
        self.starter.setObjectName("actionPanel")
        line=QHBoxLayout(self.starter)
        line.setContentsMargins(12,8,10,8)
        self.starter_text=QLabel("流程还没定：下面只是新建任务组时放的占位（制作交付 → 人工签收）。不用现在编排——"
            "导入任务书、拆分出工作项后，任务书预览顶部会按拆分结果推荐最合适的流程，或让 Loop 助手据此设计一套，"
            "开工前一键换上。已经确定要用某个模板时，也可以在「流程」下拉里查看并直接换上。")
        self.starter_text.setWordWrap(True)
        line.addWidget(self.starter_text,1)
        self.starter_import=button("导入任务书…",lambda:self.import_brief() if self.import_brief else None,True)
        line.addWidget(self.starter_import)
        line.addWidget(button("查看模板",self.browse_templates))
        self.starter.hide()
        layout.addWidget(self.starter)
        self.undo_button=button("撤销",self.undo)
        self.redo_button=button("重做",self.redo)
        layout.addLayout(bar(self.undo_button,self.redo_button,button("自动排版",self.auto),
            button("显示全图",self.fit),button("实际大小",self.normal_zoom),None,button("编辑 YAML",self.yaml_editor)))
        self.notice=QLabel()
        self.notice.setWordWrap(True)
        layout.addWidget(self.notice)
        split=QSplitter()
        layout.addWidget(split,1)
        self.scene=QGraphicsScene(self)
        self.view=Canvas(self.scene)
        self.view.setRenderHint(QPainter.RenderHint.Antialiasing)
        self.view.setDragMode(QGraphicsView.DragMode.ScrollHandDrag)
        self.view.setTransformationAnchor(QGraphicsView.ViewportAnchor.AnchorUnderMouse)
        split.addWidget(self.view)
        pane=QWidget()
        right=QVBoxLayout(pane)
        right.addWidget(QLabel("阶段与属性"))
        self.list=QListWidget()
        self.list.currentRowChanged.connect(self.show_fields)
        right.addWidget(self.list,1)
        form=QFormLayout()
        right.addLayout(form)
        self.fields={}
        for key,label in (("name","阶段名称"),("required_capabilities","能力标签"),("locks","资源锁"),
                          ("file","脚本 / 提示词"),("PASS","通过后"),("REWORK","返修至")):
            if key in ROUTES:
                field=QComboBox()
                field.activated.connect(lambda _,k=key:self.set_route(self.selected_id(),k,self.fields[k].currentData()))
            else:
                field=QLineEdit()
                field.textEdited.connect(lambda _,k=key:self.update_stage(typing=k))
                field.editingFinished.connect(self.update_stage)
            form.addRow(label,field)
            self.fields[key]=field
        self.cap=QSpinBox()
        self.cap.setRange(0,9999)
        self.cap.valueChanged.connect(self.update_stage)
        form.addRow("返修上限",self.cap)
        self.assignee=QLabel()
        self.assignee.setWordWrap(True)
        self.assignee.setToolTip("由谁来做是任务组的安排，不写进流程：在「管理 → 任务组设定 → 阶段分工」和「设置 → 验收指派」修改")
        form.addRow("阶段分工",self.assignee)
        self.assign_button=button("配置验收工人",lambda:self.configure_review(self.selected_id()) if self.configure_review else None)
        right.addWidget(self.assign_button)
        self.reload_button=button("从磁盘重载草稿",self.reload_disk)
        right.addWidget(self.reload_button)
        self.discard_button=button("放弃草稿",self.discard)
        right.addWidget(self.discard_button)
        split.addWidget(pane)
        split.setSizes([700,275])
        split.setStretchFactor(0,3)
        split.setStretchFactor(1,1)
        self.shortcuts=[]
        for key,fn in (("Ctrl+Z",self.undo),("Ctrl+Shift+Z",self.redo),("Ctrl+Y",self.redo),("Esc",self.cancel_wire)):
            shortcut=QShortcut(QKeySequence(key),self)
            shortcut.setContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
            shortcut.activated.connect(fn)
            self.shortcuts.append(shortcut)
        for widget in (self.view,self.list):
            key=QShortcut(QKeySequence("Delete"),widget)
            key.setContext(Qt.ShortcutContext.WidgetShortcut)
            key.activated.connect(self.delete_selection)
            self.shortcuts.append(key)
        self.sync_history()

    def selected_id(self):
        row=self.list.currentRow()
        return self.flow["stages"][row]["id"] if 0<=row<len(self.flow.get("stages",[])) else None

    def snapshot(self):
        return copy.deepcopy(self.flow),self.selected_id()

    def sync_history(self):
        self.undo_button.setEnabled(bool(self.undo_stack))
        self.redo_button.setEnabled(bool(self.redo_stack))

    def remember(self,before,typing=None):
        if self.preview_state:
            return
        if before[0]!=self.flow:
            if typing is None or typing!=self.typing_field:
                self.undo_stack.append(before)
                del self.undo_stack[:-100]
            self.redo_stack.clear()
            self.sync_history()
            self.persist_draft()
            self.check_disk()
        self.typing_field=typing

    def restore(self,source,dest):
        if self.preview_state:
            return
        if source:
            dest.append(self.snapshot())
            self.flow,sid=source.pop()
            self.render(sid)
            self.sync_history()
            self.persist_draft()
            self.check_disk()

    def undo(self):
        self.restore(self.undo_stack,self.redo_stack)

    def redo(self):
        self.restore(self.redo_stack,self.undo_stack)

    def load(self,pid):
        self.leave_preview()
        if self.pid:
            self.history_by_project[self.pid]=(self.base_version,self.draft_revision,self.selected_id(),
                                               self.undo_stack,self.redo_stack)
        row=self.db.execute("""SELECT p.path,coalesce(d.base_version,p.active_version) AS base,v.source AS active,
                                d.disk_source,d.source AS draft,d.selected_stage,d.revision
                                FROM projects p LEFT JOIN workflow_drafts d ON d.project=p.id
                                JOIN workflow_versions v ON v.id=coalesce(d.base_version,p.active_version)
                                WHERE p.id=?""",(pid,)).fetchone()
        self.pid,self.path,self.base_version,self.active=pid,Path(row["path"]),row["base"],row["active"]
        self.draft_revision,self.draft_conflict,self.draft_error=row["revision"],False,""
        self.disk=row["disk_source"] if self.draft_revision is not None else self.active
        self.flow=copy.deepcopy(parse(row["draft"] if self.draft_revision is not None else self.active))
        sid=row["selected_stage"]
        cached=self.history_by_project.pop(pid,None)
        if cached and cached[:2]==(self.base_version,self.draft_revision):
            _,_,sid,self.undo_stack,self.redo_stack=cached
        else:
            self.undo_stack,self.redo_stack=[],[]
        self.typing_field=None
        self.render(sid)
        self.sync_history()
        self.check_disk()
        self.fill_flow_choice()

    def fill_flow_choice(self):
        from .projects import templates
        self.flow_choice.blockSignals(True)
        self.flow_choice.clear()
        current=self.db.execute("SELECT name FROM projects WHERE id=?",(self.pid,)).fetchone()
        self.flow_choice.addItem(f"本任务组 · {group_label(current[0]) if current else ''}（可编辑）",("current",self.pid))
        others=self.db.execute("SELECT id,name,umbrella FROM projects WHERE id!=? ORDER BY id",(self.pid,)).fetchall()
        if others:
            self.flow_choice.insertSeparator(self.flow_choice.count())
            for row in others:
                self.flow_choice.addItem(f"任务组 · {row['umbrella']} / {group_label(row['name'])}",("group",row["id"]))
        found=templates()
        if found:
            self.flow_choice.insertSeparator(self.flow_choice.count())
            for t in found:
                index=self.flow_choice.count()
                self.flow_choice.addItem(f"模板 · {t['name']}",("template",t["key"]))
                self.flow_choice.setItemData(index,t["description"],Qt.ItemDataRole.ToolTipRole)
        self.flow_choice.setCurrentIndex(0)
        self.flow_choice.blockSignals(False)

    def choose_flow(self,index):
        kind,key=self.flow_choice.itemData(index) or ("current",None)
        if kind=="current":
            self.end_preview()
        else:
            self.preview(kind,key)

    def preview(self,kind,key):
        """Show another flow read-only. Nothing here touches this task group's flow or draft."""
        if kind=="template":
            from .projects import templates
            chosen=next(t for t in templates() if t["key"]==key)
            flow=parse((chosen["folder"]/"workflow.yaml").read_text("utf-8-sig"))
            title=f"模板「{chosen['name']}」"
            about=chosen["description"]
            owner=None
        else:
            row=self.db.execute("""SELECT p.name,p.umbrella,v.source FROM projects p JOIN workflow_versions v
                                   ON v.id=p.active_version WHERE p.id=?""",(key,)).fetchone()
            flow=parse(row["source"])
            title=f"任务组「{row['umbrella']} / {group_label(row['name'])}」的流程"
            about="当前运行版本"
            owner=key
        if not self.preview_state:
            self.saved_view=(copy.deepcopy(self.flow),self.selected_id())
        self.cancel_wire()
        self.preview_state={"kind":kind,"key":key,"owner":owner}
        self.flow=copy.deepcopy(flow)
        self.render()
        for node in self.nodes.values():
            node.setFlag(QGraphicsItem.GraphicsItemFlag.ItemIsMovable,False)
        for widget in (self.add_button,self.delete_button,self.apply_button,self.undo_button,self.redo_button,
                       self.reload_button,self.discard_button):
            widget.setEnabled(False)
        stages_count=len([s for s in self.flow["stages"] if s["kind"]!="terminal"])
        self.preview_state["title"]=title
        self.adopt_button.setVisible(self.can_adopt())
        self.banner_text.setText(f"正在只读查看{title}：{stages_count} 个阶段。{about}\n本任务组的流程和草稿没有改动。"
            +("本任务组还是空白起步流程、没有工作项开工，可以直接改用这套流程。" if self.can_adopt() else ""))
        motion.expand(self.banner)
        self.notice.setText("预览模式：可以缩放、点选阶段查看属性；要改这套流程，请先用它新建任务组。")
        QTimer.singleShot(0,self.fit)

    def leave_preview(self):
        if not self.preview_state:
            return False
        self.preview_state=None
        self.banner.hide()
        self.add_button.setEnabled(True)
        self.delete_button.setEnabled(True)
        self.reload_button.setEnabled(True)
        return True

    def end_preview(self):
        if self.leave_preview():
            flow,sid=self.saved_view
            self.flow=flow
            self.render(sid)
            self.sync_history()
            self.check_disk()
        self.flow_choice.setCurrentIndex(0)

    def use_preview(self):
        state=self.preview_state
        if state and self.create_group:
            source=("template",state["key"]) if state["kind"]=="template" else ("copy",state["key"])
            self.create_group(source)

    def browse_templates(self):
        self.flow_choice.showPopup()

    def sync_starter(self):
        from .flow_match import is_starter
        self.starter.setVisible(not self.preview_state and bool(self.pid) and is_starter(self.flow))

    def can_adopt(self):
        """Whether the previewed flow may replace this group's own: only a blank starter flow with no work started."""
        from .flow_match import is_starter
        from .projects import started_items
        state=self.preview_state
        return bool(state and self.home and self.pid and state.get("owner")!=self.pid
                    and is_starter(parse(self.active)) and not started_items(self.db,self.pid))

    def adopt_preview(self):
        """Put the previewed template or group flow on this blank task group in place of its starter flow."""
        from . import projects
        state=self.preview_state
        if not self.can_adopt():
            return
        drafted=self.draft_revision is not None
        if QMessageBox.question(self,"改用这套流程",
                f"把本任务组的空白起步流程换成{state['title']}？\n\n"
                "本任务组还没有工作项开工，可以整套替换：已入队的工作项从新流程第一个阶段开始，待确认的任务书按新流程重新校验。"
                "原来的流程留在历史版本里。"+("\n本任务组流程未应用的草稿会被放弃。" if drafted else ""),
                QMessageBox.StandardButton.Yes|QMessageBox.StandardButton.No,QMessageBox.StandardButton.No)!=QMessageBox.StandardButton.Yes:
            return
        source=("template",state["key"]) if state["kind"]=="template" else ("copy",state["key"])
        try:
            if drafted:
                self.db.execute("DELETE FROM workflow_drafts WHERE project=?",(self.pid,))
            label=projects.replace_flow(self.db,self.home,self.pid,source)
        except (OSError,ValueError,sqlite3.Error) as exc:
            self.notify(str(exc))
            return
        self.draft_revision=None
        self.undo_stack,self.redo_stack=[],[]
        self.history_by_project.pop(self.pid,None)
        pid,self.pid=self.pid,None        # reload from scratch: nothing of the starter flow's editing history carries over
        self.load(pid)
        if self.flow_replaced:
            self.flow_replaced(f"任务组流程已换成「{label}」")

    def persist_draft(self):
        if self.draft_conflict or self.preview_state:
            return
        self.draft_error=""
        revision=secrets.randbits(62)
        try:
            if self.flow==parse(self.active):
                if self.draft_revision is None:
                    return
                changed=self.db.execute("DELETE FROM workflow_drafts WHERE project=? AND revision=?",
                                        (self.pid,self.draft_revision))
                revision=None
            elif self.draft_revision is None:
                changed=self.db.execute("""INSERT INTO workflow_drafts
                              (project,base_version,disk_source,source,selected_stage,revision) VALUES(?,?,?,?,?,?)
                              ON CONFLICT(project) DO NOTHING""",
                              (self.pid,self.base_version,self.disk,self.source(),self.selected_id(),revision))
            else:
                changed=self.db.execute("""UPDATE workflow_drafts SET base_version=?,disk_source=?,source=?,
                              selected_stage=?,revision=? WHERE project=? AND revision=?""",
                              (self.base_version,self.disk,self.source(),self.selected_id(),revision,self.pid,self.draft_revision))
        except sqlite3.Error as exc:
            self.draft_error=str(exc)
            return
        if changed.rowcount==1:
            self.draft_revision=revision
        else:
            self.draft_conflict=True

    def discard(self):
        message=("其他窗口已保存新草稿。放弃本窗口的修改并打开最新草稿？" if self.draft_conflict else
                 "放弃本任务组流程未应用的修改并返回当前运行版本？")
        if QMessageBox.question(self,"放弃流程草稿",message,
                QMessageBox.StandardButton.Yes|QMessageBox.StandardButton.No,QMessageBox.StandardButton.No)!=QMessageBox.StandardButton.Yes:
            return
        if not self.draft_conflict and self.draft_revision is not None:
            try:
                self.db.execute("DELETE FROM workflow_drafts WHERE project=? AND revision=?",(self.pid,self.draft_revision))
            except sqlite3.Error as exc:
                self.notify("无法放弃已保存的草稿："+str(exc))
                return
        self.undo_stack,self.redo_stack=[],[]
        self.load(self.pid)

    def check_disk(self):
        if not self.pid or self.preview_state:
            return
        self.sync_starter()
        dirty=self.flow!=parse(self.active)
        stale=self.db.execute("SELECT active_version FROM projects WHERE id=?",(self.pid,)).fetchone()[0]!=self.base_version
        try:
            changed=self.path.read_text("utf-8-sig")!=self.disk
        except (OSError,UnicodeError):
            changed=True
        self.discard_button.setEnabled(dirty or stale or self.draft_conflict or self.draft_revision is not None)
        self.apply_button.setEnabled(dirty and not (stale or changed or self.draft_conflict))
        if self.wiring:
            self.notice.setText(f"正在连接「{self.nodes[self.wiring[0]].stage['name']}」的{ROUTES[self.wiring[1]]}出口。点击目标阶段，Esc 取消。")
            return
        prefix=""
        if self.draft_conflict:
            prefix+="其他窗口已保存新草稿，本窗口修改尚未保存。可在「编辑 YAML」中复制，再放弃本窗口草稿。 · "
        elif self.draft_error:
            prefix+="草稿保存失败："+self.draft_error+"。可在「编辑 YAML」中复制当前内容。 · "
        elif dirty:
            prefix+="草稿已自动保存，尚未应用 · "
        if stale:
            prefix+="运行版本已更新，请放弃草稿或从磁盘重载后再应用 · "
        if changed:
            prefix+="磁盘文件已变更，请从磁盘重载后再应用 · "
        if self.route_conflicts:
            prefix+="节点间距不足，请移动节点或自动排版 · "
        logic,details=self.logic_line()
        self.notice.setText(prefix+logic+"绿色实线表示通过，橙色虚线表示返修。拖动出口可连线，选中后按 Delete 删除。")
        self.notice.setToolTip(details)

    def logic_line(self):
        """The flow check of what is on the canvas, as a short lead for the notice line and the full list for its tooltip."""
        from . import flow_check
        try:
            found=flow_check.check(self.flow,None,self.db)
            cost=flow_check.describe(flow_check.summary(self.flow))
        except (KeyError,IndexError,TypeError,ValueError,AttributeError):
            return "",""                      # mid-edit drafts can be incomplete; validate() reports those on apply
        bad=flow_check.errors(found)
        details=cost+"\n\n"+flow_check.report(found)
        if bad:
            return f"逻辑核验：✗ {bad[0]['message']}（共 {len(found)} 条，悬停查看） · ",details
        if found:
            return f"逻辑核验：{len(found)} 条提醒（悬停查看） · ",details
        return "逻辑核验通过 · ",details

    def reload_disk(self):
        try:
            row=self.db.execute("""SELECT p.path,p.active_version,v.source FROM projects p JOIN workflow_versions v
                                    ON v.id=p.active_version WHERE p.id=?""",(self.pid,)).fetchone()
            path=Path(row["path"])
            disk=path.read_text("utf-8-sig")
            flow=validate(disk,path.parent)
            if flow["id"]!=self.flow["id"]:
                raise ValueError("流程 ID 与当前任务组不同")
            if self.flow!=parse(self.active) and flow!=self.flow:
                if QMessageBox.question(self,"替换当前草稿","用磁盘上的流程替换当前草稿？本次编辑期间仍可撤销。",
                        QMessageBox.StandardButton.Yes|QMessageBox.StandardButton.No,QMessageBox.StandardButton.No)!=QMessageBox.StandardButton.Yes:
                    return
            before=self.snapshot()
            self.path,self.base_version,self.active=path,row["active_version"],row["source"]
            self.flow,self.disk=copy.deepcopy(flow),disk
            self.render(before[1])
            if self.flow!=before[0]:
                self.remember(before)
            else:
                self.persist_draft()
                self.check_disk()
        except (OSError,ValueError) as exc:
            self.notify(str(exc))

    def render(self,sid=None):
        self.cancel_wire()
        self.loading=True
        self.nodes,self.edges={},[]
        self.scene.clear()
        self.list.clear()
        count=len(self.flow["stages"])
        columns=max(1,math.ceil(count/4))
        short,extra=divmod(count,columns)
        positions=[(30+col*375,30+row*142) for col in range(columns)
                   for row in range(short+int(col>=columns-extra))]
        self.reload_assignments()
        for s,(x,y) in zip(self.flow["stages"],positions):
            self.list.addItem(s["name"])
            node=Node(self,s)
            self.scene.addItem(node)
            self.nodes[s["id"]]=node
            pos=s.get("ui",{})
            node.setPos(self.free_position(node,QPointF(pos.get("x",x),pos.get("y",y))))
        self.loading=False
        self.redraw_edges()
        if self.nodes:
            self.select(sid if sid in self.nodes else next(iter(self.nodes)))
        else:
            self.show_fields(-1)
        self.sync_starter()

    def fit(self):
        if self.nodes:
            self.view.fitInView(self.scene.itemsBoundingRect().adjusted(-25,-25,25,25),Qt.AspectRatioMode.KeepAspectRatio)

    def normal_zoom(self):
        self.view.resetTransform()
        if self.selected_id():
            self.view.centerOn(self.nodes[self.selected_id()])

    def free_position(self,node,value):
        snap=lambda n:round(n/10)*10
        x,y=snap(value.x()),snap(value.y())
        boxes=[QRectF(n.x()-26,n.y()-26,WIDTH+52,HEIGHT+52) for n in self.nodes.values() if n is not node]
        def available(px,py):
            rect=QRectF(px,py,WIDTH,HEIGHT)
            return all(not rect.intersects(b) for b in boxes)
        if available(x,y):
            return QPointF(x,y)
        xs={x}
        ys={y}
        for b in boxes:
            xs.update((math.floor((b.left()-WIDTH)/10)*10,math.ceil(b.right()/10)*10))
            ys.update((math.floor((b.top()-HEIGHT)/10)*10,math.ceil(b.bottom()/10)*10))
        px,py=min(((a,b) for a in xs for b in ys if available(a,b)),
                  key=lambda p:((p[0]-x)**2+(p[1]-y)**2,abs(p[0]-x),-p[1]))
        return QPointF(px,py)

    def auto(self):
        before=self.snapshot()
        for stage in self.flow["stages"]:
            stage.pop("ui",None)
        self.render(before[1])
        self.remember(before)
        self.fit()

    def redraw_edges(self):
        if self.loading:
            return
        for edge in self.edges:
            self.scene.removeItem(edge)
        self.edges=[]
        for node in self.nodes.values():
            for port in node.ports.values():
                port.refresh()
        boxes={k:(n.x(),n.y(),WIDTH,HEIGHT) for k,n in self.nodes.items()}
        links=[(k,r,t) for k,n in self.nodes.items() for r,t in n.stage.get("transitions",{}).items()
               if r in n.ports and t in self.nodes]
        paths,_=route_graph(boxes,links)
        self.route_conflicts=[key for key in links if key not in paths]
        for (source,route,target),points in paths.items():
            edge=Edge(self,source,route,target,points)
            self.scene.addItem(edge)
            self.edges.append(edge)
        self.scene.setSceneRect(self.scene.itemsBoundingRect().adjusted(-40,-40,40,40))

    def reload_assignments(self):
        self.roster=list(self.db.execute("SELECT * FROM workers"))
        owner=self.preview_state["owner"] if self.preview_state else self.pid
        flow=copy.deepcopy(self.flow)
        self.assigned={s["id"]:s for s in (effective_flow(self.db,owner,flow) if owner else flow)["stages"]}

    def stage_assignment(self,stage):
        if is_review(stage):
            return assignment_text(self.assigned.get(stage["id"],stage),self.roster)
        prefer = self.assigned.get(stage["id"],stage).get("prefer")
        if prefer:
            from .stage_assignment import describe_when
            names = {w["id"]:w["name"] for w in self.roster}
            return "优先 "+" / ".join((names.get(e["worker"]) or BACKENDS.get(e["worker"],str(e["worker"])))
                                    +(f"（{describe_when(e['when'])}）" if e["when"] else "") for e in prefer)
        return KINDS[stage["kind"]]+(" · 按能力自动分配" if stage["kind"]=="agent" else "")

    def sync_assignments(self):
        if not self.pid:
            return
        self.reload_assignments()
        for node in self.nodes.values():
            if is_review(node.stage):
                text=self.stage_assignment(node.stage)
                node.assignment.setText(QFontMetricsF(node.assignment.font()).elidedText(text,Qt.TextElideMode.ElideRight,WIDTH-24))
                node.setToolTip(node.stage["name"]+" · "+node.stage["id"]+"\n"+text)
        sid=self.selected_id()
        if sid in self.nodes:
            self.assignee.setText(self.stage_assignment(self.nodes[sid].stage))

    def select(self,sid,reveal=True):
        if sid not in self.nodes:
            return
        self.list.blockSignals(True)
        row=list(self.nodes).index(sid)
        self.list.setCurrentRow(row)
        self.list.blockSignals(False)
        self.show_fields(row,reveal)

    def show_fields(self,row,reveal=True):
        if self.loading:
            return
        self.loading=True
        s=self.flow["stages"][row] if row>=0 else None
        for key,field in self.fields.items():
            field.setEnabled(bool(s))
            if key in ROUTES:
                field.clear()
                field.addItem("未连接",None)
                if s:
                    for target in self.flow["stages"]:
                        if key!="PASS" or target["id"]!=s["id"]:
                            field.addItem(f"{target['name']} · {target['id']}",target["id"])
                    field.setCurrentIndex(max(0,field.findData(s.get("transitions",{}).get(key))))
                    field.setEnabled(s["kind"]!="terminal")
            else:
                value=s.get(key,"") if s else ""
                if key=="file" and s:
                    value=s.get("script",s.get("prompt_file",""))
                    field.setEnabled(s["kind"] in ("script","agent"))
                field.setText(", ".join(value) if isinstance(value,list) else value)
        self.cap.setEnabled(bool(s and s["kind"]!="terminal"))
        self.assignee.setText(self.stage_assignment(s) if s else "")
        self.assign_button.setVisible(bool(s and is_review(s)))
        self.cap.setValue(s.get("max_reworks",self.flow.get("defaults",{}).get("rework_cap",3)) if s else 0)
        if self.preview_state:
            for field in (*self.fields.values(),self.cap):
                field.setEnabled(False)
            self.assign_button.setVisible(False)
        if s:
            self.scene.clearSelection()
            self.nodes[s["id"]].setSelected(True)
            if reveal:
                self.view.ensureVisible(self.nodes[s["id"]],24,24)
        self.loading=False

    def update_stage(self,*_,typing=None):
        if self.preview_state:
            return
        sid=self.selected_id()
        if self.loading or not sid:
            return
        s=self.nodes[sid].stage
        before=self.snapshot()
        s["name"]=self.fields["name"].text().strip()
        for key in ("required_capabilities","locks"):
            values=[x.strip() for x in self.fields[key].text().split(",") if x.strip()]
            if values!=s.get(key,[]):
                s[key]=values
        if s["kind"] in ("agent","script"):
            key="script" if s["kind"]=="script" else "prompt_file"
            value=self.fields["file"].text().strip()
            if value!=s.get(key,""):
                s[key]=value
        if self.cap.isEnabled() and self.cap.value()!=s.get("max_reworks",self.flow.get("defaults",{}).get("rework_cap",3)):
            s["max_reworks"]=self.cap.value()
        self.list.currentItem().setText(s["name"])
        self.nodes[sid].rename()
        if typing is None and (before[0]!=self.flow or self.typing_field):
            self.show_fields(self.list.currentRow(),False)
        self.remember(before,typing)

    def begin_wire(self,sid,route):
        if self.preview_state:
            return
        self.cancel_wire()
        self.select(sid,reveal=False)
        self.wiring=(sid,route)
        self.wire=self.scene.addLine(0,0,0,0,QPen(QColor(route_color(route)),2,Qt.PenStyle.DotLine))
        self.wire.setAcceptedMouseButtons(Qt.MouseButton.NoButton)
        self.preview_wire(self.nodes[sid].ports[route].scenePos())
        self.check_disk()

    def preview_wire(self,pos):
        if self.wiring and self.wire:
            a=self.nodes[self.wiring[0]].ports[self.wiring[1]].scenePos()
            self.wire.setLine(a.x(),a.y(),pos.x(),pos.y())

    def cancel_wire(self):
        if self.wire:
            self.scene.removeItem(self.wire)
        self.wiring=self.wire=None
        self.check_disk()

    def end_wire(self,target):
        if self.wiring:
            source,route=self.wiring
            self.cancel_wire()
            self.set_route(source,route,target)

    def set_route(self,source,route,target):
        if self.preview_state:
            return
        if source not in self.nodes or route not in self.nodes[source].ports:
            return
        if route=="PASS" and target:
            cursor=target
            visited={source}
            while cursor in self.nodes:
                if cursor in visited:
                    self.select(source)
                    self.notify("通过路线会形成循环。需要回到前一阶段时，请使用返修出口。")
                    return
                visited.add(cursor)
                cursor=self.nodes[cursor].stage.get("transitions",{}).get("PASS")
        before=self.snapshot()
        routes=self.nodes[source].stage.setdefault("transitions",{})
        if target:
            routes[route]=target
        else:
            routes.pop(route,None)
        self.redraw_edges()
        self.select(source,reveal=False)
        self.remember(before)

    def delete_selection(self):
        if self.preview_state:
            return
        edge=next((obj for obj in self.scene.selectedItems() if isinstance(obj,Edge)),None)
        if edge:
            self.set_route(edge.source,edge.route,None)
            return
        sid=self.selected_id()
        if not sid:
            return
        before=self.snapshot()
        remaining=[s for s in self.flow["stages"] if s["id"]!=sid]
        self.flow["stages"]=remaining
        for s in remaining:
            for route,target in list(s.get("transitions",{}).items()):
                if target==sid:
                    del s["transitions"][route]
        if self.flow.get("entry")==sid:
            self.flow.pop("entry")
            if remaining:
                self.flow["entry"]=remaining[0]["id"]
        self.render(remaining[0]["id"] if remaining else None)
        self.remember(before)

    def add_stage(self):
        if self.preview_state:
            return
        dlg=QDialog(self)
        dlg.setWindowTitle("新增阶段")
        form=QFormLayout(dlg)
        name=QLineEdit()
        sid=QLineEdit()
        n=1
        while f"stage_{n}" in self.nodes:
            n+=1
        sid.setText(f"stage_{n}")
        kind=QComboBox()
        for key,label in KINDS.items():
            kind.addItem(label,key)
        form.addRow("阶段名称",name)
        form.addRow("阶段 ID",sid)
        form.addRow("类型",kind)
        buttons=QDialogButtonBox(QDialogButtonBox.StandardButton.Ok|QDialogButtonBox.StandardButton.Cancel)
        buttons.accepted.connect(dlg.accept)
        buttons.rejected.connect(dlg.reject)
        form.addRow(buttons)
        if dlg.exec():
            self.insert_stage(sid.text().strip(),name.text().strip(),kind.currentData())

    def insert_stage(self,sid,name,kind):
        if not re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]*",sid) or sid in self.nodes or not name:
            self.notify("请填写阶段名称与唯一 ID。ID 以英文字母开头，可包含字母、数字、短横线和下划线。")
            return
        before=self.snapshot()
        for node in self.nodes.values():
            if "ui" not in node.stage:
                node.stage["ui"]={"x":int(node.x()),"y":int(node.y())}
        bottom=max((node.y() for node in self.nodes.values()),default=-110)
        self.flow["stages"].append(dict(id=sid,name=name,kind=kind,ui={"x":30,"y":int(bottom)+140}))
        self.render(sid)
        self.remember(before)

    def source(self):
        return yaml.safe_dump(self.flow,allow_unicode=True,sort_keys=False)

    def text_dialog(self,title,value,readonly=False):
        dlg = QDialog(self)
        dlg.setWindowTitle(title)
        dlg.resize(760,570)
        layout = QVBoxLayout(dlg)
        edit = QPlainTextEdit(value)
        edit.setReadOnly(readonly)
        layout.addWidget(edit)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok|QDialogButtonBox.StandardButton.Cancel)
        buttons.accepted.connect(dlg.accept)
        buttons.rejected.connect(dlg.reject)
        layout.addWidget(buttons)
        return edit.toPlainText() if dlg.exec() else None

    def yaml_editor(self):
        if self.preview_state:
            self.text_dialog("查看 YAML（只读）",self.source(),readonly=True)
            return
        source = self.text_dialog("编辑 YAML 草稿",self.source())
        if source is not None:
            try:
                flow = validate(source,self.path.parent)
                if flow["id"] != self.flow["id"]:
                    raise ValueError("流程 ID 与当前任务组不同")
                before=self.snapshot()
                self.flow = copy.deepcopy(flow)
                self.render(before[1])
                self.remember(before)
            except ValueError as exc:
                self.notify(str(exc))

    def save(self):
        if self.preview_state:
            return
        try:
            if self.flow==parse(self.active):
                return
            source = self.source()
            validate(source,self.path.parent)
            from . import flow_check
            found = flow_check.check(parse(source),self.path.parent,self.db)
            bad = flow_check.errors(found)
            if bad and QMessageBox.warning(self,"流程有逻辑错误",
                    "这些问题运行时一定会浪费额度或卡住：\n\n"+flow_check.report(bad)+"\n\n仍要应用吗？",
                    QMessageBox.StandardButton.Yes|QMessageBox.StandardButton.No,
                    QMessageBox.StandardButton.No)!=QMessageBox.StandardButton.Yes:
                return
            if self.draft_conflict:
                raise ValueError("其他窗口已保存新草稿，请先处理草稿冲突")
            diff = "\n".join(difflib.unified_diff(self.active.splitlines(),source.splitlines(),
                fromfile="草稿基于的运行版本",tofile="草稿",lineterm=""))
            if self.disk!=self.active:
                diff+="\n\n"+"\n".join(difflib.unified_diff(self.disk.splitlines(),source.splitlines(),
                    fromfile="将要替换的磁盘文件",tofile="草稿",lineterm=""))
            if self.text_dialog("确认应用流程变更",diff or "流程无变化",True) is not None:
                with transaction(self.db):
                    if self.db.execute("SELECT active_version FROM projects WHERE id=?",(self.pid,)).fetchone()[0]!=self.base_version:
                        raise ValueError("运行版本已更新，请放弃草稿或从磁盘重载后再应用")
                    row=self.db.execute("SELECT revision FROM workflow_drafts WHERE project=?",(self.pid,)).fetchone()
                    if (row[0] if row else None)!=self.draft_revision:
                        self.draft_conflict=True
                        raise ValueError("其他窗口已修改草稿，请检查后再应用")
                    activate(self.db,self.path,source,write=True,expected=self.disk)
                    self.db.execute("DELETE FROM workflow_drafts WHERE project=?",(self.pid,))
                self.load(self.pid)
        except (OSError,ValueError,sqlite3.Error) as exc:
            self.check_disk()
            self.notify(str(exc))

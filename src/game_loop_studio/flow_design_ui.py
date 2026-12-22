"""任务书预览里的「流程建议」，以及让 Loop 助手按任务书设计流程的窗口。

导入任务书后，预览顶部告诉你这份任务书该走哪套流程：当前流程合适就不打扰；另一套明显更合适时一键改用；
都不合适时请 Loop 助手设计，设计结果经过格式与逻辑核验（死循环、假逻辑、效率）才能应用。
任务组的工作还没开工时直接换掉它的流程；已有工作项开工时用新流程新建任务组，把这份任务书移过去。"""
import json
import time
from html import escape
from pathlib import Path

from PySide6.QtCore import QTimer
from PySide6.QtWidgets import (QDialog,QDialogButtonBox,QFrame,QHBoxLayout,QInputDialog,QLabel,QMessageBox,QTextBrowser,
    QVBoxLayout)

from . import briefs,flow_check,flow_match,projects,store
from .widgets import button

KIND_LABEL = {"agent":"模型","script":"零额度脚本","human_gate":"人工签收","terminal":"终点"}


def item_count(db, pid):
    return projects.started_items(db,pid)


def apply_flow(parent, window, bid, source, label):
    """Put the brief's task group on this flow: replace it while the group is empty, otherwise make a new group
    with it and move the brief there. Returns a message, or None when the person backed out."""
    db = window.db
    row = briefs.load(db,bid)
    pid = row["project"]
    group = db.execute("SELECT name,umbrella FROM projects WHERE id=?",(pid,)).fetchone()
    count = item_count(db,pid)
    if not count:
        if QMessageBox.question(parent,"改用这套流程",
                f"把任务组「{store.group_label(group['name'])}」的流程换成「{label}」？\n\n"
                "任务组的工作还没开工，可以整套替换：已入队的工作项从新流程第一个阶段开始，这份任务书按新流程重新校验。"
                "原来的流程留在历史版本里。")\
                !=QMessageBox.StandardButton.Yes:
            return None
        projects.replace_flow(db,window.home,pid,source)
        finish(source)
        return f"任务组流程已换成「{label}」，任务书已按新流程重新校验"
    name,ok = QInputDialog.getText(parent,"用这套流程新建任务组",
        f"任务组「{store.group_label(group['name'])}」已有 {count} 个工作项开工，不能整套换流程。\n"
        f"用「{label}」新建一个任务组，并把这份任务书移过去。新任务组名称：",
        text=f"{store.group_label(group['name'])} · {label}")
    if not ok or not name.strip():
        return None
    new,_ = projects.create_group(db,window.home,group["umbrella"] or store.group_label(group["name"]),name.strip(),source)
    briefs.move(db,bid,new,expected=row["updated"])
    finish(source)
    if hasattr(window,"project_list"):
        window.project_list(new)
    return f"已用「{label}」新建任务组「{name.strip()}」，任务书已移过去并按新流程重新校验"


def finish(source):
    """A designed flow's draft folder has been copied into the group: it is no longer needed."""
    if source[0]=="folder":
        import shutil
        shutil.rmtree(source[1],ignore_errors=True)


class FlowPanel(QFrame):
    """The 「流程建议」 strip at the top of the brief preview. Hidden when the current flow fits."""
    def __init__(self, dialog):
        super().__init__(dialog)
        self.dialog = dialog
        self.setObjectName("actionPanel")
        line = QHBoxLayout(self)
        line.setContentsMargins(12,8,10,8)
        self.text = QLabel()
        self.text.setWordWrap(True)
        line.addWidget(self.text,1)
        self.use_button = button("改用",self.use,True)
        self.design_button = button("让 Loop 助手设计流程…",self.design)
        line.addWidget(self.use_button)
        line.addWidget(self.design_button)
        self.result = None
        self.key = None
        self.hide()

    def refresh(self, row, editable):
        db = self.dialog.w.db
        version = db.execute("SELECT active_version FROM projects WHERE id=?",(row["project"],)).fetchone()[0]
        key = (row["id"],row["updated"],row["project"],version)
        if not editable:
            self.hide()
            return
        if key!=self.key:
            self.key = key
            try:
                self.result = flow_match.suggest(db,row["project"],row["raw"],json.loads(row["plan"]))
            except (OSError,ValueError,KeyError) as exc:
                self.result = None
                self.text.setText(f"无法判断流程是否合适：{exc}")
        result = self.result
        if not result or result["verdict"]=="fits":
            self.hide()
            return
        best = result["ranked"][0] if result["ranked"] else None
        self.text.setText("流程建议：" + flow_match.explain(result))
        self.use_button.setVisible(bool(best))
        if best:
            self.use_button.setText(("改用「" if result["verdict"]=="switch" else "仍用最接近的「")+best["name"]+"」")
            self.use_button.setProperty("primary",result["verdict"]=="switch")
        self.use_button.setObjectName("primary" if result["verdict"]=="switch" else "")
        self.design_button.setObjectName("primary" if result["verdict"]=="design" else "")
        for b in (self.use_button,self.design_button):
            b.style().unpolish(b)
            b.style().polish(b)
        self.show()

    def use(self):
        best = self.result["ranked"][0]
        message = apply_flow(self,self.dialog.w,self.dialog.bid,tuple(best["source"]),best["name"])
        self.done(message)

    def design(self):
        dlg = DesignDialog(self.dialog.w,self.dialog.bid,self)
        dlg.exec()
        self.done(dlg.message)

    def done(self, message):
        if not message:
            return
        self.key = None
        self.dialog.load()
        self.dialog.w.notice(message)
        designer = getattr(self.dialog.w,"designer",None)
        if designer is not None and getattr(self.dialog.w,"pid",None)==briefs.load(self.dialog.w.db,self.dialog.bid)["project"]:
            designer.load(self.dialog.w.pid)


class DesignDialog(QDialog):
    """Loop 助手 drafts a flow for the brief; the draft is compiled and checked before it can be applied."""
    def __init__(self, window, bid, parent=None):
        super().__init__(parent or window)
        self.w,self.bid = window,bid
        self.message = None
        self.result = None
        self.future = None
        self.cancel = {}
        self.progress = []
        self.setWindowTitle("按任务书设计流程")
        self.resize(820,620)
        layout = QVBoxLayout(self)
        intro = QLabel("Loop 助手会读这份任务书，按「先零额度核验、再模型复核、最后最多一次人工签收」的原则编排工序。"
                       "设计结果要通过格式和逻辑核验（不能有原地打转的返修回路、打不回去的复核、判空气的校验）才能应用；"
                       "不通过会把问题退给它改一轮。")
        intro.setWordWrap(True)
        intro.setObjectName("muted")
        layout.addWidget(intro)
        self.view = QTextBrowser()
        layout.addWidget(self.view,1)
        self.status = QLabel()
        self.status.setWordWrap(True)
        layout.addWidget(self.status)
        buttons = QDialogButtonBox()
        self.apply_button = buttons.addButton("应用这套流程",QDialogButtonBox.ButtonRole.AcceptRole)
        self.apply_button.setObjectName("primary")
        self.again_button = buttons.addButton("重新设计",QDialogButtonBox.ButtonRole.ActionRole)
        self.stop_button = buttons.addButton("停止",QDialogButtonBox.ButtonRole.ActionRole)
        close = buttons.addButton("关闭",QDialogButtonBox.ButtonRole.RejectRole)
        self.apply_button.clicked.connect(self.apply)
        self.again_button.clicked.connect(self.start)
        self.stop_button.clicked.connect(self.stop)
        close.clicked.connect(self.reject)
        layout.addWidget(buttons)
        self.timer = QTimer(self)
        self.timer.timeout.connect(self.poll)
        self.apply_button.setEnabled(False)
        self.start()

    def start(self):
        from . import assistant,flow_design
        from .assistant_ui import POOL
        if self.future and not self.future.done():
            return
        row = briefs.load(self.w.db,self.bid)
        home,pid,raw,plan = self.w.home,row["project"],row["raw"],json.loads(row["plan"])
        self.progress,self.cancel = [],{}
        progress,cancel = self.progress,self.cancel
        def work():
            db = store.connect(home)
            try:
                return flow_design.design(home,db,pid,raw,plan,
                    lambda question:assistant.ask(home,question,[],pid,"",progress.append,cancel),progress.append)
            finally:
                db.close()
        self.started = time.monotonic()
        self.future = POOL.submit(work)
        self.apply_button.setEnabled(False)
        self.again_button.setEnabled(False)
        self.stop_button.show()
        self.view.setHtml("<p>Loop 助手正在读任务书、编排工序……</p>")
        self.timer.start(400)

    def stop(self):
        self.cancel["stopped"] = True
        process = self.cancel.get("process")
        if process and process.poll() is None:
            process.kill()

    def poll(self):
        self.status.setText(f"设计中…　{int(time.monotonic()-self.started)} 秒"+(f"　·　{self.progress[-1]}" if self.progress else ""))
        if not self.future or not self.future.done():
            return
        self.timer.stop()
        self.stop_button.hide()
        self.again_button.setEnabled(True)
        try:
            self.result = self.future.result()
        except Exception as exc:      # the assistant explains its own failures (no key, quota, refused draft …)
            self.status.setText("")
            self.view.setHtml("<h3>没有得到可用的流程</h3><pre style='white-space:pre-wrap'>"+escape(str(exc))+"</pre>"
                              "<p>可以重新设计，或先套用最接近的模板，再到「流程编排」里调整。</p>")
            return
        self.status.setText(f"第 {self.result['attempts']} 轮通过核验")
        self.view.setHtml(render(self.result))
        self.apply_button.setEnabled(True)

    def apply(self):
        result = self.result
        if not result:
            return
        name = result["flow"]["name"]
        try:
            self.message = apply_flow(self,self.w,self.bid,("folder",result["folder"]),name)
        except (OSError,ValueError) as exc:
            QMessageBox.warning(self,"没有应用",str(exc))
            return
        if self.message:
            self.accept()

    def reject(self):
        if self.future and not self.future.done():
            self.stop()
        super().reject()


def render(result):
    flow,spec = result["flow"],result["spec"]
    by_id = {s["id"]:s for s in flow["stages"]}
    order = flow_check.main_path(flow)
    lines = [f"<h2 style='margin:2px 0'>{escape(flow['name'])}</h2>",
             f"<p>{escape(str(spec.get('why') or ''))}</p>",
             f"<p><b>{escape(flow_check.describe(result['cost']))}</b></p><ol>"]
    for sid in order:
        s = by_id[sid]
        t = s.get("transitions") or {}
        rework = by_id.get(t.get("REWORK"),{}).get("name")
        lines.append(f"<li><b>{escape(s['name'])}</b>　<span style='color:gray'>{KIND_LABEL.get(s['kind'],s['kind'])}"
                     +(f" · 不合格退回「{escape(rework)}」，最多 {s.get('max_reworks',3)} 次" if rework else "")+"</span>"
                     +(f"<br><span style='color:gray'>{escape(s.get('question',''))}</span>" if s.get("question") else "")+"</li>")
    lines.append("</ol>")
    found = result["issues"]
    lines.append("<h3>逻辑核验</h3>"+("<p>通过：没有死循环、没有打不回去的复核、每个制作阶段后都有核对。</p>" if not found else
                 "<p>没有错误，有这些提醒：</p><ul>"+"".join(f"<li>{escape(i['message'])}"
                 +(f"（建议：{escape(i['fix'])}）" if i["fix"] else "")+"</li>" for i in found)+"</ul>"))
    prompts = Path(result["folder"])/"prompts"
    if prompts.is_dir():
        lines.append("<h3>各阶段提示词</h3>")
        for sid in order:
            path = prompts/f"{sid}.md"
            if path.is_file():
                lines.append(f"<p><b>{escape(by_id[sid]['name'])}</b><br>{escape(path.read_text('utf-8').strip())}</p>")
    return "".join(lines)

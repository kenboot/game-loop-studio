"""追踪调查：整批任务完成后，一次性给出整体评价、工人评分，并决定采纳哪些改进经验。"""
import json
from html import escape

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (QComboBox,QDialog,QFormLayout,QLabel,QLineEdit,QListWidget,QListWidgetItem,
    QMessageBox,QPlainTextEdit,QSpinBox,QSplitter,QTextBrowser,QVBoxLayout,QWidget)

from . import flows,insights
from .workflow import stages
from .widgets import bar,button

SCALE = [("5 · 非常好",5),("4 · 较好",4),("3 · 一般",3),("2 · 较差",2),("1 · 很差",1)]


def hours(minutes):
    return f"{minutes/60:.1f} 小时" if minutes>=90 else f"{minutes:.0f} 分钟"


def sheet_html(sheet):
    rows = "".join(
        f"<tr><td>{escape(w['name'])}</td><td>{w['runs']}</td>"
        f"<td>{'—' if w['acceptance'] is None else format(w['acceptance'],'.0%')}</td>"
        f"<td>{w['failed']}</td><td>{w['tokens']:,}</td><td>{insights.money(w['cost'])}</td><td>{hours(w['minutes'])}</td></tr>"
        for w in sheet["workers"].values())
    wall = sheet["wall"] or 1
    tips = "".join(f"<li>{escape(t)}</li>" for t in sheet["tips"]) or "<li>暂无明显的浪费或瓶颈。</li>"
    return (f"<h2>{escape(sheet.get('title','已完成的任务'))}</h2>"
            f"<p><b>自动评估 {sheet['auto_grade']}（{sheet['auto_score']} 分）</b>　"
            f"{sheet['items']} 项中 {sheet['first_pass']} 项未被打回 · 人工介入 {sheet['interventions']} 次 · 执行失败 {sheet['failures']} 次</p>"
            f"<p>消耗 {sheet['tokens']:,} tokens{'（含估算）' if sheet['estimated'] else ''}，估算成本 {insights.money(sheet['cost'])}；"
            f"返修占 {sheet['rework_share']:.0%}，失败占 {sheet['failure_share']:.0%}</p>"
            f"<p>总耗时 {hours(sheet['wall'])}：执行 {sheet['active']/wall:.0%} · 排队 {sheet['queue']/wall:.0%} · "
            f"等待人工 {sheet['human']/wall:.0%}</p>"
            "<table cellpadding='4'><tr><th>工人</th><th>运行</th><th>交付通过</th><th>失败</th><th>tokens</th>"
            f"<th>成本</th><th>用时</th></tr>{rows}</table><h3>改进建议</h3><ul>{tips}</ul>")


class SurveyDialog(QDialog):
    def __init__(self, window, sid):
        super().__init__(window)
        self.w,self.sid = window,sid
        self.result_message = None
        row = window.db.execute("SELECT * FROM surveys WHERE id=?",(sid,)).fetchone()
        if not row or row["status"]!="PENDING":
            raise ValueError("这份追踪调查已处理")
        self.sheet = json.loads(row["snapshot"])
        self.setWindowTitle("追踪调查与绩效评定")
        self.resize(980,700)
        layout = QVBoxLayout(self)
        split = QSplitter()
        view = QTextBrowser()
        view.setHtml(sheet_html(self.sheet))
        split.addWidget(view)
        form_host = QWidget()
        form = QFormLayout(form_host)
        self.scores = {}
        for key,label in (("overall","整体效果"),("quality","交付质量"),("timeliness","时效")):
            box = QComboBox()
            for text,value in SCALE:
                box.addItem(text,value)
            box.setCurrentIndex(1)
            form.addRow(label,box)
            self.scores[key] = box
        self.met = QComboBox()
        for text,value in (("达到验收标准","yes"),("部分达到","partly"),("未达到","no")):
            self.met.addItem(text,value)
        form.addRow("验收标准",self.met)
        self.worker_scores = {}
        for wid,info in self.sheet["workers"].items():
            spin = QSpinBox()
            spin.setRange(0,5)
            spin.setSpecialValueText("不评")
            spin.setSuffix(" 分")
            form.addRow("工人 · "+info["name"],spin)
            self.worker_scores[wid] = spin
        self.comment = QPlainTextEdit()
        self.comment.setPlaceholderText("这批任务做得怎么样？哪里不满意？")
        self.comment.setMaximumHeight(80)
        form.addRow("评价",self.comment)
        form.addRow(QLabel("勾选要采纳的经验，之后会写入对应阶段的提示词："))
        self.lessons = QListWidget()
        for lesson in self.sheet.get("lessons",[]):
            item = QListWidgetItem(f"「{lesson['stage_name']}」{lesson['text']}")
            item.setData(Qt.ItemDataRole.UserRole,lesson)
            item.setFlags(item.flags()|Qt.ItemFlag.ItemIsUserCheckable)
            item.setCheckState(Qt.CheckState.Unchecked)
            self.lessons.addItem(item)
        if not self.lessons.count():
            self.lessons.addItem("本批没有自动归纳出的经验，可在下方补充。")
        self.lessons.setMaximumHeight(120)
        form.addRow(self.lessons)
        flow = stages(flows.project_flow(window.db,row["project"]))
        self.own_stage = QComboBox()
        for sid_,s in flow.items():
            if s["kind"] in ("agent","script"):
                self.own_stage.addItem(s["name"],sid_)
        self.own_text = QLineEdit()
        self.own_text.setPlaceholderText("补充一条经验，例如：导出前先检查命名规则")
        form.addRow("补充经验 · 阶段",self.own_stage)
        form.addRow("补充经验 · 内容",self.own_text)
        split.addWidget(form_host)
        split.setSizes([560,420])
        layout.addWidget(split,1)
        self.submit_button = button("提交评价",self.guard(self.submit),True)
        layout.addLayout(bar(button("跳过本次",self.guard(self.skip)),None,button("稍后再填",self.reject),self.submit_button))

    def guard(self, fn):
        def run():
            try:
                fn()
            except ValueError as exc:
                QMessageBox.warning(self,"追踪调查",str(exc))
        return run

    def adopted(self):
        chosen = [self.lessons.item(i).data(Qt.ItemDataRole.UserRole) for i in range(self.lessons.count())
                  if self.lessons.item(i).checkState()==Qt.CheckState.Checked]
        if self.own_text.text().strip() and self.own_stage.currentData():
            chosen.append({"stage":self.own_stage.currentData(),"text":self.own_text.text().strip()})
        return [c for c in chosen if c]

    def submit(self):
        self.result_message = insights.submit_survey(self.w.db,self.sid,
            **{k:box.currentData() for k,box in self.scores.items()},met=self.met.currentData(),
            comment=self.comment.toPlainText(),workers={k:s.value() for k,s in self.worker_scores.items()},
            adopt=self.adopted())
        self.accept()

    def skip(self):
        self.result_message = insights.skip_survey(self.w.db,self.sid)
        self.accept()


def review(window, sid):
    dlg = SurveyDialog(window,sid)
    dlg.exec()
    return dlg.result_message or "追踪调查留到下一次集中处理"

import html
import re

from PySide6.QtCore import QTimer
from PySide6.QtWidgets import QComboBox,QDialog,QTextBrowser,QVBoxLayout

from .theme import T,heading_family
from .widgets import STATUS,bar,button,heading


def report_html(body):
    labels={**STATUS,"COMPLETED":"已回件","RATE_LIMITED":"服务商限流","AUTH_ERROR":"需要登录","TIMEOUT":"等待超时"}
    def translated(text):
        escaped=html.escape(re.sub(r"\b[A-Z][A-Z_]+\b",lambda m:labels.get(m[0],m[0]),text))
        return re.sub(r"\*\*(.+?)\*\*",r"<b>\1</b>",escaped)     # Markdown bold, e.g. **建议现在集中处理**
    blocks=[]
    section=""
    headings=re.findall(r"^##\s+(.+)$",body,re.MULTILINE)
    chapter=0
    counts=[]
    def flush_counts():
        if counts:
            blocks.append("<table cellspacing='5' cellpadding='6'><tr>"+"".join(
                f"<td bgcolor='{T['accent_s']}'><b>"+entry+"</b></td>" for entry in counts)+"</tr></table>")
            counts.clear()
    for line in body.splitlines():
        line=line.strip()
        if not line:
            continue
        if line.startswith("#"):
            flush_counts()
            level=min(3,len(line)-len(line.lstrip("#")))
            if level==2:
                section=line[level:].strip()
                if not chapter and len(headings)>1:
                    links=[f'<a href="#section-{n}">{translated(name.strip())}</a>' for n,name in enumerate(headings)]
                    blocks.append("<p>"+"　·　".join(links)+"</p>")
                blocks.append(f'<h2><a name="section-{chapter}">{translated(section)}</a></h2>')
                chapter+=1
                continue
            blocks.append(f"<h{level}>{translated(line[level:].strip())}</h{level}>")
        elif section=="当前任务" and line.startswith("- "):
            counts.append(translated(line[2:]))
        elif section=="需要处理" and (link:=re.fullmatch(r"\[([^\]]+)\]\((gls://project/\d+/(?:decision|brief|workers|item)/\d+)\)",line)):
            blocks.append(f'<p><a href="{link[2]}">{html.escape(link[1])}</a></p>')
        elif section=="成品清单" and (link:=re.fullmatch(r"- \[打开文件\]\((file://[^\s)]+)\)\s+(.+)",line)):
            blocks.append(f'<p><a href="{html.escape(link[1])}">打开文件</a>　{html.escape(link[2])}</p>')
        elif line.startswith("- ") and section in ("等待决定","本期回件") and " · " in line:
            ident,detail=line[2:].split(" · ",1)
            blocks.append("<h3>"+translated(ident)+"</h3><p>"+translated(detail)+"</p>")
        else:
            blocks.append("<p>"+translated(line.removeprefix("- "))+"</p>")
    flush_counts()
    head = heading_family()
    css = (f"body{{color:{T['text']};font-family:'Microsoft YaHei UI';font-size:11pt}}"
           f"h1{{font-family:'{head}';font-size:21pt;color:{T['text']};margin:6px 0 12px}}"
           f"h2{{font-family:'{head}';font-size:15pt;color:{T['accent_t'] if not T['dark'] else T['accent']};margin:22px 0 8px}}"
           f"h3{{font-size:12pt;color:{T['text2']};margin:15px 0 4px}}p{{line-height:155%;margin:6px 0 9px}}"
           f"a{{color:{T['accent']}}}")
    return "<html><head><style>"+css+"</style></head><body>"+"".join(blocks)+"</body></html>"


def reader(open_action):
    view=QTextBrowser()
    view.setOpenLinks(False)
    def follow(url):
        if url.scheme() in ("gls","file"):
            open_action(url)
        elif url.fragment():
            view.scrollToAnchor(url.fragment())
    view.anchorClicked.connect(follow)
    view.document().setDocumentMargin(28)
    view.setAccessibleName("工作汇报正文")
    return view


def setup_reader(window,layout):
    window.report_list=QComboBox()
    window.report_list.setMinimumWidth(195)
    window.report_list.currentIndexChanged.connect(window.show_report)
    layout.addLayout(bar(heading("工作汇报"),window.report_list,None,
        button("专注阅读",lambda:focus(window)),button("生成汇报",window.do(window.report),True)))
    window.report_view=reader(window.follow_project_link)
    layout.addWidget(window.report_view,1)
    window.report_key=None


def display_report(window,body):
    key=(window.pid,window.report_list.currentData(),body)
    if window.report_key==key:
        return
    window.report_key=key
    window.report_view.setHtml(report_html(body or "暂无工作汇报。点击「生成汇报」查看当前任务组进展。"))


def focus(window):
    dlg=QDialog(window)
    dlg.setWindowTitle(window.project_title()+" · 工作汇报")
    layout=QVBoxLayout(dlg)
    def open_action(url):
        dlg.accept()
        window.follow_project_link(url)
    view=reader(open_action)
    view.setHtml(window.report_view.toHtml())
    layout.addLayout(bar(heading("工作汇报"),None,button("返回工作台",dlg.accept)))
    layout.addWidget(view,1)
    key=window.report_key
    original=window.report_view.verticalScrollBar()
    expanded=view.verticalScrollBar()
    position=original.value()/max(1,original.maximum())
    dlg.showMaximized()
    QTimer.singleShot(0,lambda:expanded.setValue(round(position*expanded.maximum())))
    dlg.exec()
    if window.report_key==key and expanded.maximum():
        original.setValue(round(expanded.value()/expanded.maximum()*original.maximum()))

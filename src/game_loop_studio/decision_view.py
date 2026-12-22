"""「需你决定」详情：先说为什么停在这里、工人的一句话结论，再给处理方式和验收标准，文件分组列出，完整记录放最后。"""
from html import escape
from pathlib import Path

from .theme import T

WHY = {
    "WORKER_QUESTION":"{worker}在「{stage}」没有判通过，也没有打回，而是请你裁定。",
    "EXTERNAL_EVIDENCE":"「{stage}」需要项目方提供材料或签认。补齐后从本阶段继续复核。",
    "PRESTART_QUESTION":"任务书里有开工前要回答的问题，答复后才会开始。",
    "STAGE_NEED_HUMAN":"流程在「{stage}」设了人工签收，前面的工人做完后要由你确认才能继续。",
    "STAGE_BLOCKED":"{worker}在「{stage}」报告无法继续，需要你排除障碍。",
    "GROUP_BLOCKED":"整组卡在同一个原因上，已暂停本组派单。修好这一处，全组一起恢复。",
    "EXEC_ERROR":"「{stage}」连续执行失败，可接手的工人都已试过。",
    "REWORK_LIMIT":"「{stage}」返修次数超过上限，换人再做一轮后仍未通过。",
    "NO_REWORK_ROUTE":"工人要求返修，但流程里「{stage}」没有返修出口。",
    "WORKFLOW_MIGRATION":"新应用的流程删除了这一项所在的阶段，需要你为它选择新阶段。",
}
FILE_GROUPS = (("delivery","交付成品"),("source","原稿与工单"),("evidence","本轮证据"),("log","运行日志"),("other","其他文件"))


def short(text, limit=160):
    text = " ".join(str(text or "").split())
    return text if len(text)<=limit else text[:limit-1]+"…"


def why_text(reason, worker, stage):
    return WHY.get(reason,"需要你处理。").format(worker=(worker+" ") if worker else "工人",stage=stage)


def classify(paths, runs_root, delivery=None, package=None):
    """Group attachment paths by what they are, so the reader sees the deliverable before the logs."""
    groups = {key:[] for key,_ in FILE_GROUPS}
    runs_root = str(Path(runs_root).resolve()).lower()
    for path in paths:
        resolved = str(Path(path).resolve()).lower()
        if resolved.endswith(".log"):
            groups["log"].append(path)
        elif resolved.startswith(runs_root):
            groups["evidence"].append(path)
        elif delivery and resolved.startswith(str(Path(delivery).resolve()).lower()):
            groups["delivery"].append(path)
        elif package and resolved.startswith(str(Path(package).resolve()).lower()):
            groups["source"].append(path)
        else:
            groups["other"].append(path)
    return groups


def paragraphs(text):
    return "".join(f"<p>{escape(part.strip()).replace(chr(10),'<br>')}</p>" for part in str(text).split("\n\n") if part.strip())


def render(*, title, facts, reason, worker, stage, conclusion, previous_notes, actions, criteria, files,
           folders, full_text, instruction, peers=0, standard=""):
    muted,accent = T["muted"],T["accent_t"] if not T.get("dark") else T["accent"]
    head = (f"<h2 style='margin:0 0 4px 0'>{escape(title)}</h2>"
            f"<p style='color:{muted};margin:0 0 12px 0'>{'　·　'.join(escape(f) for f in facts)}</p>")
    card = [f"<p style='margin:0 0 6px 0'><b>为什么停在这里</b></p><p style='margin:0'>{escape(why_text(reason,worker,stage))}</p>"]
    if conclusion:
        card.append(f"<p style='margin:10px 0 0 0'><b>{escape(worker+' ' if worker else '工人')}的结论</b></p>"
                    f"<p style='margin:2px 0 0 0'>{escape(short(conclusion,420))}</p>")
    if previous_notes:
        card.append(f"<p style='margin:10px 0 0 0'><b>你上次打回的意见</b>　{escape(short(previous_notes,240))}</p>")
    if peers:
        card.append(f"<p style='margin:10px 0 0 0'><b>同阶段还有 {peers} 项的问题与回件依据相同</b>　"
                    "处理时可以勾选「同时回复」一次解决；如果是整组都适用的判断，再勾选「作为本组规则」。</p>")
    summary = (f"<table width='100%' cellspacing='0' cellpadding='12' bgcolor='{T['warn_s']}'>"
               f"<tr><td>{''.join(card)}</td></tr></table>")
    if standard:
        summary += f"<p style='color:{muted};margin:8px 0 0 0'>本组完成标准：{escape(short(standard,300))}</p>"
    choices = "".join(f"<li><b>{escape(label)}</b> → {escape(effect)}</li>" for label,effect in actions)
    body = [head,summary,f"<h3>处理方式</h3><ul>{choices}</ul>"]
    if criteria:
        body.append("<h3>验收标准</h3><ul>"+"".join(f"<li>{escape(str(c))}</li>" for c in criteria)+"</ul>")
    else:
        body.append(f"<h3>验收标准</h3><p style='color:{muted}'>任务书未填写验收标准。</p>")
    listed = [(label,files.get(key,[])) for key,label in FILE_GROUPS if files.get(key)]
    if listed or folders:
        body.append("<h3>相关文件</h3>")
        for label,path in folders:
            body.append(f"<p style='margin:2px 0'><b>{escape(label)}</b>　<span style='color:{muted}'>{escape(str(path))}</span></p>")
        for label,paths in listed:
            names = "、".join(escape(Path(p).name) for p in paths[:12])+(f" 等 {len(paths)} 个" if len(paths)>12 else "")
            body.append(f"<p style='margin:6px 0 2px 0'><b>{label}</b>（{len(paths)}）　{names}</p>")
        body.append(f"<p style='color:{muted}'>点下方「核对与处理」可对照材料、补录表格并提交决定。</p>")
    if full_text and short(full_text,100000)!=short(conclusion or "",100000):
        body.append(f"<h3 style='color:{accent}'>完整记录</h3><div style='color:{T['text2']}'>{paragraphs(full_text)}</div>")
    if instruction:
        body.append(f"<h3>任务说明</h3>{paragraphs(instruction)}")
    return "".join(body)

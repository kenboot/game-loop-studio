"""三个数字回答「这一批做得怎么样」：找了几次人、哪类问题最常见、结果的质量。

- 介入：找了人的决定分两类。「真正需要判断」是只有人能回答的事；「本该自动处理」是执行异常、运行环境、输入没到、
  上游没交文件、流程缺陷这类，本该由产品自己消化（见客户版设计 3.5）。另外统计自动处理和换路完成的次数。
- 缺陷：没有正常回件的运行，按「流程 · 阶段 · 类别 · 原因」归类计数。修产品时一次修掉一类，而不是一件件排查。
- 质量：本期完成的工作项里，一次通过（没有返修、没有被人打回）的比例、被人打回的比例、单件成本与耗时。

只读数据库，不改任何状态；工作汇报和 `game-loop-studio metrics` 命令都用这里的结果。"""
import json
import re
import time
from collections import Counter

from . import faults, inputs
from .dependencies import NO_FILES
from .store import group_label

SYSTEM_REASONS = {"EXEC_ERROR":"执行异常","NO_REWORK_ROUTE":"流程缺少返修出口","WORKFLOW_MIGRATION":"流程变更后需重选阶段"}
REROUTE_ACTIONS = ("auto_failover","auto_switch","auto_write_retry","auto_capability","auto_revision")
AUTO_EVENTS = ("AUTO","ENVIRONMENT","LAUNCH","RECOVERY","WAITING_INPUT","REROUTE","CONSISTENCY")
DEFECT_STATES = ("LAUNCH_ERROR","TOOL_DENIED","FAILED","TIMEOUT")
UPSTREAM_EMPTY = re.compile(r"(前置|上游).{0,40}(附件|文件|结果).{0,8}(为空|为 ?0|为零|没有|缺)"
                            r"|标[为记]\s*DONE.{0,30}(为空|为 ?0|为零|没有)")
MISSING_WORDS = re.compile(r"不存在|缺失|找不到|未找到|没有找到")


def decision_cause(reason, question):
    """('business' | 'needless', label): whether a decision really needed a person, and why it came up."""
    if reason in SYSTEM_REASONS:
        return "needless",SYSTEM_REASONS[reason]
    question = question or ""
    cause = faults.answer_environment_fault(question) or faults.environment_fault(question)
    if cause:
        return "needless","运行环境（"+cause+"）"
    if NO_FILES in question or UPSTREAM_EMPTY.search(question):
        return "needless","上游没有交付文件"
    if reason in ("WORKER_QUESTION","PRESTART_QUESTION","STAGE_BLOCKED") and MISSING_WORDS.search(question) \
            and inputs.ABSOLUTE.search(question):
        return "needless","输入没有到位"
    from .diagnosis import DECISION_REASONS
    return "business",DECISION_REASONS.get(reason,"待决定")


def interventions(db, pid=None, start=0, end=None):
    end = time.time() if end is None else end
    rows = db.execute("""SELECT d.reason,d.question,d.action FROM decisions d JOIN work_items i ON i.id=d.item
        WHERE (? IS NULL OR i.project=?) AND d.created>? AND d.created<=? AND d.reason!='HUMAN_NOTE'""",(pid,pid,start,end)).fetchall()
    business,needless = Counter(),Counter()
    rerouted = 0
    for r in rows:
        action = r["action"] or ""
        if r["reason"]=="CUSTOMER_FEEDBACK":
            continue          # the customer sending work back is the returned-items figure, not the product asking
        if action in REROUTE_ACTIONS:
            rerouted += 1
            continue
        if action=="superseded" or action.startswith("auto"):
            continue
        kind,label = decision_cause(r["reason"],r["question"])
        (business if kind=="business" else needless)[label] += 1
    auto = db.execute(f"""SELECT count(*) FROM events WHERE (? IS NULL OR project=?) AND ts>? AND ts<=?
        AND kind IN ({','.join('?'*len(AUTO_EVENTS))})""",(pid,pid,start,end,*AUTO_EVENTS)).fetchone()[0]
    return {"business":sum(business.values()),"business_causes":dict(business.most_common()),
            "needless":sum(needless.values()),"needless_causes":dict(needless.most_common()),
            "rerouted":rerouted,"auto":auto}


def _short(text, limit=48):
    text = re.sub(r"[A-Za-z]:[\\/][^\s，。；]*","<路径>"," ".join((text or "").split()))
    text = re.sub(r"\d+","#",text)
    return text[:limit]


def defect_class(status, summary, result):
    """(category, cause) of a run that did not come back normally."""
    if result.get("environment_fault"):
        return "运行环境",_short(result["environment_fault"])
    if faults.is_internal(summary):
        return "工作台内部错误",_short(summary.removeprefix(faults.INTERNAL_PREFIX))
    if status=="TOOL_DENIED":
        return "工具权限受限",""
    if status=="TIMEOUT":
        return "超时",""
    cause = faults.environment_fault(summary)
    if cause:
        return "运行环境",cause
    if status=="LAUNCH_ERROR":
        return "启动失败",_short((summary or "").split("：",1)[0])
    return "执行失败",_short(summary)


def defects(db, pid=None, start=0, end=None):
    """Runs that did not come back normally, grouped so that one fix removes one whole class."""
    end = time.time() if end is None else end
    groups = {}
    for r in db.execute(f"""SELECT r.item,r.stage,r.status,r.summary,r.result,r.worker,p.flow_key,p.name group_name
            FROM stage_runs r JOIN work_items i ON i.id=r.item JOIN projects p ON p.id=i.project
            WHERE (? IS NULL OR i.project=?) AND r.finished>? AND r.finished<=?
            AND (r.status IN ({','.join('?'*len(DEFECT_STATES))}) OR json_extract(r.result,'$.environment_fault') IS NOT NULL)""",
            (pid,pid,start,end,*DEFECT_STATES)):
        try:
            result = json.loads(r["result"] or "{}")
        except ValueError:
            result = {}
        category,cause = defect_class(r["status"],r["summary"] or "",result if isinstance(result,dict) else {})
        key = (r["flow_key"],r["stage"],category,cause)
        group = groups.setdefault(key,{"flow":r["flow_key"],"group":group_label(r["group_name"]),"stage":r["stage"],
                                       "category":category,"cause":cause,
                                       "count":0,"items":set(),"workers":set()})
        group["count"] += 1
        group["items"].add(r["item"])
        if r["worker"] is not None:
            group["workers"].add(r["worker"])
    internal = db.execute("""SELECT count(*) FROM events WHERE (? IS NULL OR project=?) AND ts>? AND ts<=?
        AND kind='INTERNAL' AND item IS NULL""",(pid,pid,start,end)).fetchone()[0]
    if internal:
        groups[(None,None,"调度内部错误","")] = {"flow":None,"group":"","stage":None,"category":"调度内部错误","cause":"",
                                                "count":internal,"items":set(),"workers":set()}
    out = [{**g,"items":len(g["items"]),"workers":len(g["workers"])} for g in groups.values()]
    return sorted(out,key=lambda g:(-g["count"],str(g["flow"]),str(g["stage"])))


def quality(db, pid, start=0, end=None):
    """Items finished in the period: first-pass share, share a person sent back, cost and time per item."""
    end = time.time() if end is None else end
    done = [r[0] for r in db.execute("""SELECT id FROM work_items WHERE project=? AND status='DONE'
        AND updated>? AND updated<=?""",(pid,start,end))]
    if not done:
        return {"items":0}
    marks = ",".join("?"*len(done))
    reworked = {r[0] for r in db.execute(f"SELECT DISTINCT item FROM stage_runs WHERE item IN ({marks}) AND verdict='REWORK'",done)}
    returned = {r[0] for r in db.execute(f"""SELECT DISTINCT item FROM decisions WHERE item IN ({marks})
        AND action='return' AND reason!='WORKFLOW_MIGRATION'""",done)}
    from .insights import item_times,summarize
    spent = summarize(db,pid,items=done)
    times = item_times(db,done)
    n = len(done)
    return {"items":n,"first_pass":sum(1 for i in done if i not in reworked and i not in returned)/n,
            "returned":len(returned)/n,"tokens_per_item":spent["tokens"]/n,"cost_per_item":spent["cost"]/n,
            "estimated":spent["estimated"],
            "minutes_per_item":(sum(t["wall"] for t in times.values())/len(times)) if times else 0.0,
            "active_minutes_per_item":(sum(t["active"] for t in times.values())/len(times)) if times else 0.0}


def summary(db, pid, start=0, end=None):
    return {"interventions":interventions(db,pid,start,end),"defects":defects(db,pid,start,end),
            "quality":quality(db,pid,start,end)}


def causes_text(causes, limit=3):
    items = list(causes.items())
    text = "、".join(f"{label} {count}" for label,count in items[:limit])
    return text+(f" 等 {len(items)} 类" if len(items)>limit else "")


def report_lines(db, pid, start=0, end=None):
    """Markdown lines for the work report: interventions, quality, and the most common problem classes."""
    from .insights import money
    data = summary(db,pid,start,end)
    act,q = data["interventions"],data["quality"]
    asked = act["business"]+act["needless"]
    lines = [f"- 找你 {asked} 次：真正需要你判断 {act['business']} 次"
             +(f"，本该自动处理 {act['needless']} 次（{causes_text(act['needless_causes'])}）" if act["needless"] else "")]
    lines.append(f"- 自动处理 {act['auto']} 次，换人完成 {act['rerouted']} 次")
    if q["items"]:
        lines.append(f"- 本期完成 {q['items']} 件：一次通过 {q['first_pass']:.0%}，被打回 {q['returned']:.0%}；"
                     f"单件约 {q['tokens_per_item']:,.0f} tokens"+(f"、{money(q['cost_per_item'])}" if q["cost_per_item"] else "")
                     +f"，平均历时 {q['minutes_per_item']:.0f} 分钟（工人实际工作 {q['active_minutes_per_item']:.0f} 分钟）")
    else:
        lines.append("- 本期没有完成的工作项")
    top = data["defects"][:3]
    if top:
        from .flows import project_flow
        try:
            names = {s["id"]:s["name"] for s in project_flow(db,pid)["stages"]}
        except ValueError:
            names = {}
        lines.append("- 最常见的问题：" + "；".join(
            f"{names.get(g['stage'],g['stage']) or '调度'} · {g['category']}{('（'+g['cause']+'）') if g['cause'] else ''} "
            f"{g['count']} 次" for g in top))
    return lines

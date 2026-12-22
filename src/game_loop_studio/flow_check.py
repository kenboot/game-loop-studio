"""流程逻辑核验：格式校验（workflow.validate）只管「写得对不对」，这里管「跑起来会不会出事」。

两类问题直接拦下（error），因为它们在运行时一定浪费额度或骗过人：
- 死循环：返修回路里没有能改东西的阶段（脚本打回给脚本、复核打回给复核），只会原样重跑到返修上限；
  返修出口指向下游，打回后永远回不到发问的阶段。
- 假逻辑：返修给自己的脚本校验——同样的输入再判一遍，结论不会变。

其余是提醒（warn）：判了不合格却打不回去的复核、整条流程没有任何核对、连续两次人工签收、
先请模型复核再跑零额度脚本、提示词空泛、没有工人具备所需能力、返修上限过高等。
summary() 给出每项最少/最坏要调用几次模型、找几次人，用来比较流程效率。"""
import re
from pathlib import Path

from .assignments import is_review
from .workflow import entry as entry_of

PLACEHOLDER_PROMPT = 30      # characters: a prompt shorter than this tells a worker nothing it couldn't guess
HIGH_CAP = 6
COSTLY = 40                  # worst-case model runs per work item before we call a flow expensive


def issue(level, code, stage, message, fix=""):
    return {"level":level,"code":code,"stage":stage,"message":message,"fix":fix}


def names(flow):
    return {s["id"]:s.get("name",s["id"]) for s in flow["stages"]}


def pass_next(flow):
    return {s["id"]:(s.get("transitions") or {}).get("PASS") for s in flow["stages"]}


def main_path(flow):
    """Stage ids from the entry along PASS to the terminal (validate() guarantees this ends)."""
    nxt,path,current = pass_next(flow),[],entry_of(flow)
    while current and current not in path:
        path.append(current)
        current = nxt.get(current)
    return path


def pass_route(flow, start, goal):
    """Stages visited going from start along PASS until goal (exclusive), or None if goal is never reached."""
    nxt,route,current = pass_next(flow),[],start
    while current and current!=goal and current not in route:
        route.append(current)
        current = nxt.get(current)
    return route if current==goal else None


def checks(stage):
    """A stage that judges someone else's output: a model review, or a script that can send work back."""
    return is_review(stage) or stage.get("kind")=="script" and "REWORK" in (stage.get("transitions") or {})


def changes_things(stage):
    """A stage that can fix what a check rejected: a model stage that is not a review, or a generator script
    (it reads the feedback and rework count like any worker)."""
    return stage.get("kind") in ("agent","script") and not checks(stage)


def caps(flow, stage):
    return stage.get("max_reworks",(flow.get("defaults") or {}).get("rework_cap",3))


def check(flow, base=None, db=None, items=()):
    """Logic problems of a flow that already passed workflow.validate(). Returns a list of issue dicts.

    `items` are the IDs of the work items the flow is for: a stage prompt naming one of them carries a second copy
    of the task list that drifts from the items (Example: the prompts kept an abandoned split and an invented
    sign-off after the items were corrected)."""
    by_id = {s["id"]:s for s in flow["stages"]}
    label = names(flow)
    path = main_path(flow)
    found = []
    upstream = {sid:{other for other in by_id if other!=sid and pass_route(flow,other,sid) is not None} for sid in by_id}

    for sid,stage in by_id.items():
        target = (stage.get("transitions") or {}).get("REWORK")
        name = label[sid]
        if target:
            if target==sid:
                level = "error" if stage["kind"]!="agent" else "warn"
                found.append(issue(level,"self_rework",sid,f"「{name}」返修给自己：同样的输入再跑一遍，结果不会变",
                                   "把返修出口连到产出这份东西的制作阶段"))
            else:
                loop = pass_route(flow,target,sid)
                if loop is None:
                    found.append(issue("error","rework_forward",sid,
                                       f"「{name}」的返修出口指向「{label[target]}」，但从那里按通过走不回「{name}」：打回后不会再被检查",
                                       "返修应指向上游的制作阶段"))
                elif not any(changes_things(by_id[s]) for s in loop):
                    found.append(issue("error","dead_loop",sid,
                                       f"「{name}」打回到「{label[target]}」，这段回路里没有能修改交付的制作阶段，只会原样重跑到返修上限",
                                       "返修出口改连到负责制作的模型阶段"))
            limit = caps(flow,stage)
            if limit==0:
                found.append(issue("warn","no_retry",sid,f"「{name}」返修上限是 0：第一次不合格就直接找人",
                                   "常规取 2–3 次"))
            elif limit>HIGH_CAP:
                found.append(issue("warn","high_cap",sid,f"「{name}」最多返修 {limit} 次，问题修不好时会连续消耗额度",
                                   f"一般不超过 {HIGH_CAP} 次；超过后系统会换工人再试一轮再找人"))
        # A review with nothing made before it is an analysis step (e.g. auditing the current game), not a gate.
        if checks(stage) and any(changes_things(by_id[u]) for u in upstream[sid]):
            if not target:
                found.append(issue("warn","check_cannot_reject",sid,
                                   f"「{name}」判定不合格时没有返修出口，只能通过或找人，起不到把关作用",
                                   "补一条返修连线到制作阶段"))
        if stage["kind"]=="human_gate" and not str(stage.get("question","")).strip():
            found.append(issue("warn","gate_without_question",sid,f"「{name}」没有写要人确认什么",
                               "写清楚签收时看哪些文件、按什么标准"))

    on_path = [by_id[s] for s in path]
    if any(changes_things(s) for s in on_path) and not any(checks(s) or s["kind"]=="human_gate" for s in on_path):
        found.append(issue("warn","unchecked",None,"制作阶段的交付在结束前没有任何校验、复核或签收",
                           "至少加一个零额度脚本校验或模型复核"))
    for a,b in zip(on_path,on_path[1:]):
        if a["kind"]=="human_gate" and b["kind"]=="human_gate":
            found.append(issue("warn","double_gate",b["id"],f"「{a['name']}」之后紧接着又是人工签收「{b['name']}」",
                               "合并成一次签收，减少打扰"))
        if is_review(a) and b["kind"]=="script" and checks(b):
            found.append(issue("warn","costly_first",b["id"],
                               f"先请模型复核「{a['name']}」，再跑零额度的「{b['name']}」：脚本能挡下的问题白白花了复核额度",
                               "把脚本校验挪到模型复核之前"))
    gates = sum(1 for s in on_path if s["kind"]=="human_gate")
    if gates>1:
        found.append(issue("warn","many_gates",None,f"每个工作项要人工签收 {gates} 次",
                           "能交给复核工人按验收标准判断的，就不要每件找人"))

    if base is not None:
        for sid,stage in by_id.items():
            if stage["kind"]!="agent" or not stage.get("prompt_file"):
                continue
            try:
                text = (Path(base)/stage["prompt_file"]).read_text("utf-8-sig").strip()
            except OSError:
                continue
            if len(text)<PLACEHOLDER_PROMPT:
                found.append(issue("warn","thin_prompt",sid,f"「{label[sid]}」的提示词只有 {len(text)} 个字，工人只能靠猜",
                                   "写清楚输入在哪、产出什么、做到什么程度"))
            named = [i for i in items if i and re.search(rf"(?<![A-Za-z0-9-]){re.escape(i)}(?![A-Za-z0-9])",text)]
            if named:
                found.append(issue("error","item_specific",sid,
                                   f"「{label[sid]}」的提示词点名了具体工作项 {'、'.join(named[:4])}，把各项的做法写死在流程里",
                                   "提示词写成对每个工作项都适用的做法；各项要做什么只读 metadata.instruction、metadata.acceptance，"
                                   "要项目方确认的事项按工单原文判断"))

    if db is not None:
        import json
        tags = [set(json.loads(r["tags"] or "[]")) for r in db.execute("SELECT tags FROM workers WHERE role!='DISABLED'")]
        for sid,stage in by_id.items():
            need = set(stage.get("required_capabilities",[]))
            if stage["kind"] in ("agent","script") and need and not any(need<=t for t in tags):
                found.append(issue("warn","no_worker",sid,f"「{label[sid]}」需要能力 {'、'.join(sorted(need))}，目前没有启用的工人具备",
                                   "在「工人」里给某位工人加上这个能力，或改用已有能力"))

    cost = summary(flow)
    if cost["worst_model_runs"]>COSTLY:
        found.append(issue("warn","costly",None,f"最坏情况下每项要调用模型 {cost['worst_model_runs']} 次",
                           "降低返修上限，或把能用脚本判断的检查改成零额度校验"))
    order = {"error":0,"warn":1}
    return sorted(found,key=lambda i:order[i["level"]])


def summary(flow):
    """How much one work item costs on the happy path and at worst, in model runs and human interruptions."""
    by_id = {s["id"]:s for s in flow["stages"]}
    path = main_path(flow)
    models = sum(1 for s in path if by_id[s]["kind"]=="agent")
    scripts = sum(1 for s in path if by_id[s]["kind"]=="script")
    gates = sum(1 for s in path if by_id[s]["kind"]=="human_gate")
    worst = models
    for sid in path:
        target = (by_id[sid].get("transitions") or {}).get("REWORK")
        if not target:
            continue
        loop = pass_route(flow,target,sid) or [target]
        per_round = sum(1 for s in loop if by_id[s]["kind"]=="agent")+(1 if by_id[sid]["kind"]=="agent" else 0)
        worst += caps(flow,by_id[sid])*per_round
    return {"stages":len(path)-1,"model_runs":models,"script_runs":scripts,"human_gates":gates,"worst_model_runs":worst}


def describe(cost):
    return (f"每项 {cost['stages']} 个阶段：顺利时调用模型 {cost['model_runs']} 次、零额度脚本 {cost['script_runs']} 次、"
            f"找人 {cost['human_gates']} 次；最坏调用模型 {cost['worst_model_runs']} 次")


def errors(found):
    return [i for i in found if i["level"]=="error"]


def report(found):
    if not found:
        return "流程逻辑核验通过"
    return "\n".join(("✗ " if i["level"]=="error" else "· ")+(i["message"])+(f"（建议：{i['fix']}）" if i["fix"] else "")
                     for i in found)

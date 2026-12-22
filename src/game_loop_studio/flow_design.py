"""没有合适的流程时，让 Loop 助手按任务书设计一套，再用同一套核验把关。

Loop 助手只给出一份结构化草案（阶段、谁来做、通过和返修去哪、每个阶段的提示词），由这里编译成流程包：
- 每个制作阶段后自动可用的「基础核验」是程序自带的零额度脚本（flow_parts/deliverables_check.py），
  模型不能自己写校验脚本——自己写的脚本可能永远判通过，那就是假逻辑；
- 编译结果先过 workflow.validate（格式），再过 flow_check（死循环、假逻辑、效率）；
  有错误就把问题原样退给 Loop 助手改一次，最多 ATTEMPTS 轮，仍不通过就交给人，绝不带着错误应用；
- 底层机制由程序补齐，不进草案：交付目录所在的可写工作区、制作阶段的 workdir 和无人值守工具权限（见 delivery_access）。
  Loop 助手只管工序，这些配置漏了，工人的沙箱就写不进交付目录，整组都会卡住。"""
import json
import re
import shutil
import uuid
from pathlib import Path

import yaml

from . import delivery_access,flow_check,flow_match
from .workflow import validate

ATTEMPTS = 2
PARTS = Path(__file__).with_name("flow_parts")
ROLES = {"produce":"制作交付","review":"复核把关"}
KINDS = ("agent","check","human_gate","terminal")

PRINCIPLES = """设计原则（违反的会被自动核验拦下）：
1. 每个阶段只做一件事。制作阶段（role=produce）产出文件；复核阶段（role=review）只判断，不改东西。
2. 先零额度、后模型：每个制作阶段后面先放一个 kind=check 的「基础核验」（程序自带，核对交付文件在不在、空不空、有没有占位），
   再放模型复核。不需要自己写脚本。
3. 复核、基础核验和人工签收都必须有 rework（返修出口），指向产出被检查内容的那个制作阶段；不能指向自己，不能指向下游。
4. 有明确标准的签收由复核工人执行。下游要读取的定调、版本和附件必须安排上游实际制作、登记、核验后再放行。
   只有明确要求人工裁定的事项才设 human_gate，最多一个，写清文件和判断。
   流程中间的每个阶段都由工作台的工人执行，不要设计由项目方执行的阶段，也不要按工作项上的负责人字段（execution_owner 之类）
   分流。需求写明游戏接入、游戏内验收由项目方做时，本流程只交付文件，不设接入和游戏内取证的阶段，这些在交付后由项目方完成；
   需求要求工作台接入时，接入与游戏内验证都由工人在游戏仓库的专用分支上完成。
5. 返修上限 max_reworks 取 2 或 3。
6. 阶段 3–7 个（不含终点）。领域差别大的工序（如先灰模后贴图、先初稿后润色）拆成先后两个制作阶段，各自配核验。
7. 提示词（prompt）写给工人看：输入在哪（工作项 metadata.instruction、metadata.acceptance、上游 stage_results.<阶段>.attachments）、
   要产出什么、放在哪里（运行目录 run_dir，或 metadata.delivery 指定的交付目录）、在 attachments 里登记成品路径、做到什么程度算完成。
   复核阶段的提示词要求逐条对照 metadata.acceptance 判断。每个提示词至少 80 字。
8. 流程对每个工作项通用：提示词只写这道工序怎么做，不点名任何任务编号，不按任务分别写做法、文件名、规格或额外签收。
   各项具体做什么只在工作项 metadata 里，任务书改了流程不会跟着改，写进提示词就成了第二份会过时的任务清单。
   哪些事项要项目方确认，复核阶段按工单原文判断；派发前的范围确认由任务书确认环节完成，不写成开工条件。"""

FORMAT = """只输出 JSON，不要其他文字：
{"name":"流程名称","why":"一句话说明为什么这样编排",
 "stages":[
  {"id":"draft","name":"初稿制作","kind":"agent","role":"produce","prompt":"……","pass":"draft_check"},
  {"id":"draft_check","name":"基础核验","kind":"check","pass":"draft_review","rework":"draft"},
  {"id":"draft_review","name":"对照验收标准复核","kind":"agent","role":"review","prompt":"……","pass":"done","rework":"draft","max_reworks":3},
  {"id":"done","name":"已完成","kind":"terminal"}]}
id 只用字母、数字、下划线，以字母开头；第一个阶段就是入口；必须有且只有一个 terminal。"""


def outline(flow):
    lines = [f"「{flow.get('name','')}」："]
    for s in flow.get("stages",[]):
        t = s.get("transitions") or {}
        lines.append(f"- {s['id']} {s.get('name','')} [{s['kind']}] 通过→{t.get('PASS','—')} 返修→{t.get('REWORK','—')}")
    return "\n".join(lines)


def request(raw, plan, reference=None, problems=None, previous=None):
    tasks = [{k:t.get(k) for k in ("id","title","group")}|{"instruction":str((t.get("metadata") or {}).get("instruction",""))[:200]}
             for t in (plan or [])[:30]]
    parts = ["请为下面这份任务书设计一套 Game Loop Studio 工作流程。流程会对每个工作项依次执行，所以按「一个工作项要经过哪些工序」来设计。",
             PRINCIPLES,FORMAT,"## 任务书原文（节选）\n"+(raw or "")[:5000]]
    if tasks:
        parts.append("## 拆出的任务（节选）\n"+json.dumps(tasks,ensure_ascii=False,indent=1))
    if reference:
        parts.append("## 可参考的已有流程（领域最接近，但不完全合适）\n"+outline(reference))
    if problems and previous:
        parts.append("## 上一版草案没有通过核验，请修正后重新输出完整 JSON\n上一版：\n"+json.dumps(previous,ensure_ascii=False)
                     +"\n问题：\n"+"\n".join("- "+p for p in problems))
    return "\n\n".join(parts)


def parse_spec(text):
    match = re.search(r"\{[\s\S]*\}",text or "")
    if not match:
        raise ValueError("Loop 助手没有返回流程 JSON")
    try:
        spec = json.loads(match.group(0))
    except ValueError as exc:
        raise ValueError(f"Loop 助手返回的流程 JSON 有误：{exc}") from exc
    if not isinstance(spec,dict) or not isinstance(spec.get("stages"),list) or not spec["stages"]:
        raise ValueError("流程草案没有阶段")
    return spec


def compile_spec(spec, key, name, root=None):
    """{relative path: text} for a flow pack built from the draft. Raises ValueError for drafts that can't be built.

    `root` is the writable folder that holds the tasks' delivery folders (see supplier_root); the compiler adds it
    as the flow's workspace and puts every producing stage in it."""
    stages,prompts,sources = [],{},{}
    ids = [str(s.get("id","")) for s in spec["stages"] if isinstance(s,dict)]
    if len(ids)!=len(spec["stages"]):
        raise ValueError("流程草案里有不是对象的阶段")
    for n,s in enumerate(spec["stages"]):
        sid,kind = str(s.get("id","")),s.get("kind")
        if kind not in KINDS:
            raise ValueError(f"{sid}：阶段类型只能是 {'、'.join(KINDS)}")
        stage = {"id":sid,"name":str(s.get("name") or sid)}
        routes = {}
        following = ids[n+1] if n+1<len(ids) else None
        if s.get("pass") or following and kind!="terminal":
            routes["PASS"] = str(s.get("pass") or following)     # unstated: the next stage in the list
        if s.get("rework"):
            routes["REWORK"] = str(s["rework"])
        if kind=="agent":
            role = s.get("role") if s.get("role") in ROLES else "produce"
            stage.update(kind="agent",required_capabilities=[role],prompt_file=f"prompts/{sid}.md")
            prompts[f"prompts/{sid}.md"] = str(s.get("prompt") or "").strip()+"\n"
            routes["NEED_HUMAN"] = "__HUMAN__"
        elif kind=="check":
            stage.update(kind="script",required_capabilities=["verify"],script="scripts/deliverables_check.py")
            if routes.get("REWORK"):
                sources[sid] = routes["REWORK"]
        elif kind=="human_gate":
            stage.update(kind="human_gate",question=str(s.get("question") or "").strip())
        else:
            stage["kind"] = "terminal"
            routes = {}
        if kind!="terminal":
            stage["transitions"] = routes
        if s.get("max_reworks") is not None and kind!="terminal":
            try:
                stage["max_reworks"] = max(0,int(s["max_reworks"]))
            except (TypeError,ValueError):
                raise ValueError(f"{sid}：返修上限需要是整数") from None
        stage["ui"] = {"x":60+220*n,"y":120}
        stages.append(stage)
    flow = {"schema_version":1,"id":key,"name":name,"entry":ids[0],
            "description":str(spec.get("why") or "由 Loop 助手按任务书设计").strip(),
            "capabilities":{"produce":"制作交付","review":"复核把关","verify":"零额度基础核验"},
            "defaults":{"timeout_sec":1800,"rework_cap":3},"stages":stages}
    flow,_ = delivery_access.apply(flow,root)
    files = {"workflow.yaml":"# 由 Loop 助手按任务书设计，已通过格式与逻辑核验。\n"
                             +yaml.safe_dump(flow,allow_unicode=True,sort_keys=False),**prompts}
    if any(s["kind"]=="script" for s in stages):
        files["scripts/deliverables_check.py"] = (PARTS/"deliverables_check.py").read_text("utf-8")
        files["scripts/check_sources.json"] = json.dumps(sources,ensure_ascii=False,indent=1)
    return files


def write(folder, files):
    folder = Path(folder)
    for rel,text in files.items():
        path = folder/rel
        path.parent.mkdir(parents=True,exist_ok=True)
        path.write_text(text,"utf-8")


def verify(folder, db=None, items=()):
    """(flow, issues) for a pack on disk; format errors come back as a single error issue. `items`: the task IDs."""
    folder = Path(folder)
    try:
        flow = validate((folder/"workflow.yaml").read_text("utf-8"),folder)
    except ValueError as exc:
        return None,[flow_check.issue("error","format",None,f"格式不对：{exc}")]
    return flow,flow_check.check(flow,folder,db,items)


def task_deliveries(db, pid, plan):
    """Delivery folders of the split tasks, and of the group's items when the plan has none."""
    found = [t.get("metadata",{}).get("delivery") for t in (plan or []) if isinstance(t,dict) and isinstance(t.get("metadata"),dict)]
    return [d for d in found if d] or delivery_access.item_deliveries(db,pid)


def supplier_root(db, pid, plan, reference=None):
    """The writable folder for the designed flow: the group's own or the reference flow's writable workspace when it
    holds every delivery folder, else the folders' common parent."""
    from . import flows
    candidates = []
    try:
        candidates += list(delivery_access.write_roots(flows.project_flow(db,pid)).values())
    except ValueError:
        pass
    candidates += list(delivery_access.write_roots(reference or {}).values())
    return delivery_access.derive_root(task_deliveries(db,pid,plan),candidates)


def design(home, db, pid, raw, plan, ask, progress=lambda text:None):
    """Draft → compile → verify, with up to ATTEMPTS rounds. `ask(question)` returns the assistant's text.
    Returns {"folder","flow","issues","cost","spec","attempts"}; raises ValueError when no round passes."""
    from . import flows
    match = flow_match.suggest(db,pid,raw,plan)
    reference = None
    if match["ranked"]:
        best = match["ranked"][0]
        source = best["source"]
        if source[0]=="template":
            from .projects import templates
            folder = next(t["folder"] for t in templates() if t["key"]==source[1])
            reference = yaml.safe_load((folder/"workflow.yaml").read_text("utf-8-sig"))
        else:
            reference = flows.project_flow(db,source[1])
    group = db.execute("SELECT name FROM projects WHERE id=?",(pid,)).fetchone()
    root = supplier_root(db,pid,plan,reference)
    spec,problems = None,None
    for attempt in range(1,ATTEMPTS+1):
        progress(f"第 {attempt} 轮：请 Loop 助手编排流程…")
        spec = parse_spec(ask(request(raw,plan,reference,problems,spec)))
        folder = Path(home)/"designs"/uuid.uuid4().hex[:12]
        try:
            files = compile_spec(spec,"design_"+folder.name,str(spec.get("name") or "按任务书设计的流程"),root)
        except ValueError as exc:
            problems = [str(exc)]
            continue
        write(folder,files)
        progress(f"第 {attempt} 轮：核验死循环、假逻辑和效率…")
        flow,issues = verify(folder,db,[t["id"] for t in plan or [] if isinstance(t,dict) and t.get("id")])
        bad = flow_check.errors(issues)
        if not bad:
            return {"folder":str(folder),"flow":flow,"issues":issues,"cost":flow_check.summary(flow),"spec":spec,
                    "attempts":attempt,"group":group["name"] if group else ""}
        problems = [i["message"]+(f"（{i['fix']}）" if i["fix"] else "") for i in bad]
        shutil.rmtree(folder,ignore_errors=True)
    raise ValueError(f"Loop 助手设计了 {ATTEMPTS} 轮仍没通过核验：\n"+"\n".join("- "+p for p in problems or []))

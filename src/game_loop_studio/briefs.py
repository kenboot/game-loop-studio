"""任务书：外部输入 → 解析 → 校准 → 拆解 →（可选 AI 规划）→ 人工确认 → 才生成工作项。

Nothing here creates work items until confirm(). Parsing is tolerant: alias keys, plain text lists, CSV and
fenced JSON are accepted, and every repair is recorded as an issue so the operator sees what was changed."""
import csv
import io
import json
import os
import re
import shutil
import time
import uuid
from contextlib import closing
from datetime import date
from pathlib import Path

import yaml

from . import boundary, library, studio, work_order
from .flows import project_flow
from .item_import import import_items
from .store import connect, event, reopen_archived, transaction
from .delivery_gate import external_delivery
from .workflow import encode,entry,stages

ALIASES = {
    "id": ("id","key","code","task_id","external_id","编号"),
    "title": ("title","name","task","标题","名称"),
    "instruction": ("instruction","description","desc","goal","details","prompt","说明","需求","内容"),
    "acceptance": ("acceptance","acceptance_criteria","criteria","done_when","验收","验收标准"),
    "depends_on": ("depends_on","deps","dependencies","after","blocked_by","前置","依赖"),
    "group": ("group","category","epic","分组","模块"),
    "priority": ("priority","prio","优先级"),
    "stage": ("stage","start_stage","起始阶段"),
    "metadata": ("metadata","meta","data","资料"),
    "subtasks": ("subtasks","children","steps","子任务"),
    "parallel": ("parallel","并行"),
    "inherit_dependencies": ("inherit_dependencies",),
    "question": ("question","ask","待确认"),
}
# Work-item fields the workbench reads from metadata; written beside the task (the planner's format asks for
# executor there), they move into metadata without an "unrecognized field" note.
METADATA_FIELDS = ("executor","execution_owner","outputs","delivery","input","source_task","split_basis")
# Answers a person gave before the start, kept on an item when a later brief updates it.
CONFIRMED_FIELDS = ("prestart_answers","batch_answers")
TASK_LISTS = ("tasks","items","work_items","任务")
DONE_WORDS = {"DONE","done","完成","整项完成"}
LONG_INSTRUCTION = 1200
SUFFIXES = (".json",".md",".markdown",".txt",".yaml",".yml",".csv")
FILE_FILTER = "任务书 (*.md *.markdown *.txt *.json *.yaml *.yml *.csv);;所有文件 (*)"
MAX_FILE = 4*1024*1024


def read_file(path):
    """Text of a brief file in whatever encoding a Chinese Windows editor saved it (UTF-8, UTF-16, GBK)."""
    path = Path(path)
    if path.suffix.lower() in (".docx",".doc",".pdf",".xlsx",".pptx"):
        raise ValueError(f"{path.name} 是 Office/PDF 文件，不能直接读取。请另存为 .md 或 .txt，或复制全文到「新建任务书」里粘贴")
    data = path.read_bytes()
    if len(data)>MAX_FILE:
        raise ValueError(f"{path.name} 超过 4 MB，太大了。请拆成几份任务书分别导入")
    if data.startswith((b"\xff\xfe",b"\xfe\xff")):
        return data.decode("utf-16")
    for encoding in ("utf-8-sig","gb18030"):
        try:
            return data.decode(encoding)
        except UnicodeDecodeError:
            continue
    raise ValueError(f"{path.name} 不是可识别的文本编码。请用记事本或编辑器另存为 UTF-8 后再导入")
UNCHANGED = object()


def issue(level, message, task=""):
    return {"level":level,"task":task,"message":message}


# ---------- parsing ----------

def strip_fences(text):
    text = text.strip().lstrip("﻿")
    match = re.search(r"```(?:json|ya?ml|csv)\s*\n(.*?)```",text,re.S|re.I)
    if not match:
        match = re.fullmatch(r"```\s*\n(.*?)```",text,re.S)
    return match[1].strip() if match else text


def source_format(text, filename=""):
    body = strip_fences(text or "")
    suffix = Path(filename).suffix.lower()
    if suffix==".text":
        return "text"
    if suffix in (".yaml",".yml"):
        return "yaml"
    if suffix==".csv":
        return "csv"
    if body.startswith(("{","[")) or suffix==".json":
        return "json"
    try:
        first = next(csv.reader(io.StringIO(body)),[])
    except csv.Error:
        first = []
    if (len(first)>1 or "\n" in body) and any(k in (*ALIASES["title"],*ALIASES["instruction"]) for k in first):
        return "csv"
    keys = (*TASK_LISTS,*ALIASES["id"],*ALIASES["title"],*ALIASES["instruction"])
    if re.search(r"(?m)^\s*(?:-\s+)?(?:"+"|".join(map(re.escape,keys))+r"):[ \t]*(?:\s|$)",body):
        return "yaml"
    return "text"


def parse_source(text, filename=""):
    """Return (document, issues). The document always has a 'tasks' list."""
    issues = []
    fmt = source_format(text,filename)
    body = strip_fences(text or "")
    data = None
    if fmt=="csv":
        try:
            reader = csv.DictReader(io.StringIO(body),strict=True)
            data = list(reader)
            if any(None in row for row in data):
                issues.append(issue("error","CSV 数据列多于表头，请检查逗号或引号"))
                data = []
        except csv.Error as exc:
            return {"tasks":[]},[issue("error",f"CSV 无法解析：{exc}")]
    elif fmt=="json":
        try:
            data = json.loads(body)
        except json.JSONDecodeError as exc:
            return {"tasks":[]},[issue("error",f"JSON 第 {exc.lineno} 行第 {exc.colno} 列有误")]
        except (RecursionError,ValueError):
            return {"tasks":[]},[issue("error","JSON 嵌套过深或数字超出可读取的范围")]
    elif fmt=="yaml":
        try:
            data = yaml.safe_load(body)
        except (yaml.YAMLError,ValueError,OverflowError,RecursionError,TypeError) as exc:
            return {"tasks":[]},[issue("error","YAML 无法解析："+str(exc).splitlines()[0])]
        try:
            # PyYAML infers dates and non-string keys. Work-item metadata is JSON.
            data = json.loads(json.dumps(data,default=lambda v: v.isoformat() if isinstance(v,date) else str(v)))
        except (ValueError,TypeError,RecursionError):
            return {"tasks":[]},[issue("error","YAML 含有循环引用或不支持的字段类型")]
    if fmt=="text":
        return text_document(body),issues
    if isinstance(data,list):
        return {"tasks":data},issues
    if isinstance(data,dict):
        key = next((k for k in TASK_LISTS if k in data),None)
        if key:
            doc = {k:v for k,v in data.items() if k!=key}
            doc["tasks"] = data[key] if isinstance(data[key],list) else [data[key]]
            return doc,issues
        if pick(data,"title") or pick(data,"instruction"):
            issues.append(issue("info","收到单个任务，已作为一项处理"))
            return {"tasks":[data]},issues
    issues.append(issue("error","无法识别任务书结构，需要 tasks 数组或任务列表"))
    return {"tasks":[]},issues


def text_document(body):
    """Markdown or plain text: headings and bullets become tasks, indented bullets become subtasks."""
    title, goal, tasks = "", [], []
    stack = []
    for raw in body.splitlines():
        if not raw.strip():
            continue
        line = raw.rstrip()
        heading = re.match(r"^(#{1,6})\s+(.+)$",line)
        bullet = re.match(r"^(\s*)(?:[-*+]|\d+[.)、])\s+(.+)$",line)
        if heading and len(heading[1])==1 and not title:
            title = heading[2].strip()
        elif heading:
            task = {"title":heading[2].strip(),"subtasks":[]}
            tasks.append(task)
            stack = [(-1,task)]
        elif bullet:
            depth = len(bullet[1].expandtabs(4))
            task = {"title":bullet[2].strip(),"subtasks":[]}
            while stack and stack[-1][0]>=depth:
                stack.pop()
            (stack[-1][1]["subtasks"] if stack else tasks).append(task)
            stack.append((depth,task))
        elif stack:
            node = stack[-1][1]
            node["instruction"] = (node.get("instruction","")+"\n"+line.strip()).strip()
        else:
            goal.append(line.strip())
    if not tasks and (title or goal):
        instruction = "\n".join(goal) or title
        tasks.append({"title":title or goal[0][:48],"instruction":instruction})
        goal = []
    return {"title":title,"goal":"\n".join(goal),"tasks":tasks}


def pick(row, field):
    for key in ALIASES[field]:
        if key in row and row[key] not in (None,""):
            return row[key]
    return None


# ---------- calibration and decomposition ----------

def dependency_entries(value, milestones):
    if isinstance(value,str):
        value = [v for v in re.split(r"[,，、\s]+",value) if v]
    if isinstance(value,dict):
        return [value]
    # A flat [task, milestone] is one pair, not two task IDs.
    if (isinstance(value,list) and len(value)==2 and all(isinstance(v,str) for v in value)
            and value[1] in milestones):
        return [value]
    return value


def _build_leaf_row(raw, tid, title, instruction, group, own_deps, parent_deps, previous, sequential,
                    base_metadata, inherited, defaults, doc, needs_criteria, resolve_stage, issues):
    acceptance = pick(raw, "acceptance") or []
    if isinstance(acceptance, str):
        acceptance = [a.strip() for a in re.split(r"[\n；;]", acceptance) if a.strip()]
    metadata = pick(raw, "metadata")
    if metadata is not None and not isinstance(metadata, dict):
        issues.append(issue("warn", "metadata 不是对象，已放入 metadata.value", tid))
        metadata = {"value": metadata}
    metadata = {**base_metadata, **(inherited or {}), **(metadata or {})}
    extras = {k: v for k, v in raw.items() if not any(k in names for names in ALIASES.values())}
    if extras:
        metadata.update({k: v for k, v in extras.items() if k not in metadata})
        unknown = [k for k in extras if k not in METADATA_FIELDS]
        if unknown:
            issues.append(issue("info", "未识别字段已存入 metadata：" + "、".join(unknown), tid))
    if instruction:
        metadata.setdefault("instruction", instruction)
    if acceptance:
        metadata.setdefault("acceptance", acceptance)
    if doc.get("goal"):
        metadata.setdefault("brief_goal", doc["goal"])
    priority = pick(raw, "priority")
    if priority is None:
        priority = defaults.get("priority", 100)
    if type(priority) is not int:
        try:
            priority = int(str(priority).strip())
        except ValueError:
            issues.append(issue("warn", f"优先级「{priority}」不是整数，改为 100", tid))
            priority = 100
    if not -2147483647 <= priority <= 2147483647:
        issues.append(issue("error", "优先级超出 32 位整数范围", tid))
    effective_deps = own_deps
    if raw.get("inherit_dependencies") is not False:
        effective_deps = list(parent_deps) + own_deps + ([[previous, "DONE"]] if sequential and previous else [])
    row = {
        "id": tid, "title": title, "group": str(pick(raw, "group") or group or defaults.get("group") or ""),
        "priority": priority, "metadata": metadata, "depends_on": effective_deps,
    }
    if pick(raw, "stage"):
        row["stage"] = resolve_stage(str(pick(raw, "stage")), tid, "stage")
    if isinstance(pick(raw, "question"), str):
        row["question"] = pick(raw, "question")
    if not metadata.get("acceptance") and needs_criteria:
        issues.append(issue(
            "error", "缺少验收标准：这个流程有复核阶段，复核要按验收标准判断。"
            "点「AI 重新规划」让工人补上，或编辑任务书写明 acceptance", tid,
        ))
    elif not metadata.get("instruction") and not metadata.get("acceptance"):
        issues.append(issue("warn", "缺少说明与验收标准，工人只能凭标题判断", tid))
    if len(metadata.get("instruction", "") if isinstance(metadata.get("instruction"), str) else "") > LONG_INSTRUCTION:
        issues.append(issue("warn", "说明较长，建议拆成子任务或使用 AI 规划", tid))
    return row


def _validate_calibrated_rows(db, pid, flow, rows, containers, known, bid, issues):
    if not rows:
        issues.append(issue("error", "任务书没有可执行的任务。可补充任务清单，或使用「AI 规划拆解」"))
    batch = {r["id"] for r in rows}
    for row in rows:
        resolved = []
        for other, milestone in row["depends_on"]:
            for target in containers.get(other, [other]):
                if target == row["id"]:
                    issues.append(issue("error", "任务不能依赖自身", target))
                elif target not in batch and target not in known:
                    issues.append(issue("error", f"前置任务 {target} 不在本任务书或本任务组中", row["id"]))
                if [target, milestone] not in resolved:
                    resolved.append([target, milestone])
        row["depends_on"] = resolved
        if row["id"] in known:
            issues.append(issue("info", "本任务组已有同编号任务，将更新资料，保留其阶段与历史", row["id"]))
    issues += [issue("error", message, tid) for tid, message in duplicates(db, pid, flow, rows)]
    dependents = {}
    for row in rows:
        for parent, _ in row["depends_on"]:
            dependents.setdefault(parent, set()).add(row["id"])
    gates = any(s["kind"] == "human_gate" for s in flow["stages"])
    for row in rows:
        # A sample the rest waits on, split where the source says the project side confirms it first: the item
        # stops for that confirmation even when the flow has no sign-off stage (delivery_gate.awaiting_confirmation).
        basis = str(row["metadata"].get("split_basis") or "")
        if row["id"] in dependents and not row["metadata"].get("confirm") and boundary.REVIEW_ROLE.search(basis):
            row["metadata"] = {**row["metadata"], "confirm": basis}
            issues.append(issue(
                "info", f"本项完成前先由项目方确认（原文「{basis[:60]}」），确认后 "
                + "、".join(sorted(dependents[row["id"]])) + " 才开工"
                + ("" if gates else "。本组流程没有人工签收阶段，工作台会在本项最后一步停下，在「需你决定」等你确认"),
                row["id"],
            ))
    for row in rows:
        if row["id"] in dependents and external_delivery(flow, row["metadata"]):
            issues.append(issue(
                "warn", f"本项会跳过全部制作与核验，{len(dependents[row['id']])} 项依赖它。"
                "如需工人产出，请调整执行阶段；外部交付可在 metadata.outputs 指定要等的文件。", row["id"],
            ))
    external_graph = {}
    for dep in db.execute(
        """SELECT a.external_id,b.external_id FROM dependencies d
           JOIN work_items a ON a.id=d.item JOIN work_items b ON b.id=d.prerequisite
           WHERE a.project=?""",
        (pid,),
    ):
        external_graph.setdefault(dep[0], []).append(dep[1])
    cycle = find_cycle(rows, external_graph)
    if cycle:
        issues.append(issue("error", "依赖形成循环：" + " → ".join(cycle)))
    if work_order.typed(flow):
        # A typed template states what every task needs: fill it from the task, the studio profile or the default,
        # and say now what is still missing, instead of a worker stopping halfway to ask.
        profile = studio.load(db)
        for row in rows:
            row["metadata"], problems = work_order.resolve(flow, row["metadata"], profile)
            issues += [issue("error", message, row["id"]) for *_, message in problems]
        issues += [issue("error", message) for message in library.slot_problems(db, flow, bid)]
    # Who does what is the task group's boundary, decided once: project-side work never enters the flow, and no
    # worker is asked to verify what this group cannot produce.
    rows, more, _ = boundary.apply(db, pid, flow, rows, issue)
    issues += more
    if work_order.criteria_classes(flow):
        # Criteria come before the work: every class the template asks for, the checkable ones from the fields.
        # Judged after the boundary, which may have moved some criteria to "after delivery".
        for row in rows:
            row["metadata"], uncovered = work_order.cover(flow, row["metadata"])
            issues += [issue("error", message, row["id"]) for *_, message in uncovered]
    return rows, issues


def calibrate(db, pid, doc, *, bid=None, previous_ids=None, generated=None):
    """Turn a parsed document into import rows plus issues. Never raises for content problems."""
    flow = project_flow(db,pid)
    from .acceptance_gate import required as criteria_required
    needs_criteria = criteria_required(flow)     # a review stage judges against acceptance criteria: no criteria, no entry
    by_id = stages(flow)
    by_name = {s["name"]:s["id"] for s in flow["stages"]}
    milestones = DONE_WORDS|by_id.keys()|by_name.keys()
    first = entry(flow)
    issues = []
    defaults = doc.get("defaults") if isinstance(doc.get("defaults"),dict) else {}
    base_metadata = defaults.get("metadata",{})
    if not isinstance(base_metadata,dict):
        issues.append(issue("warn","defaults.metadata 需要是对象，已忽略这项默认值"))
        base_metadata = {}
    prefix = str(doc.get("id_prefix") or "T")
    known = {r[0] for r in db.execute("SELECT external_id FROM work_items WHERE project=?",(pid,))}
    reserved = set()
    for draft in db.execute("""SELECT plan,generated_ids FROM briefs WHERE project=? AND id IS NOT ?
                               AND status IN ('DRAFT','PLANNING')""",(pid,bid)):
        reserved.update(r["id"] for r in json.loads(draft["plan"]))
        reserved.update(json.loads(draft["generated_ids"]).values())
    def named_ids(items):
        for raw in items:
            if isinstance(raw,dict):
                if pick(raw,"id") is not None:
                    yield str(pick(raw,"id")).strip()
                children = pick(raw,"subtasks")
                if isinstance(children,list):
                    yield from named_ids(children)
    explicit = set(named_ids(doc.get("tasks") or []))
    occupied = known | explicit
    used, rows, containers = set(), [], {}
    counter = 0
    next_number = {}
    previous_ids = previous_ids or {}
    generated = {} if generated is None else generated

    def allocate(path, stem, start, digits):
        prior = previous_ids.get(path,"")
        if prior.startswith(stem) and prior[len(stem):].isdigit() and prior not in occupied:
            tid = prior
        else:
            number = max(start,next_number.get(stem,1))
            tid = stem+str(number).zfill(digits)
            while tid in occupied or tid in reserved:
                number += 1
                tid = stem+str(number).zfill(digits)
            next_number[stem] = number+1
        generated[path] = tid
        occupied.add(tid)
        return tid

    def stage_id(value, tid, purpose):
        if value in by_id:
            return value
        if value in by_name:
            return by_name[value]
        issues.append(issue("warn" if purpose=="stage" else "error",
                            f"{'起始阶段' if purpose=='stage' else '依赖里程碑'}「{value}」不存在"
                            +("，改为入口阶段" if purpose=="stage" else ""),tid))
        return first if purpose=="stage" else value

    def deps_of(value, tid):
        result = []
        if value in (None,""):
            return result
        value = dependency_entries(value,milestones)
        if not isinstance(value,list):
            issues.append(issue("error","depends_on 格式无法识别",tid))
            return result
        for dep in value:
            if isinstance(dep,str):
                result.append([dep,"DONE"])
            elif isinstance(dep,dict) and (dep.get("id") or dep.get("task")):
                result.append([str(dep.get("id") or dep.get("task")),str(dep.get("stage") or dep.get("milestone") or "DONE")])
            elif isinstance(dep,(list,tuple)) and len(dep) in (1,2) and all(isinstance(x,str) for x in dep):
                result.append([dep[0],dep[1] if len(dep)==2 else "DONE"])
            else:
                issues.append(issue("error",f"无法识别的依赖：{dep!r}",tid))
        for dep in result:
            if dep[1] in DONE_WORDS:
                dep[1] = "DONE"
            else:
                dep[1] = stage_id(dep[1],tid,"milestone")
        return [d for d in result if d[1]]

    def walk(items, parent=None, group=None, parent_deps=(), sequential=True, inherited=None, location=""):
        nonlocal counter
        produced = []
        previous = None
        for index,raw in enumerate(items,1):
            if isinstance(raw,str):
                raw = {"title":raw}
            if not isinstance(raw,dict):
                issues.append(issue("error",f"任务需要是对象或文字，收到 {type(raw).__name__}"))
                continue
            counter += 1
            path = f"{location}/{index}"
            given = pick(raw,"id")
            tid = "" if given is None else str(given).strip()
            if not tid:
                tid = allocate(path,parent+"-" if parent else prefix,index if parent else counter,1 if parent else 2)
                issues.append(issue("info","未提供编号，已生成",tid))
            elif tid in used:
                new = allocate(path,tid+"-",2,1)
                issues.append(issue("warn",f"任务书内编号 {tid} 重复，改为 {new}",new))
                tid = new
            used.add(tid)
            instruction = pick(raw,"instruction")
            instruction = instruction.strip() if isinstance(instruction,str) else encode(instruction) if instruction else ""
            title = pick(raw,"title")
            if not isinstance(title,str) or not title.strip():
                if instruction:
                    title = instruction.strip().splitlines()[0][:40]
                    issues.append(issue("warn","缺少标题，已取说明首句",tid))
                else:
                    issues.append(issue("error","缺少标题和说明",tid))
                    continue
            title = title.strip()
            own_deps = deps_of(pick(raw,"depends_on"),tid)
            children = pick(raw,"subtasks")
            if isinstance(children,list) and children:
                parallel = bool(pick(raw,"parallel"))
                carried = list(parent_deps)+own_deps+([[previous,"DONE"]] if sequential and previous else [])
                shared = {**(inherited or {}),**(pick(raw,"metadata") if isinstance(pick(raw,"metadata"),dict) else {})}
                leaves = walk(children,tid,pick(raw,"group") or title,carried,not parallel,shared,path)
                containers[tid] = leaves
                issues.append(issue("info",f"已拆解为 {len(leaves)} 个子任务"+("（并行）" if parallel else "（依次进行）"),tid))
                produced.append(tid)
                previous = tid
                continue
            rows.append(_build_leaf_row(
                raw, tid, title, instruction, group, own_deps, parent_deps, previous, sequential,
                base_metadata, inherited, defaults, doc, needs_criteria, stage_id, issues,
            ))
            produced.append(tid)
            previous = tid
        # A container stands for all of its leaves.
        leaves = []
        for tid in produced:
            leaves.extend(containers.get(tid,[tid]))
        return leaves

    tasks = doc.get("tasks") or []
    # Top-level tasks are independent unless they say otherwise; subtasks run in order unless parallel.
    walk(tasks,sequential=bool(doc.get("sequential")))
    return _validate_calibrated_rows(db, pid, flow, rows, containers, known, bid, issues)


def find_cycle(rows, existing=None):
    graph = dict(existing or {})
    graph.update({r["id"]:[d[0] for d in r["depends_on"]] for r in rows})
    state = {}
    def visit(node, trail):
        state[node] = 1
        for nxt in graph.get(node,[]):
            if state.get(nxt)==1:
                return trail[trail.index(nxt):]+[nxt] if nxt in trail else [node,nxt]
            if nxt in graph and not state.get(nxt):
                found = visit(nxt,trail+[nxt])
                if found:
                    return found
        state[node] = 2
        return None
    for node in graph:
        if not state.get(node):
            found = visit(node,[node])
            if found:
                return found
    return None


def duplicates(db, pid, flow, rows):
    """[(task id, why)] for new tasks that repeat a work item the group already has: same delivery folder and the same
    files to deliver. Importing the same brief twice under new IDs made four items redo, overwrite and fight over
    finished work, so it stops here, before confirming. Items a person removed from the batch don't count."""
    from .workflow import absolute_delivery

    def folder(metadata):
        try:
            value = absolute_delivery(flow,metadata).get("delivery")
        except ValueError:
            return None
        return os.path.normcase(str(Path(value.strip()).resolve())) if isinstance(value,str) and value.strip() else None

    def files(metadata):
        outputs = metadata.get("outputs")
        return {str(o).replace("\\","/").strip("/").casefold() for o in outputs if isinstance(o,str)} if isinstance(outputs,list) else set()

    existing = {}
    for item in db.execute("SELECT external_id,title,metadata FROM work_items WHERE project=?",(pid,)):
        metadata = json.loads(item["metadata"] or "{}")
        place = folder(metadata)
        if place and not metadata.get("removed"):
            existing.setdefault(place,[]).append((item["external_id"],item["title"],files(metadata)))
    found = []
    for row in rows:
        place = folder(row["metadata"])
        mine = files(row["metadata"])
        for tid,title,theirs in existing.get(place,[]) if place else []:
            if tid==row["id"]:
                continue                       # the same ID updates that item (see review_base)
            shared = sorted(mine & theirs)
            if shared or not (mine or theirs):
                what = "、".join(shared[:4])+(" 等" if len(shared)>4 else "") if shared else "同一交付目录"
                found.append((row["id"],f"与本组已有的 {tid}「{title}」写同一个交付目录、交同样的文件（{what}），很可能是同一件事。"
                              f"是同一件事就把本项编号改成 {tid}（会更新它，保留它的进度），或从本任务书删掉；"
                              "确实是另一件事，请改用自己的交付目录或文件名"))
                break
    return found


def has_errors(issues):
    return any(i["level"]=="error" for i in issues)


# ---------- records ----------

def analyse(db, pid, raw, filename="", **allocation):
    doc,issues = parse_source(raw,filename)
    try:
        rows,more = calibrate(db,pid,doc,**allocation)
    except RecursionError:
        rows,more = [],[issue("error","子任务或依赖层级过深，请分成较小的任务清单")]
    title = str(doc.get("title") or (rows[0]["title"]+(f" 等 {len(rows)} 项" if len(rows)>1 else "") if rows else "未命名任务书"))
    return doc,rows,issues+more,title


def create(db, pid, raw, source="", filename="", origin="manual", request=None):
    with transaction(db):
        generated = {}
        doc,rows,issues,title = analyse(db,pid,raw,filename,generated=generated)
        now = time.time()
        bid = db.execute("""SELECT max(coalesce((SELECT max(id) FROM briefs),0),cast(value AS INTEGER))+1
                            FROM settings WHERE key='last_brief_id'""").fetchone()[0]
        db.execute("""INSERT INTO briefs(id,project,status,title,source,origin,request,raw,plan,issues,
              created,updated,source_format,generated_ids,review_base) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
              (bid,pid,"DRAFT",title,str(doc.get("source") or source),origin,raw if request is None else request,
               raw,encode(rows),encode(issues),now,now,source_format(raw,filename),encode(generated),
               encode(review_base(db,pid,rows))))
        db.execute("UPDATE settings SET value=? WHERE key='last_brief_id'",(str(bid),))
        event(db,"BRIEF",f"收到任务书「{title}」：{len(rows)} 项{summary(issues)}，待确认",pid)
        reopen_archived(db,pid,f"收到任务书「{title}」，已取消归档")
    return bid


def summary(issues):
    errors = sum(i["level"]=="error" for i in issues)
    warns = sum(i["level"]=="warn" for i in issues)
    return (f"，{errors} 个错误" if errors else "")+(f"，{warns} 条提醒" if warns else "")


def load(db, bid):
    row = db.execute("SELECT * FROM briefs WHERE id=?",(bid,)).fetchone()
    if not row:
        raise ValueError("任务书不存在")
    return row


def review_base(db, pid, rows):
    """Snapshot exactly the work-item fields import_items replaces for existing IDs."""
    result = {}
    wanted = {r["id"] for r in rows}
    for r in db.execute("SELECT external_id,title,group_name,priority,metadata FROM work_items WHERE project=?",(pid,)):
        if r["external_id"] in wanted:
            result[r["external_id"]] = dict(title=r["title"],group=r["group_name"],priority=r["priority"],
                                             metadata=json.loads(r["metadata"]),depends_on=[])
    if result:
        deps = db.execute("""SELECT a.external_id,b.external_id,d.milestone FROM dependencies d
                 JOIN work_items a ON a.id=d.item JOIN work_items b ON b.id=d.prerequisite
                 WHERE a.project=? ORDER BY b.external_id,d.milestone""",(pid,))
        for key,other,stage in deps:
            if key in result:
                result[key]["depends_on"].append([other,stage])
    return result


def draft_format(row):
    if row["source_format"]:
        return row["source_format"]
    kind,_,filename = row["origin"].partition(":")
    if kind in ("inbox","file"):
        return source_format(row["raw"],filename)
    fmt = source_format(row["raw"])
    # Older CLI submissions kept neither the filename nor the format. YAML flow
    # notation looks like JSON, and YAML permits arbitrary keys before tasks.
    if fmt in ("json","text") and json.loads(row["plan"]):
        if fmt=="json" and not has_errors(parse_source(row["raw"],"legacy.json")[1]):
            return fmt
        yaml_doc,yaml_issues = parse_source(row["raw"],"legacy.yaml")
        if not has_errors(yaml_issues) and any(isinstance(task,dict) for task in yaml_doc["tasks"]):
            return "yaml"
    return fmt


def refresh(db, bid):
    """Recompute a draft's preview after something it depends on changed (input files, the studio profile)."""
    with transaction(db):
        row = load(db,bid)
        if row["status"]=="DRAFT":
            write_preview(db,row,row["raw"],draft_format(row),row["note"])
    return load(db,bid)


def preview(db, bid):
    """Upgrade drafts saved before format and ID reservations were recorded."""
    row = load(db,bid)
    if row["status"]=="DRAFT" and row["review_base"] is None:
        with transaction(db):
            row = load(db,bid)
            if row["status"]=="DRAFT" and row["review_base"] is None:
                write_preview(db,row,row["raw"],draft_format(row),row["note"])
                row = load(db,bid)
    return row


def question_bindings(rows, base, generated):
    paths = {tid:path for path,tid in generated.items()}
    return {r["id"]:(("path",paths[r["id"]]) if r["id"] in paths else ("id",r["id"]),
                     r["title"],r["question"])
            for r in rows if r.get("question") and r["id"] not in base}


def stored_answers(row, bindings=None):
    """Read answers for this preview, including legacy {display_id: text} records."""
    if bindings is None:
        bindings = question_bindings(json.loads(row["plan"]),json.loads(row["review_base"] or "{}"),
                                     json.loads(row["generated_ids"]))
    result = {}
    for tid,value in json.loads(row["answers"] or "{}").items():
        if tid not in bindings:
            continue
        if isinstance(value,str):
            result[tid] = value
        elif isinstance(value,dict) and isinstance(value.get("answer"),str):
            identity,title,question = bindings[tid]
            if (value.get("task"),value.get("title"),value.get("question"))==(list(identity),title,question):
                result[tid] = value["answer"]
    return result


def bound_answers(answers, bindings):
    return {tid:{"task":bindings[tid][0],"title":bindings[tid][1],"question":bindings[tid][2],"answer":answer}
            for tid,answer in answers.items() if tid in bindings}


def remap_dependencies(doc, renames, flow):
    """Follow tasks of this brief when their generated IDs change in another group."""
    milestones = DONE_WORDS|{v for s in flow["stages"] for v in (s["id"],s["name"])}
    changes = 0
    for _,items,index,_ in source_nodes(doc["tasks"],{}):
        node = items[index]
        if not isinstance(node,dict):
            continue
        field = next((k for k in ALIASES["depends_on"] if node.get(k) not in (None,"")),None)
        if field is None:
            continue
        entries = dependency_entries(node[field],milestones)
        if not isinstance(entries,list):
            continue
        changed = False
        replaced = []
        for dep in entries:
            if isinstance(dep,str):
                changed |= dep in renames
                dep = [renames.get(dep,dep),"DONE"]
            elif isinstance(dep,list) and len(dep) in (1,2) and all(isinstance(v,str) for v in dep) and dep[0] in renames:
                dep = [renames[dep[0]],*dep[1:]]
                changed = True
            elif isinstance(dep,dict):
                key = "id" if dep.get("id") else "task"
                if str(dep.get(key)) in renames:
                    dep = {**dep,key:renames[str(dep[key])]}
                    changed = True
            replaced.append(dep)
        if changed:
            node[field] = replaced
            changes += 1
    return changes


def write_preview(db, row, raw, fmt, note, *, moving_from=None):
    previous = json.loads(row["generated_ids"])
    generated = {}
    doc,rows,issues,title = analyse(db,row["project"],raw,"brief."+fmt,bid=row["id"],
                                   previous_ids={} if moving_from is not None else previous,generated=generated)
    renames = {previous[path]:tid for path,tid in generated.items() if path in previous and previous[path]!=tid}
    references = 0
    if renames and raw==row["raw"]:
        references = remap_dependencies(doc,renames,project_flow(db,moving_from or row["project"]))
        if references:
            raw,fmt = json.dumps(doc,ensure_ascii=False,indent=2),"json"
            _,rows,issues,title = analyse(db,row["project"],raw,"brief.json",bid=row["id"],previous_ids=generated)
    base = review_base(db,row["project"],rows)
    # Historical answers are keyed by the displayed ID. Before replacing the
    # preview, match its actual task (source path for generated IDs) and question.
    old = question_bindings(json.loads(row["plan"]),json.loads(row["review_base"] or "{}"),previous)
    new = question_bindings(rows,base,generated)
    saved = stored_answers(row,old)
    by_question = {old[tid]:answer for tid,answer in saved.items() if tid in old}
    answers = {tid:by_question[key] for tid,key in new.items() if key in by_question}
    if moving_from is not None:
        leaf_ids = {r["id"] for r in rows}
        changes = [f"{previous[path]} → {tid}" for path,tid in generated.items()
                   if path in previous and previous[path]!=tid and tid in leaf_ids]
        detail = [f"新增 {len(rows)-len(base)} 项，更新 {len(base)} 项"]
        if changes:
            detail.append(f"{len(changes)} 处编号调整："+"、".join(changes[:5])+(" 等" if len(changes)>5 else ""))
        if references:
            detail.append(f"已同步 {references} 项的前置引用")
        if saved:
            detail.append(f"已保留 {len(answers)} 条对应答复")
            if len(answers)<len(saved):
                detail.append(f"{len(saved)-len(answers)} 条旧答复不再适用，请核对开工前问题")
        note = note+"。"+"；".join(detail)+summary(issues)
    db.execute("""UPDATE briefs SET title=?,raw=?,plan=?,issues=?,updated=?,note=?,source_format=?,
                  generated_ids=?,review_base=?,answers=? WHERE id=?""",
               (title,raw,encode(rows),encode(issues),time.time(),note,fmt,encode(generated),encode(base),
                encode(bound_answers(answers,new)),row["id"]))
    return rows,issues,base


def revise(db, bid, raw, note="", *, expected=None):
    with transaction(db):
        row = load(db,bid)
        if row["status"]!="DRAFT" or expected is not None and row["updated"]!=expected:
            raise ValueError("任务书已改变，请查看最新草稿后再编辑")
        fmt = source_format(raw)
        if raw==row["raw"] or fmt=="text" and draft_format(row) in ("yaml","csv"):
            fmt = draft_format(row)
        rows,issues,_ = write_preview(db,row,raw,fmt,note or row["note"])
        event(db,"BRIEF",f"已更新任务书：{len(rows)} 项{summary(issues)}",row["project"])
    return rows,issues


def source_nodes(items, generated, parent=""):
    """Locate source tasks using the same one-based paths as generated_ids."""
    for index,raw in enumerate(items):
        path = f"{parent}/{index+1}"
        explicit = pick(raw,"id") if isinstance(raw,dict) else None
        tid = generated.get(path,str(explicit).strip() if explicit is not None else "")
        yield tid,items,index,path
        children = pick(raw,"subtasks") if isinstance(raw,dict) else None
        if isinstance(children,list):
            yield from source_nodes(children,generated,path)


def edit_task(db, bid, tid, *, stage=UNCHANGED, depends_on=None, expected=None):
    """Set one task's start stage (None = entry stage) and dependencies ([[task id, stage id or DONE], ...]).

    Edit the parsed source, including invalid siblings and unresolved dependencies.
    A leaf can explicitly replace dependencies inherited from a container or sequence."""
    row = preview(db,bid)
    if row["status"]!="DRAFT":
        raise ValueError("只能修改待确认的任务书草稿")
    if expected is not None and row["updated"]!=expected:
        raise ValueError("任务书已改变，请查看最新草稿后再修改")
    rows = json.loads(row["plan"])
    task = next((r for r in rows if r["id"]==tid),None)
    if not task:
        raise ValueError(f"任务书里没有 {tid}")
    fmt = draft_format(row)
    doc,_ = parse_source(row["raw"],"brief."+fmt)
    location = next(((items,index,path) for key,items,index,path in
                     source_nodes(doc["tasks"],json.loads(row["generated_ids"])) if key==tid),None)
    if location is None:
        raise ValueError("这项任务与原文无法对应，请打开「编辑任务书」核对")
    items,index,path = location
    node = items[index]
    if isinstance(node,str):
        node = items[index] = {"title":node}
    note = f"已修改 {tid} 的起始阶段与前置"
    if fmt!="json":
        note += "；原文已转为 JSON，保留任务结构和待修条目"
    if stage is not UNCHANGED and stage!=task.get("stage"):
        for key in ALIASES["stage"]:
            node.pop(key,None)
        if stage:
            node["stage"] = stage
    deps = task["depends_on"] if depends_on is None else [[str(a),str(b)] for a,b in depends_on]
    if sorted(deps)!=sorted(task["depends_on"]):
        if any(i["task"]==tid and i["message"].startswith(("depends_on 格式","无法识别的依赖"))
               for i in json.loads(row["issues"])):
            raise ValueError("这项任务的原始前置含有无法识别的内容，请先在「编辑任务书」中修正")
        for key in ALIASES["depends_on"]:
            node.pop(key,None)
        node["depends_on"] = deps
        if path.count("/")>1 or doc.get("sequential"):
            node["inherit_dependencies"] = False
    return revise(db,bid,json.dumps(doc,ensure_ascii=False,indent=2),note=note,expected=row["updated"])


def restore_prior(db, bid, *, expected=None):
    """Undo the last AI planning run: go back to the draft as it was before."""
    with transaction(db):
        row = load(db,bid)
        if not row["prior_raw"]:
            raise ValueError("没有可以恢复的规划前版本")
        result = revise(db,bid,row["prior_raw"],note="已恢复 AI 规划前的版本",expected=expected)
        db.execute("UPDATE briefs SET prior_raw=NULL WHERE id=?",(bid,))
    return result


def move(db, bid, pid, *, expected=None, answers=None, original_answers=None):
    """Send a draft brief to another task group (e.g. one posted to the wrong group) and recalibrate it there:
    existing IDs, dependencies and start stages are checked against the new group's items and flow."""
    from .store import group_label
    with transaction(db):
        row = load(db,bid)
        if row["status"]!="DRAFT":
            raise ValueError("只能移动待确认的任务书草稿")
        if expected is not None and row["updated"]!=expected:
            raise ValueError("草稿已改变，请核对最新预览后再移动")
        if answers is not None:
            save_answers(db,bid,answers,expected=expected,original=original_answers)
            row = load(db,bid)
        target = db.execute("SELECT name,umbrella FROM projects WHERE id=?",(pid,)).fetchone()
        if not target:
            raise ValueError("目标任务组不存在")
        if row["project"]==pid:
            return json.loads(row["plan"]),json.loads(row["issues"])
        old = row["project"]
        source = db.execute("SELECT name FROM projects WHERE id=?",(old,)).fetchone()
        db.execute("UPDATE briefs SET project=? WHERE id=?",(pid,bid))
        row = load(db,bid)
        label = f"{target['umbrella']} / {group_label(target['name'])}（#{pid}）"
        rows,issues,_ = write_preview(db,row,row["raw"],draft_format(row),f"已移到「{label}」",moving_from=old)
        event(db,"BRIEF",f"任务书 {bid}「{row['title']}」已移到任务组「{label}」",old)
        event(db,"BRIEF",f"任务书 {bid}「{row['title']}」从任务组「{source[0] if source else old}」移来："
                         f"{len(rows)} 项{summary(issues)}",pid)
        reopen_archived(db,pid,f"任务书「{row['title']}」移入，已取消归档")
    return rows,issues


def prestart_questions(rows, base):
    """Questions of new tasks, which the operator can answer once in the confirmation instead of later, one by one."""
    return {r["id"]:r["question"] for r in rows if r.get("question") and r["id"] not in base}


def save_answers(db, bid, answers, *, expected=None, original=None):
    """Keep typed answers with the draft without touching its revision token."""
    with transaction(db):
        row = load(db,bid)
        if row["status"]!="DRAFT" or expected is not None and row["updated"]!=expected:
            raise ValueError("草稿已改变，旧窗口的答复不能写入新任务，请核对最新问题")
        bindings = question_bindings(json.loads(row["plan"]),json.loads(row["review_base"] or "{}"),
                                     json.loads(row["generated_ids"]))
        clean = {k:v.strip() for k,v in (answers or {}).items() if isinstance(v,str) and v.strip()}
        if original is not None:
            current = stored_answers(row,bindings)
            for tid in bindings:
                before = original.get(tid,"")
                edited = clean.get(tid,"")
                if edited==before:
                    continue
                if current.get(tid,"") not in (before,edited):
                    raise ValueError(f"其他窗口已把 {tid} 的答复改为「{current.get(tid) or '（空）'}」。"
                                     f"本窗口填写的是「{edited or '（空）'}」，请核对后再保存")
                if edited:
                    current[tid] = edited
                else:
                    current.pop(tid,None)
            clean = current
        db.execute("UPDATE briefs SET answers=? WHERE id=?",(encode(bound_answers(clean,bindings)),bid))
        return {k:v for k,v in clean.items() if k in bindings}


def confirm(db, bid, *, expected=None, answers=None, original_answers=None):
    """Import the reviewed batch atomically, retaining a fresh preview if its meaning has changed."""
    problem = ""
    with transaction(db):
        if answers is not None:
            save_answers(db,bid,answers,expected=expected,original=original_answers)
        row = load(db,bid)
        if row["status"]!="DRAFT":
            raise ValueError("只能确认草稿状态的任务书")
        if expected is not None and row["updated"]!=expected:
            raise ValueError("其他窗口已修改这份草稿，请核对最新预览")
        rows,issues,base = write_preview(db,row,row["raw"],draft_format(row),row["note"])
        if has_errors(issues):
            problem = "任务书仍有错误，请先修正：\n"+"\n".join(
                f"· {i['task']+'：' if i['task'] else ''}{i['message']}" for i in issues if i["level"]=="error")
        elif (rows!=json.loads(row["plan"]) or
              (base!=json.loads(row["review_base"]) if row["review_base"] is not None else bool(base))):
            problem = "任务组或任务书预览已变化。已更新本次导入的预览，请核对后再次确认。"
        else:
            answered = stored_answers(row)
            questions = prestart_questions(rows,base)
            # The same question on several tasks is one question about the whole batch: one answer serves them all,
            # and it becomes a group rule so later stages and later batches do not ask it again.
            same = {}
            for tid,question in questions.items():
                same.setdefault(" ".join(question.split()),[]).append(tid)
            for text,tids in same.items():
                reply = next((answered[t] for t in tids if t in answered),None)
                if reply is None:
                    continue
                answered.update({t:reply for t in tids if t not in answered})
                if len(tids)>1:
                    from .group_policy import add_rule
                    try:
                        add_rule(db,row["project"],f"开工前已确认：{text} —— {reply}",f"任务书 #{bid}")
                    except ValueError:
                        pass
            # A pre-start question is asked once for the whole batch (see PLANNER rule 3), so every task of the batch
            # gets its answer: in one batch only the task carrying "confirm the scope" saw the "yes", and the
            # other three stopped because the requirement sheet said scope must be confirmed before dispatch.
            batch = [{"task":tid,"question":questions[tid],"answer":answered[tid]} for tid in questions if tid in answered]
            earlier = {external:json.loads(metadata or "{}") for external,metadata in db.execute(
                "SELECT external_id,metadata FROM work_items WHERE project=?",(row["project"],))}
            final = []
            for r in rows:
                r = {**r,"metadata":dict(r["metadata"])}
                kept = earlier.get(r["id"],{})
                for key in CONFIRMED_FIELDS:      # an update brief keeps what a person confirmed for this item
                    if key in kept and key not in r["metadata"]:
                        r["metadata"][key] = kept[key]
                if r["id"] in questions and r["id"] in answered:
                    # Answered here, so the task starts without stopping to ask later.
                    r = {k:v for k,v in r.items() if k!="question"}
                    r["metadata"]["prestart_answers"] = [{"question":questions[r["id"]],"answer":answered[r["id"]]}]
                others = [a for a in batch if a["task"]!=r["id"]]
                if others:
                    seen = {(a.get("task"),a.get("question")) for a in r["metadata"].get("batch_answers") or []}
                    r["metadata"]["batch_answers"] = list(r["metadata"].get("batch_answers") or [])+[
                        a for a in others if (a["task"],a["question"]) not in seen]
                final.append(r)
            final = library.prepare(db,project_flow(db,row["project"]),bid,final)
            added = import_items(db,row["project"],final)
            boundary.settle(db,row["project"])
            outside = [i for i in issues if i["level"]=="info" and i["message"].startswith(boundary.CLIENT_WORK)]
            if outside:
                boundary.remember(db,row["project"],[(i["task"],i["message"]) for i in outside])
            # Remember the batch, so its follow-up survey starts when every task of it is done.
            db.execute(f"""INSERT OR IGNORE INTO brief_items SELECT ?,id FROM work_items WHERE project=?
                AND external_id IN ({','.join('?'*len(final))})""",(bid,row["project"],*(r["id"] for r in final)))
            now = time.time()
            db.execute("UPDATE briefs SET status='CONFIRMED',decided=?,updated=? WHERE id=?",(now,now,bid))
            done = sum(k in answered for k in questions)
            message = (f"任务书「{row['title']}」已确认：新增 {added} 项，更新 {len(rows)-added} 项"
                       +(f"，{done} 个开工前问题已答复" if done else "")
                       +(f"，{len(questions)-done} 个问题留到集中处理" if len(questions)>done else ""))
            event(db,"BRIEF",message,row["project"])
    if problem:
        raise ValueError(problem)
    return message


def discard(db, bid, note=""):
    with transaction(db):
        row = load(db,bid)
        if row["status"]!="DRAFT":
            raise ValueError("只能放弃草稿状态的任务书")
        db.execute("UPDATE briefs SET status='DISCARDED',decided=?,updated=?,note=? WHERE id=?",(time.time(),time.time(),note,bid))
        event(db,"BRIEF",f"已放弃任务书「{row['title']}」"+(f"：{note}" if note else ""),row["project"])
    return f"已放弃任务书「{row['title']}」"


def pending(db, pid):
    return db.execute("SELECT * FROM briefs WHERE project=? AND status IN ('DRAFT','PLANNING') ORDER BY id",(pid,)).fetchall()


# ---------- inbox for external agents ----------

def inbox_dir(home, flow_key):
    return Path(home)/"inbox"/flow_key


def scan_inbox(db, home):
    """Each project has data/inbox/<流程 id>/. Files dropped there become draft briefs; none is auto-confirmed."""
    from .store import exclusive
    created = []
    root = Path(home)/"inbox"
    for project in db.execute("SELECT id,flow_key FROM projects").fetchall():
        folder = inbox_dir(home,project["flow_key"])
        folder.mkdir(parents=True,exist_ok=True)
        with exclusive(folder/".receive.lock") as acquired:
            if acquired:
                for path in sorted(p for p in folder.iterdir() if p.is_file() and p.suffix.lower() in SUFFIXES):
                    bid = receive_file(db,project["id"],path)
                    if bid is not None:
                        created.append(bid)
    guide = root/"README.md"
    if root.is_dir() and not guide.exists():
        shutil.copyfile(Path(__file__).with_name("guide")/"04-briefs.md",guide)
    return created


def receive_file(db, pid, path):
    claim = re.fullmatch(r"\.claim-([0-9a-f]{8,32})-(.+)",path.name)
    if claim:
        token,name = claim.groups()
    else:
        token,name = uuid.uuid4().hex,path.name
        claimed = path.with_name(f".claim-{token}-{name}")
        try:
            if time.time()-path.stat().st_mtime<2:
                return None
            path.rename(claimed)
        except OSError:
            return None
        path = claimed
    # Keep the receipt until the file has been archived. A restart after the
    # database commit can finish moving it without creating another draft.
    marker = f"inbox_receipt:{pid}:{token}"
    bid = None
    with transaction(db):
        receipt = db.execute("SELECT value FROM settings WHERE key=?",(marker,)).fetchone()
        if receipt:
            target = receipt["value"]
        else:
            try:
                raw = read_file(path)
            except (OSError,ValueError) as exc:
                event(db,"BRIEF",f"收件箱文件 {name} 无法读取：{exc}",pid)
                target = "rejected"
            else:
                bid = create(db,pid,raw,source=Path(name).stem,filename=name,origin="inbox:"+name)
                target = "received"
            db.execute("INSERT INTO settings(key,value) VALUES(?,?)",(marker,target))
    folder = path.parent/target
    try:
        folder.mkdir(exist_ok=True)
        path.rename(folder/f"{time.strftime('%Y%m%d-%H%M%S')}-{token[:8]}-{name}")
    except OSError:
        return bid  # Retry archiving at the next scan.
    db.execute("DELETE FROM settings WHERE key=?",(marker,))
    return bid


# ---------- AI planning ----------

PLANNER = """你是 Game Loop Studio 的任务规划员。把下面的需求规划并拆解为可以交给流水线逐项执行的任务书。

规划是把需求梳理清楚，不是改写需求。工作台会逐项对照草稿核对你的结果，不符合下面规则的整份退回。

要求：
0. 草稿里已写好 instruction 和 acceptance 的任务是现成工单：
   - 保留它的编号、metadata（delivery、input、signoff 等原样照抄）和 instruction 里的全部要求与输入路径；每条原验收逐字保留，可以追加更具体的条目，不改写、不删除。
   - 只在原文（任务说明或核对结果里的需求单）自己规定了分段交付或检查点时才拆分，例如「先交首样，确认后再做其余」。拆出的子任务编号用「原编号-1」「原编号-2」，每个子任务写 source_task（原编号）和 split_basis（逐字引用原文里规定这个分段的那句话）。原文没规定的分段不要拆：每多一项就多一次评审和签收。
   - 不新增任务，不在原文没有依赖的任务之间加依赖。原文写明的规格、目录结构、文件清单、自检内容要写进对应任务，不要丢。
   只写了需求、没有验收标准的任务，才由你拆成可执行的工单，拆出的每项都写 source_task（原编号）。
1. 每个任务应是一名工人在一个流程里能独立完成、可以验收的单位，写清前后依赖。
2. 每个任务写 id（字母数字短横线，任务组内唯一）、title、instruction（要做什么、输入在哪、产出是什么）、acceptance（可检查的验收标准列表）、depends_on（前置任务 id 列表）。下游要读取首样、规格或定调文件时，在上游工单 metadata.delivery 填已知交付目录、outputs 填约定的相对文件名。outputs 只填原文或需求单写明的文件名和目录（可按原文的命名规则代入具体编号），不要自己起名。
   每个任务写 executor：工作台的工人做的写 "workbench"；项目方自己做的（例如合入游戏工程、在游戏内录制或实机验收）写 "project"。只是由项目方签收、复核或试听工人的成果，或者开工前由项目方补齐输入，仍是 "workbench"：签收由流程的人工签收阶段负责，不另立任务。
3. 只在确实需要人决定的地方写 question；信息不足无法规划时，verdict 返回 NEED_HUMAN，在 feedback 列出需要补充的问题。
   开工前就把条件备齐，让工人做到一半不必回来问人：项目方才知道的信息（授权主体与签署、预算或范围例外、取舍偏好）在整批里只问一次，写在最早用到它的任务上，用同一句话，其他任务依赖它；任务要读的输入写成绝对路径；流程阶段标了「需要字段」的，每个任务的 metadata 都要填上。
4. 本轮只做文本规划。工作台已附当前草稿、流程和输入材料核对结果（含每项输入目录的文件清单和其中文档的原文）。直接根据这些内容拆解，不调用终端、目录检索、外部工具，也不执行制作。核对结果里列出的文件就是已经在的，不要写成「由项目方提供」；只有标明「指定路径不存在」的才写开工前需补齐，并保留原路径。不要另加原文没有的开工条件。仅在缺少的信息会改变拆解时于 feedback 提出具体问题。
5. 把完整任务书 JSON（格式见下）作为字符串放进 notes_for_context，verdict 返回 PASS，summary 用一句话说明拆解思路。

任务书格式：
{"brief_version":1,"title":"本批名称","goal":"总体目标","tasks":[{"id":"","title":"","instruction":"","acceptance":[""],"depends_on":[],"executor":"workbench","source_task":"","split_basis":"","group":"","priority":100,"subtasks":[]}]}
"""


def flow_outline(flow):
    lines = [f"流程「{flow['name']}」的阶段（每个任务都会依次经过这些阶段）："]
    for s in flow["stages"]:
        needs = "　需要字段："+"、".join("metadata."+k for k in s["requires"]) if s.get("requires") else ""
        lines.append(f"- {s['id']} · {s['name']} · {s['kind']}{needs}")
    if work_order.fields(flow):
        lines.append("每个任务的 metadata 字段（必填的要写上；有默认值或来自工作室档案的可以不写）：")
        for f in work_order.fields(flow):
            kind = f.get("type","text")+("："+"/".join(map(str,f["choices"])) if f.get("choices") else "")
            source = "必填" if f.get("required") else ("档案 "+f["profile"] if f.get("profile") else
                                                    ("默认 "+str(f["default"]) if "default" in f else "可选"))
            lines.append(f"- metadata.{f['id']} · {f.get('label',f['id'])} · {kind} · {source}")
    if work_order.criteria_classes(flow):
        lines.append("每个任务的 acceptance 要逐类写可检查的标准，每条以类别标签开头（标了「按字段生成」的类别可以不写，工作台会按字段补上）：")
        for cls in work_order.criteria_classes(flow):
            lines.append(f"- {work_order.tag(cls)}"+(cls.get("hint") or "")+("　按字段生成" if cls.get("template") else ""))
    if work_order.slots(flow):
        lines.append("客户交来的文件放在项目库里，工作台会把路径交给每个任务，不要在任务里另写这些文件的路径。")
    return "\n".join(lines)


def declared_inputs(tasks):
    """Absolute input folders the tasks declare in metadata.input, in order, without repeats."""
    found = []
    for task in tasks:
        value = (task.get("metadata") or {}).get("input")
        if isinstance(value,str) and value.strip() and Path(value.strip()).is_absolute():
            found.append(value.strip())
    return list(dict.fromkeys(found))


def folder_listing(path, limit=60):
    """The files under an input folder, as indented lines with their sizes."""
    from itertools import islice
    entries = sorted(islice((p for p in path.rglob("*") if p.is_file()),limit+1))
    lines = [f"  {p.relative_to(path).as_posix()} · {p.stat().st_size} 字节" for p in entries[:limit]]
    if len(entries)>limit:
        lines.append("  …… 还有更多文件，未逐个列出")
    return lines or ["  （空目录）"]


def planning_inputs(db,flow,draft,brief):
    """Inspect named inputs before a text-only model call: files inside the group's workspaces, and each task's
    declared input folder (metadata.input) with the files in it and its text documents.

    A planner needs access to input packages declared outside workspaces: the planner
    invented missing inputs and sign-off steps the requirement sheets never asked for. A declared input folder is
    what the task will read anyway, so the planner sees it too. Identical copies of a document are read once."""
    import hashlib
    from .inputs import referenced
    tasks = draft or [{"metadata":{"instruction":brief["raw"]}}]
    folders = declared_inputs(tasks)
    roots = [Path(space["path"]).resolve() for space in flow.get("workspaces",{}).values()]
    roots += [Path(folder).resolve() for folder in folders]
    paths = dict.fromkeys([path for task in tasks for path in referenced(task["metadata"])]+folders)
    inputs = {Path(folder).resolve() for folder in folders}
    lines = []
    remaining = 24_000
    seen = {}                                   # sha256 of a text already shown -> where
    def show(path,name):
        nonlocal remaining
        content = read_file(path)
        digest = hashlib.sha256(content.encode("utf-8")).hexdigest()
        if digest in seen:
            return f"{name} · 内容与 {seen[digest]} 相同"
        seen[digest] = name
        excerpt = content[:min(12_000,remaining)]
        remaining -= len(excerpt)
        return f"{name} · "+("原文节选" if len(content)>len(excerpt) else "原文")+"\n"+excerpt
    def readable(path):
        return path.suffix.lower() in (".md",".markdown",".txt") and path.stat().st_size<=MAX_FILE
    for name in paths:
        try:
            path = Path(name).resolve()
            if path in inputs and path.is_dir():
                lines.append(f"{name} · 本项声明的输入目录，包含：")
                lines += folder_listing(path)
                for doc in sorted(p for p in path.iterdir() if p.is_file() and readable(p)):
                    shown = doc.as_posix()
                    if remaining and shown not in paths:
                        lines.append(show(doc,shown))
                continue
            if not any(path.is_relative_to(root) for root in roots):
                lines.append(f"{name} · 位于任务组工作区外，未读取")
            elif not path.exists():
                lines.append(f"{name} · 指定路径不存在，开工前需补齐")
                if remaining and path.suffix.lower() in (".md",".markdown",".txt"):
                    # An earlier import may contain the exact named document. Only the immutable received
                    # text is evidence; never reuse a later draft, or guess between conflicting versions.
                    receipts = db.execute("""SELECT max(id) id,request FROM briefs WHERE project=? AND id!=?
                        AND origin IN (?,?) AND request!='' GROUP BY request LIMIT 2""",
                        (brief["project"],brief["id"],"file:"+path.name,"inbox:"+path.name)).fetchall()
                    if len(receipts)==1:
                        receipt = receipts[0]
                        excerpt = receipt["request"][:min(12_000,remaining)]
                        remaining -= len(excerpt)
                        label = "原文节选" if len(excerpt)<len(receipt["request"]) else "原文"
                        lines.append(f"同组曾导入同名文件（任务书 #{receipt['id']} {label}，供规划参考）\n"+excerpt)
                    elif len(receipts)>1:
                        lines.append("同组有多份不同的同名原文，无法确定引用版本")
            elif path.is_dir():
                lines.append(f"{name} · 目录存在")
            elif path.is_file() and readable(path) and remaining:
                lines.append(show(path,name))
            else:
                lines.append(f"{name} · 文件存在，未检查内容")
        except (OSError,ValueError) as exc:
            lines.append(f"{name} · 无法读取：{exc}")
    return "\n".join(lines)


def extract_brief(result):
    """The planner returns the brief as a JSON string in notes_for_context, or attaches brief.json."""
    text = result.get("notes_for_context") or ""
    if not isinstance(text,str):
        raise ValueError("notes_for_context 应包含任务书 JSON 文本")
    if not text.strip():
        for path in result.get("attachments",[]):
            if Path(path).name=="brief.json" and Path(path).is_file():
                text = Path(path).read_text("utf-8-sig")
    body = strip_fences(text)
    start = min([i for i in (body.find("{"),body.find("[")) if i>=0],default=-1)
    if start<0:
        raise ValueError("规划工人没有返回任务书 JSON")
    data,_ = json.JSONDecoder().raw_decode(body[start:])
    return json.dumps(data,ensure_ascii=False,indent=2)


def planner_workers(db):
    from . import adapters
    from .assignments import CHATGPT_API
    from .scheduler import worker_roster
    return [w for w in worker_roster(db) if w["backend"] in ("codex","agy","kimi",CHATGPT_API)
            or ((adapter := adapters.get(w["backend"])) and adapter["text_only"])]


def recover_planning(db, home, bid=None):
    from .store import exclusive
    candidates = db.execute("""SELECT id,project,planning_execution FROM briefs WHERE status='PLANNING'
                               AND (? IS NULL OR id=?)""",(bid,bid)).fetchall()
    for row in candidates:
        folder = (Path(home)/"planning"/str(row["id"])).resolve()
        folder.mkdir(parents=True,exist_ok=True)
        with exclusive(folder/"owner.lock") as acquired:
            if not acquired:
                continue
            with transaction(db):
                message = "上次 AI 规划已中断，保留原草稿，可重新规划或直接入队"
                changed = db.execute("""UPDATE briefs SET status='DRAFT',planning_execution=NULL,note=?,updated=?
                            WHERE id=? AND status='PLANNING' AND planning_execution IS ?""",
                            (message,time.time(),row["id"],row["planning_execution"]))
                if changed.rowcount:
                    for execution in db.execute("SELECT id,source_dir FROM executions WHERE run IS NULL AND finished IS NULL").fetchall():
                        if Path(execution["source_dir"]).parent==folder:
                            db.execute("UPDATE executions SET state='CANCELLED',activity=?,updated=?,finished=? WHERE id=?",
                                       (message,time.time(),time.time(),execution["id"]))
                    event(db,"BRIEF",message,row["project"])


def plan_with_agent(home, bid, worker_id, *, expected=None):
    """Hold the OS lock until the result is stored. A crash releases it automatically."""
    from .store import exclusive
    folder = (Path(home)/"planning"/str(bid)).resolve()
    folder.mkdir(parents=True,exist_ok=True)
    with exclusive(folder/"owner.lock") as acquired:
        if not acquired:
            raise ValueError("这份任务书已有规划正在进行")
        return _plan(home,bid,worker_id,folder/uuid.uuid4().hex,expected)


def _plan(home, bid, worker_id, folder, expected):
    from . import accounts
    from .assignments import availability,cooldown_until
    from .runner import execute
    with closing(connect(home)) as db, transaction(db):
        row = load(db,bid)
        if row["status"]!="DRAFT":
            raise ValueError("只能规划草稿状态的任务书")
        if expected is not None and row["updated"]!=expected:
            raise ValueError("草稿已改变，请核对最新内容后再规划")
        worker = next((w for w in planner_workers(db) if w["id"]==worker_id),None)
        if not worker:
            raise ValueError("请选择模型工人来规划任务书")
        reason = availability(worker,planning=True)
        if reason:
            raise ValueError(f"{worker['name']} {reason}")
        account_label = accounts.label_of(db,worker)
        today = date.today().isoformat()
        used = worker["used"] if worker["usage_day"]==today else 0
        flow = project_flow(db,row["project"])
        base = Path(db.execute("SELECT path FROM projects WHERE id=?",(row["project"],)).fetchone()[0]).parent
        guidance = ""
        if isinstance(flow.get("planning"),dict) and flow["planning"].get("prompt_file"):
            from .workflow import pack_file
            guidance = pack_file(base,flow["planning"]["prompt_file"]).read_text("utf-8")
        folder.mkdir(parents=True)
        draft = json.loads(row["plan"])
        permitted_updates = set(json.loads(row["review_base"]) if row["review_base"] else
                                review_base(db,row["project"],draft))
        plan_text = "\n\n".join(filter(None,[PLANNER,guidance,flow_outline(flow),
            f"草稿里已有的编号保持不变，拆出的子任务用「原编号-1」起；只有拆解没有验收标准的需求时才用 BR{bid}-01 起的新编号。"
            "允许更新的本组已有编号："+("、".join(sorted(permitted_updates)) or "无"),
            "## 本次规划需求（以当前编辑内容为准）\n"+row["raw"],
            "## 当前草稿（可参考或改写）\n"+encode(draft) if draft else ""]))
        now = time.time()
        execution = db.execute("""INSERT INTO executions(worker,backend,model,started,updated,activity,source_dir)
                      VALUES(?,?,?,?,?,?,?)""",(worker_id,worker["backend"],worker["model"],now,now,
                      "准备规划任务书",str(folder))).lastrowid
        db.execute("UPDATE briefs SET status='PLANNING',planning_execution=?,updated=? WHERE id=?",(execution,now,bid))
        db.execute("UPDATE workers SET used=?,usage_day=? WHERE id=?",(used+1,today,worker_id))
        event(db,"BRIEF",f"{worker['name']} 正在规划任务书「{row['title']}」",row["project"])
    stage = {"id":"plan","name":"任务规划","kind":"agent","prompt_file":"plan.md","sandbox_mode":"read-only","timeout_sec":900}
    item = dict(id=None,external_id=f"BRIEF-{bid}",title=row["title"],metadata={},stage="plan",reworks={},feedback="",
                summary="",previous_result={},path=str(folder/"plan.md"))
    job = dict(run=None,worker=dict(worker),flow={},stage=stage,item=item,attempt=1,probe_dir=folder,probe_execution=execution,
               planning_brief=True)
    try:
        with closing(connect(home)) as db:
            materials = planning_inputs(db,flow,draft,row)
        (folder/"plan.md").write_text(plan_text+"\n\n## 工作台核对的输入材料\n"+(materials or "没有需核对的已声明路径"),"utf-8")
        state,result,_ = execute(home,job)
    except Exception as exc:
        state,result = "FAILED",{"summary":str(exc)}
    with closing(connect(home)) as db, transaction(db):
        now = time.time()
        current = db.execute("""SELECT * FROM briefs WHERE id=? AND project=? AND status='PLANNING'
                             AND planning_execution=?""",(bid,row["project"],execution)).fetchone()
        if current is None:
            message = "原任务书已删除或本次规划已取消，已忽略本次回件"
            db.execute("UPDATE executions SET state='CANCELLED',activity=?,finished=?,updated=? WHERE id=?",
                       (message,now,now,execution))
            return False,message
        db.execute("UPDATE executions SET state=?,activity=?,finished=?,updated=? WHERE id=? AND finished IS NULL",
                   (state,str(result.get("summary","")),now,now,execution))
        message, ok = "", False
        if state=="COMPLETED" and result.get("verdict")=="PASS":
            try:
                planned = extract_brief(result)
                with transaction(db):
                    # Keep the draft as it was, so the operator can undo this planning run.
                    db.execute("UPDATE briefs SET prior_raw=? WHERE id=?",(current["raw"],bid))
                    rows,issues,base = write_preview(db,current,planned,"json",f"由 {worker['name']} 规划：{result.get('summary','')}")
                    clashes = base.keys()-permitted_updates
                    if clashes:
                        raise ValueError("新任务使用了本任务组已占用的编号："+ "、".join(sorted(clashes)))
                    if has_errors(issues):
                        raise ValueError("；".join(i["message"] for i in issues if i["level"]=="error"))
                    from .plan_check import check_plan
                    checked = check_plan(draft,rows,materials)
                    wrong = [i["message"] for i in checked if i["level"]=="error"]
                    if wrong:
                        raise ValueError(f"结果与原任务书不符，已保留原草稿（{len(wrong)} 处）："+"；".join(wrong))
                    issues += checked
                    db.execute("UPDATE briefs SET issues=? WHERE id=?",(encode(issues),bid))
                message, ok = f"{worker['name']} 已规划为 {len(rows)} 项{summary(issues)}，请核对后确认", True
            except (ValueError,TypeError,OSError) as exc:
                message = f"规划回件无法使用：{exc}"
        elif state=="COMPLETED":
            message = f"{worker['name']} 需要你补充信息：{result.get('feedback') or result.get('summary')}"
        elif state in ("RATE_LIMITED","AUTH_ERROR"):
            detail = result.get("summary","")
            until = cooldown_until(detail,now) if state=="RATE_LIMITED" else 1
            accounts.record_block(db,worker,accounts.claimed_pool(worker),state,until,detail,now)
            reason = ("受到服务商限流，工作台冷却至 "+time.strftime("%m-%d %H:%M",time.localtime(until))
                      if state=="RATE_LIMITED" else "登录已失效，请在「账号与连接」重新登录")
            message = f"{worker['name']} 规划未完成。本次使用的账号「{account_label}」{reason}。"
        elif state=="TOOL_DENIED":
            actions = "、".join({"command":"终端命令","read_file":"读取文件"}.get(a,a) for a in result.get("denied_actions",[]))
            missing = [line for line in materials.splitlines() if line.endswith("· 指定路径不存在，开工前需补齐")]
            message = f"{worker['name']} 规划时尝试了未获准的操作（{actions or '外部工具'}），没有返回任务书。"
            message += "可用当前草稿重试或改选规划工人。"
            if missing:
                message += "开工前待补的输入文件："+"、".join(line.rsplit(" · ",1)[0] for line in missing[:3])
        else:
            reason = {"TIMEOUT":"等待响应超时","LAUNCH_ERROR":"本机程序启动失败","FAILED":"调用失败"}.get(state,state)
            message = f"{worker['name']} 规划未完成（{reason}）：{result.get('summary','')[:300]}"
        if not ok:
            # A failed planning run is advice, not a content error: the previous draft stays confirmable.
            issues = json.loads(current["issues"])
            warning = issue("warn",message)
            if warning not in issues:
                issues.append(warning)
            db.execute("UPDATE briefs SET issues=? WHERE id=?",(encode(issues),bid))
        note = message+"。"+result["summary"] if ok and result.get("summary") else message
        db.execute("UPDATE briefs SET status='DRAFT',planning_execution=NULL,updated=?,note=? WHERE id=?",
                   (time.time(),note,bid))
        event(db,"BRIEF",message,current["project"])
    return ok,message

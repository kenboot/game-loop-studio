"""Studio 交付资源、改动和独立预览证据。项目侧接入并实机验收。"""
import json
import re

from .group_policy import FILES, MODES, integration_stages, pack_dir

RUNTIME = re.compile(r"实机|游戏内|进游戏|在游戏里|引擎内|真机|构建|帧率|帧时间|\bfps\b|显存|同屏|测试设备|"
                     r"合入|接入游戏|游戏工程|场景实测|运行时|play ?test",re.I)
CLIENT = r"(?:项目方|甲方|发包方|客户方)"
CLIENT_ACTS = re.compile(CLIENT+r"(?!委托)[^，。；;\n]{0,16}?(?:执行|负责|自行|完成|使用|读取|核对|录制|触发|接入|合入|调参|"
                         r"复核|签收|提交|验收|测试|运行|归档)")
# The project side signing the workers' result off is not the project side doing the task: "人工签收阶段由项目方复核"
# sits in nearly every work order. Only a clause where it also does hands-on work makes the task its own.
REVIEW_ROLE = re.compile(r"复核|签收|验收|核对|试听|审阅|审批|批准|确认|定调")
HANDS_ON = re.compile(r"执行|使用|读取|录制|触发|接入|合入|调参|测试|运行|归档|采集")
# Supplying a missing input before work starts ("缺失时由项目方补入") is a precondition, not the task either.
CONDITIONAL = re.compile(r"^\s*(?:若|如果|如需|如有)|缺失时|不齐时|需补")
OWNER_FIELDS = ("executor","execution_owner")    # executor first: what a person confirmed (set_owner) wins
CLIENT_WORK = "这是项目方自己的工作"
CLIENT_OWNERS = {"project","client","customer","项目方","甲方","客户"}
WORKBENCH_OWNERS = {"workbench","studio","worker","工作台","工人"}
OWNERS = {"project":"项目方","workbench":"工作台"}


def mode(db, pid, flow=None):
    return FILES


def inferred(db, pid, flow):
    return FILES


def goal_claim(goal):
    """The clause of a brief's goal that hands game integration or in-game acceptance to the project side, or ''.

    The project side confirming a sample on its device before the rest is made (「先用木屑定调，项目方实机确认后完成
    余项」) is a sign-off, not integration: the item's confirmation checkpoint carries it (see checkpoint)."""
    for m in re.finditer(r"[^，。；;]*"+CLIENT+r"[^，。；;]*",goal or ""):
        text = m.group(0)
        if RUNTIME.search(text) and CLIENT_ACTS.search(text) and not (REVIEW_ROLE.search(text) and not HANDS_ON.search(text)):
            return text.strip()
    return ""


def ownership(metadata, title=""):
    """(why, stated): why this task is the project side's own work ('' when it is the workbench's), and whether that
    was stated in metadata.executor (or execution_owner) rather than guessed from the wording.

    Only a stated owner is acted on (a task taken out of a brief, frozen by fix()). A guess from the wording is
    reported for a person to confirm with set_owner: wording varies too much to freeze work on it."""
    for key in OWNER_FIELDS:
        value = str(metadata.get(key) or "").strip().lower()
        if value in CLIENT_OWNERS:
            return f"metadata.{key} 写的是项目方",True
        if value in WORKBENCH_OWNERS:
            return "",True
    return guessed_client_task(metadata,title),False


def client_task(metadata, title=""):
    """Why this task is the project side's own work, stated or guessed, or ''."""
    return ownership(metadata,title)[0]


def stated_client_task(metadata, title=""):
    why,stated = ownership(metadata,title)
    return why if stated else ""


def guessed_client_task(metadata, title=""):
    """Why the wording reads as the project side's own work, or ''."""
    found = CLIENT_ACTS.search(title)
    if found:
        return f"工单写的是「{found.group(0)}」"
    for sentence in re.split(r"[。；;\n]",str(metadata.get("instruction") or "")):
        if CONDITIONAL.search(sentence):
            continue
        for clause in re.finditer(CLIENT+r"[^，,。；;\n]*",sentence):
            text = clause.group(0)
            found = CLIENT_ACTS.search(text)
            if found and not (REVIEW_ROLE.search(text) and not HANDS_ON.search(text)):
                return f"工单写的是「{found.group(0)}」"
    return ""


def split_criteria(boundary, criteria):
    """(kept, after_delivery): criteria the workers verify, and those the project side checks after delivery."""
    kept, later = [], []
    for criterion in criteria or []:
        text = str(criterion)
        if CLIENT_ACTS.search(text) or RUNTIME.search(text):
            later.append(text)
        else:
            kept.append(text)
    return kept, later


def apply(db, pid, flow, rows, issue):
    """Bring a brief's rows inside the group's boundary. Returns (rows, issues).

    Tasks stated as the project side's (metadata.executor) leave a files group, and their dependents stop waiting
    on them; a task only worded like one stays and is flagged for the person to state its executor. Criteria outside
    the boundary move to metadata.after_delivery, which the handoff report lists and no reviewer judges."""
    boundary = mode(db,pid,flow)
    issues, kept, removed = [], [], {}
    for row in rows:
        why,stated = ownership(row["metadata"],row.get("title",""))
        if why and boundary==FILES and stated:
            removed[row["id"]] = why
            continue
        if why and boundary==FILES:
            issues.append(issue("warn",f"读起来像项目方自己的工作（{why}），没有写明由谁执行，先按工作台的工作导入。"
                                "是项目方的工作就在任务书里给它写 \"executor\": \"project\"，确认时移出本次导入、"
                                "列为交付后的项目方待办；是工人的活就写 \"executor\": \"workbench\"",row["id"]))
        metadata = dict(row["metadata"])
        criteria,later = split_criteria(boundary,metadata.get("acceptance") if isinstance(metadata.get("acceptance"),list) else [])
        if later:
            metadata["acceptance"] = criteria
            metadata["after_delivery"] = list(dict.fromkeys([*(metadata.get("after_delivery") or []),*later]))
            where = "游戏内、实机或项目方的事项" if boundary==FILES else "项目方要做的事项"
            issues.append(issue("info",f"{len(later)} 条验收标准是{where}，移到「交付后项目方自行验收」，不作为工人复核依据："
                                +"；".join(t[:40] for t in later),row["id"]))
            if not criteria:
                issues.append(issue("warn","移出后没有工人可以核对的验收标准，请补充交付文件本身能检查的标准",row["id"]))
        kept.append({**row,"metadata":metadata})
    for tid,why in removed.items():
        title = next((r.get("title","") for r in rows if r["id"]==tid),"")
        issues.append(issue("info",f"{CLIENT_WORK}（{why}）：{title}。本组「{MODES[FILES]}」，工作台不执行它，"
                            "已移出本次导入，交付报告会列为交付后的项目方待办",tid))
    if removed:
        for row in kept:
            gone = [d for d in row["depends_on"] if d[0] in removed]
            if gone:
                row["depends_on"] = [d for d in row["depends_on"] if d[0] not in removed]
                issues.append(issue("warn","不再等待项目方的工作："+"、".join(d[0] for d in gone)
                                    +"。如果本项确实要用到它的结果，请把结果作为输入文件交进来",row["id"]))
    return kept,issues,removed


def group_problems(db, pid, cli=True, guesses=True):
    """What in a task group's setup contradicts its boundary, as (level, message). cli=False words the remedies for
    the workbench's task-group settings, where the boundary is chosen and「按边界处理」runs fix(). guesses=False
    leaves out the tasks only worded like project-side work (see unconfirmed), for a page that lists them itself."""
    from .flows import project_flow
    flow = project_flow(db,pid)
    saved = db.execute("SELECT delivery_mode FROM projects WHERE id=?",(pid,)).fetchone()["delivery_mode"]
    boundary = mode(db,pid,flow)
    problems = []
    if saved not in MODES:
        problems.append(("warn",f"任务组没有明确交付边界，按流程推断为「{MODES[boundary]}」。"
                                +("确认后写进任务组设定：game-loop-studio boundary <编号> --set "+boundary if cli else
                                 "在上面的「交付方式」里确认后保存")))
    stages = {s["id"]:s for s in flow["stages"]}
    game = integration_stages(flow,pack_dir(db,pid))
    if boundary==FILES and game:
        problems.append(("error",f"本组「{MODES[FILES]}」，流程里却有接入游戏工程的阶段："
                                 +"、".join(stages[s].get("name",s) for s in game)))
    routed = [s.get("name",s["id"]) for s in flow["stages"]
              if any(k in str(s.get("skip_if","")) for k in (*OWNER_FIELDS,"owner"))]
    if routed:
        problems.append(("warn","流程按工作项上的负责人字段分流（"+"、".join(routed)+"）。"
                                "谁做什么应由任务组的交付边界决定，而不是每个工作项各写各的"))
    for s in flow["stages"]:
        if s["kind"]!="terminal" and CLIENT_ACTS.search(s.get("name","")+" "+s.get("question","")) and s["kind"]!="human_gate":
            problems.append(("error",f"阶段「{s.get('name',s['id'])}」写成由项目方执行。流程中间的每一步都由工作台执行"))
    for item in db.execute("""SELECT external_id,title,metadata,status FROM work_items WHERE project=?
                              AND status NOT IN ('DONE','FROZEN') ORDER BY id""",(pid,)):
        metadata = json.loads(item["metadata"] or "{}")
        why,stated = ownership(metadata,item["title"])
        if why and boundary==FILES and stated:
            problems.append(("error",f"{item['external_id']} 是项目方自己的工作（{why}），本组只交付文件，工作台做不了，"
                                     "会一直卡住。建议冻结并列为交付后的项目方待办"+("：boundary <编号> --fix" if cli else "（「按边界处理」）")))
        elif why and boundary==FILES and guesses:
            problems.append(("warn",f"{item['external_id']} 读起来像项目方自己的工作（{why}），还没确认，确认前照常派单。"
                                    +(f"确认归属：boundary <编号> --owner {item['external_id']}=project 或 =workbench" if cli
                                      else "在「待确认归属」里确认")))
        criteria = metadata.get("acceptance") if isinstance(metadata.get("acceptance"),list) else []
        _,later = split_criteria(boundary,criteria)
        if later and not (why and stated and boundary==FILES):
            problems.append(("warn",f"{item['external_id']} 有 {len(later)} 条验收标准超出本组边界（"
                                    +"；".join(t[:30] for t in later)+"），复核会因拿不到证据卡住。"+("--fix" if cli else "「按边界处理」")+"会把它们移到交付后验收"))
    return problems


def remember(db, pid, entries):
    """Keep project-side tasks taken out of a brief, for the handoff report's to-do list."""
    from .store import transaction
    key = f"client_todo:{pid}"
    with transaction(db):
        row = db.execute("SELECT value FROM settings WHERE key=?",(key,)).fetchone()
        todo = json.loads(row[0]) if row else []
        todo += [{"task":task,"note":note} for task,note in entries if task not in {t["task"] for t in todo}]
        db.execute("INSERT INTO settings(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                   (key,json.dumps(todo,ensure_ascii=False)))


def client_todo(db, pid):
    row = db.execute("SELECT value FROM settings WHERE key=?",(f"client_todo:{pid}",)).fetchone()
    return json.loads(row[0]) if row else []


def settle(db, pid):
    """Record the inferred boundary as the group's explicit choice. Returns the boundary."""
    from .store import event, transaction
    boundary = mode(db,pid)
    with transaction(db):
        if db.execute("SELECT delivery_mode FROM projects WHERE id=?",(pid,)).fetchone()["delivery_mode"] not in MODES:
            db.execute("UPDATE projects SET delivery_mode=? WHERE id=?",(boundary,pid))
            event(db,"POLICY",f"交付边界定为「{MODES[boundary]}」",pid)
    return boundary


def hand_over(db, item, why):
    """Freeze one project-side task and list it as the project's own to-do after delivery."""
    from .item_control import control
    from .store import transaction
    metadata = json.loads(item["metadata"] or "{}")
    with transaction(db):
        metadata["after_delivery"] = list(dict.fromkeys([*(metadata.get("after_delivery") or []),
                                                         "项目方待办："+item["title"]]))
        db.execute("UPDATE work_items SET metadata=? WHERE id=?",(json.dumps(metadata,ensure_ascii=False),item["id"]))
    decision = db.execute("SELECT id FROM decisions WHERE item=? AND resolved IS NULL",(item["id"],)).fetchone()
    control(db,item["id"],"freeze",notes=f"项目方自己的工作（{why}），本组只交付文件，列为交付后的项目方待办",
            decision_id=decision["id"] if decision else None)
    return f"{item['external_id']} 已冻结，列为交付后的项目方待办"


def open_client_work(db, pid):
    """Unfinished tasks stated as the project side's own work, as (row, why). Running ones are left alone."""
    return [(item,why) for item in db.execute("""SELECT id,external_id,title,metadata,status FROM work_items
                WHERE project=? AND status NOT IN ('DONE','FROZEN','RUNNING') ORDER BY id""",(pid,)).fetchall()
            if (why:=stated_client_task(json.loads(item["metadata"] or "{}"),item["title"]))]


def unconfirmed(db, pid):
    """Unfinished tasks only worded like the project side's own work, as (row, why): a person states who does them
    (set_owner) before anything is frozen on that reading."""
    found = []
    for item in db.execute("""SELECT id,external_id,title,metadata,status FROM work_items
                              WHERE project=? AND status NOT IN ('DONE','FROZEN') ORDER BY id""",(pid,)).fetchall():
        why,stated = ownership(json.loads(item["metadata"] or "{}"),item["title"])
        if why and not stated:
            found.append((item,why))
    return found


def set_owner(db, pid, owners):
    """State who does each task: owners is {external id: "project" | "workbench"}. In a files group a task stated as
    the project side's, and not running, is handed over at once. Returns what was done."""
    from .store import event, transaction
    boundary = mode(db,pid)
    done = []
    for external,who in owners.items():
        if who not in OWNERS:
            raise ValueError(f"{external}：归属只能是 project（项目方）或 workbench（工作台）")
        item = db.execute("""SELECT id,external_id,title,metadata,status FROM work_items
                             WHERE project=? AND external_id=?""",(pid,external)).fetchone()
        if not item:
            raise ValueError(f"本任务组没有工作项 {external}")
        metadata = json.loads(item["metadata"] or "{}")
        with transaction(db):
            metadata["executor"] = who
            db.execute("UPDATE work_items SET metadata=? WHERE id=?",(json.dumps(metadata,ensure_ascii=False),item["id"]))
            event(db,"POLICY",f"{external} 确认由{OWNERS[who]}执行",pid,item["id"])
        if who=="project" and boundary==FILES and item["status"] not in ("DONE","FROZEN"):
            if item["status"]=="RUNNING":
                done.append(f"{external} 已确认是项目方的工作；正在执行，这一轮回件后再按边界处理")
            else:
                fresh = db.execute("SELECT id,external_id,title,metadata,status FROM work_items WHERE id=?",(item["id"],)).fetchone()
                done.append(hand_over(db,fresh,"已确认由项目方执行"))
        else:
            done.append(f"{external} 已确认由{OWNERS[who]}执行")
    return done


def switch(db, home, pid, new_mode, game_path="", notes=""):
    """Change a group's boundary. Moving to files hands project-side tasks over first: otherwise removing the
    integration stages would carry them, with every remaining stage skipped, straight to「已验收」."""
    from .group_policy import set_delivery
    done = []
    if new_mode==FILES:
        # Removing the stages would carry a task that is really the project side's straight to the end, so a reading
        # nobody confirmed is settled first.
        guessed = [item["external_id"] for item,_ in unconfirmed(db,pid)]
        if guessed:
            raise ValueError("、".join(guessed)+" 读起来像项目方自己的工作，还没确认由谁执行。先确认归属，再改为只交付文件")
        running = [r["external_id"] for r in db.execute("""SELECT external_id,title,metadata FROM work_items
                   WHERE project=? AND status='RUNNING'""",(pid,)) if stated_client_task(json.loads(r["metadata"] or "{}"),r["title"])]
        if running:
            raise ValueError("、".join(running)+" 正在执行，请等这一轮回件后再改交付边界")
        done = [hand_over(db,item,why) for item,why in open_client_work(db,pid)]
    message = set_delivery(db,home,pid,new_mode,game_path,notes)
    return [message,*done]


def fix(db, pid):
    """Bring a group's open items inside its boundary: freeze tasks stated as project-side work, move out-of-boundary
    criteria. Tasks only worded like project-side work are left for set_owner. Returns a list of what was done."""
    from .store import event, transaction
    boundary = settle(db,pid)
    done = []
    if boundary==FILES:
        done += [hand_over(db,item,why) for item,why in open_client_work(db,pid)]
    for item in db.execute("""SELECT id,external_id,title,metadata,status FROM work_items WHERE project=?
                              AND status NOT IN ('DONE','FROZEN','RUNNING') ORDER BY id""",(pid,)).fetchall():
        metadata = json.loads(item["metadata"] or "{}")
        criteria = metadata.get("acceptance") if isinstance(metadata.get("acceptance"),list) else []
        kept,later = split_criteria(boundary,criteria)
        if later:
            with transaction(db):
                metadata["acceptance"] = kept
                metadata["after_delivery"] = list(dict.fromkeys([*(metadata.get("after_delivery") or []),*later]))
                db.execute("UPDATE work_items SET metadata=? WHERE id=?",(json.dumps(metadata,ensure_ascii=False),item["id"]))
                event(db,"POLICY",f"{len(later)} 条验收标准移到交付后由项目方验收",pid,item["id"])
            done.append(f"{item['external_id']}：{len(later)} 条验收标准移到交付后验收")
    return done

"""客户版：输入需求、拿到结果、说一句意见。客户只做这三件事，过程中的工人、阶段、决定都不出现。

一批需求就是一个任务组：
1. start()    选模板、写一句标题、给需求文档和原稿 → 建任务组，原稿复制进托管项目库；
2. plan()     AI 按需求、原稿和工作室档案拆解成工作项，按模板字段填值；
3. questions() 拿不准的地方在这一刻一次问完（需求里真缺、档案和惯例都推不出来的才问），缺的输入文件也当场指出；
4. launch()   答完点开始：导入工作项并开启派单，之后不再打断；
5. batches() / results() 看每一批做到哪了、成品在哪，export() 一键导出；
6. feedback() 对某一件说一句意见：自动返修这一件，并记进工作室档案，以后每一批都照做。"""
import json
import time

from . import briefs, library, projects, studio
from .flows import project_flow
from .store import event, set_paused, transaction
from .workflow import maker_stage

ORIGIN = "customer"
FEEDBACK_KEY = studio.COMMENTS     # studio profile list: what customers asked for, kept for every later batch
FEEDBACK_REASON = "CUSTOMER_FEEDBACK"


def templates():
    """Templates a customer can pick: only certified ones (typed, with a certification sample that the release
    replays). Expert templates stay on the expert pages."""
    return [t for t in projects.templates() if t["customer_template"]]


def start(db, home, template, title, requirement, files=None, *, filename=""):
    """A new batch: its own task group from the template, the requirement as a draft brief, the originals copied into
    the library. Returns (pid, bid). Nothing runs yet."""
    if not str(requirement or "").strip():
        raise ValueError("请写需求或选择需求文档")
    chosen = projects.group_template(template,title,customer=True)
    files = {slot:paths for slot,paths in (files or {}).items() if paths}
    with (library.stage_inputs(db,chosen,files) as prepared,
          projects.publish_template_group(db,home,chosen,title) as (pid,_)):
        unattended(db,home,pid)
        bid = briefs.create(db,pid,requirement,source=title,filename=filename,origin=ORIGIN)
        library.register_inputs(db,bid,prepared,source="客户提交")
    return pid,bid


def unattended(db, home, pid):
    """A customer batch never stops for a person in the middle. It delivers files, which the customer takes into
    their own game, and the customer's look at the result is the feedback step on the results page, not a sign-off
    gate halfway through: so the batch is set to deliver files, and the template's human gates are taken out."""
    import yaml
    from . import flows
    from .boundary import FILES, switch
    from .group_policy import pack_dir, without_stages
    switch(db,home,pid,FILES)
    path = pack_dir(db,pid)/"workflow.yaml"
    source = path.read_text("utf-8-sig")
    flow = yaml.safe_load(source)
    gates = {s["id"] for s in flow["stages"] if s.get("kind")=="human_gate"}
    if not gates:
        return []
    trimmed,_ = without_stages(flow,gates)
    trimmed.pop("game_variant",None)
    flows.activate(db,path,source=yaml.safe_dump(trimmed,allow_unicode=True,sort_keys=False,width=200),
                   write=True,expected=source)
    with transaction(db):
        event(db,"POLICY","客户批次：中途不设人工签收，成品交付后由客户在「结果与意见」里提意见",pid)
    return sorted(gates)


def planner(db):
    """The worker that breaks the requirement down: the first planner that can take it now."""
    from .assignments import availability
    for worker in briefs.planner_workers(db):
        if not availability(worker,planning=True):
            return worker
    return None


def plan(home, bid):
    """Let AI break the requirement into work items (blocking: run it off the UI thread)."""
    from contextlib import closing
    from .store import connect
    with closing(connect(home)) as db:
        worker = planner(db)
        expected = briefs.load(db,bid)["updated"]
    if worker is None:
        raise ValueError("现在没有能拆解需求的模型工人：请先在安装向导里登录一个账号")
    ok,message = briefs.plan_with_agent(home,bid,worker["id"],expected=expected)
    if not ok:
        raise ValueError(message)
    return message


def questions(db, bid):
    """Everything to settle before the batch starts, asked once: {'questions': {task: question},
    'missing': [missing input slots], 'errors': [problems in the breakdown], 'items': n}."""
    row = briefs.preview(db,bid)
    rows = json.loads(row["plan"])
    base = json.loads(row["review_base"] or "{}")
    flow = project_flow(db,row["project"])
    issues = json.loads(row["issues"] or "[]")
    titles = {r["id"]:r["title"] for r in rows}
    missing = library.slot_problems(db,flow,bid)
    return {"questions":{tid:{"title":titles.get(tid,tid),"question":q}
                         for tid,q in briefs.prestart_questions(rows,base).items()},
            "missing":missing,
            "errors":[(i.get("task",""),i["message"]) for i in issues if i["level"]=="error" and i["message"] not in missing],
            "notes":[(i.get("task",""),i["message"]) for i in issues if i["level"]=="info"],
            "items":len(rows),"updated":row["updated"]}


def launch(db, bid, answers=None):
    """Import the batch with the answers and start it. After this the batch never stops to ask."""
    pending = questions(db,bid)
    if pending["missing"]:
        raise ValueError("还缺输入文件：\n"+"\n".join("· "+m for m in pending["missing"]))
    with transaction(db):
        message = briefs.confirm(db,bid,answers=answers or {},expected=pending["updated"])
        pid = briefs.load(db,bid)["project"]
        set_paused(db,pid,False)
    return message


STATE_TEXT = {"done":"已完成","running":"制作中","partial":"部分完成","stopped":"没能完成","waiting":"等待开始",
              "paused":"已暂停派单","removed":"全部移出"}


def batch_state(db, pid):
    total,done,held,removed,paused = db.execute(
        "SELECT total,done,held,removed,paused FROM batch_progress WHERE project=?",(pid,)).fetchone()
    if not total:
        state = "removed" if removed else "waiting"
    elif done==total:
        state = "done"
    elif done+held==total:
        state = "partial" if done else "stopped"      # nothing delivered is not "partly done"
    elif paused:
        state = "paused"
    else:
        state = "running"
    return {"state":state,"text":STATE_TEXT[state],"total":total,"done":done,"held":held}


def batches(db):
    """Every customer batch, newest first, in the customer's words."""
    found = []
    for row in db.execute("""SELECT p.id,p.name,p.created,max(b.id) brief FROM projects p JOIN briefs b ON b.project=p.id
                             WHERE b.origin=? GROUP BY p.id ORDER BY p.created DESC""",(ORIGIN,)):
        brief = briefs.load(db,row["brief"])
        found.append({"pid":row["id"],"title":row["name"],"created":row["created"],"brief":row["brief"],
                      "started":brief["status"]=="CONFIRMED",**batch_state(db,row["id"])})
    return found


def results(db, home, pid):
    """The batch's items with their delivered files (from the library) and a plain status."""
    from pathlib import Path
    from .handoff import held_reason, project_folder
    progress = batch_state(db,pid)
    items = []
    for i in db.execute("SELECT * FROM batch_items WHERE project=? AND NOT removed_from_batch ORDER BY id",(pid,)):
        metadata = json.loads(i["metadata"] or "{}")
        folder = Path(metadata.get("delivery") or "")
        files = sorted(str(p) for p in folder.rglob("*") if p.is_file()) if metadata.get("delivery") and folder.is_dir() else []
        status = ("已完成" if i["status"]=="DONE" else "已冻结" if i["status"]=="FROZEN" else "延后" if i["held"]
                  else "等待派单" if progress["state"]=="paused" and i["status"]!="RUNNING" else "制作中")
        items.append({"id":i["id"],"external_id":i["external_id"],"title":i["title"],"status":status,
                      "files":files,"summary":i["summary"] if i["status"]=="DONE" else held_reason(db,i)})
    report = project_folder(db,home,pid)/"handoff.md"
    return {"items":items,"report":str(report) if report.is_file() else "",**progress}


def export(db, pid, target, *, include_unfinished=False):
    return library.export(db,pid,target,include_unfinished=include_unfinished)


def feedback(db, item_id, text):
    """A customer's one-line comment on a finished item: rework that item with it, and remember it in the studio
    profile so every later batch follows it too."""
    from .item_control import control
    text = " ".join(str(text or "").split())
    if not text:
        raise ValueError("请写一句意见")
    with transaction(db):
        item = db.execute("""SELECT i.*,p.archived FROM work_items i JOIN projects p ON p.id=i.project
                             WHERE i.id=?""",(item_id,)).fetchone()
        if not item:
            raise ValueError("这一件不存在")
        if item["status"]!="DONE":
            raise ValueError("这一件还没有完成，做完后再提意见")
        flow = project_flow(db,item["project"])
        message = control(db,item_id,"return",target=maker_stage(flow),notes="客户意见："+text)
        if item["archived"]:
            set_paused(db,item["project"],False)
        now = time.time()
        db.execute("""INSERT INTO decisions(item,reason,question,created,resolved,action,notes)
                      VALUES(?,?,?,?,?,'return',?)""",(item_id,FEEDBACK_REASON,"客户对成品的意见",now,now,text))
        key = db.execute("SELECT flow_key FROM projects WHERE id=?",(item["project"],)).fetchone()[0]
        remember(db,text,f"{flow.get('name','')} · {item['external_id']} {item['title']}",studio.template_of(key))
        event(db,"FEEDBACK",f"{item['external_id']} 收到客户意见，已安排返修并记入工作室档案：{text}",item["project"],item_id)
    return message


def resume(db, item_id, text):
    """A held item (the report says why it stopped) goes on with what the customer adds: the missing detail, a
    replacement file they put in, or simply "按你的判断做". It restarts at the stage where it stopped."""
    from .item_control import GROUP_REASON, QUESTION_REASONS, control
    text = " ".join(str(text or "").split())
    if not text:
        raise ValueError("请写一句补充说明，例如缺的信息或「按你的判断做」")
    with transaction(db):
        item = db.execute("""SELECT i.status,i.stage,d.reason FROM work_items i
            LEFT JOIN decisions d ON d.item=i.id AND d.resolved IS NULL WHERE i.id=?""",(item_id,)).fetchone()
        if not item:
            raise ValueError("这一件不存在")
        if item["status"] not in ("NEED_HUMAN","BLOCKED"):
            raise ValueError("这一件没有停下来，不需要补充说明")
        action = "return"
        if item["reason"]==GROUP_REASON:
            action = "resume_group"
        elif item["reason"] in QUESTION_REASONS:
            action = "answer"
        return control(db,item_id,action,target=item["stage"],notes="客户补充："+text)


def remember(db, text, where="", template=""):
    """Keep a customer's comment in the studio profile (once per template); every later batch of the same template
    carries it in its workers' handoff."""
    data = studio.load(db)
    kept = data.get(FEEDBACK_KEY) if isinstance(data.get(FEEDBACK_KEY),list) else []
    entry = {"text":text if not where else f"{text}（来自 {where}）","template":template}
    def same(k):
        return (studio.comment_text(k).split("（来自 ")[0]==text
                and (k.get("template","") if isinstance(k,dict) else "")==template)
    if not any(same(k) for k in kept):
        studio.save(db,{**data,FEEDBACK_KEY:[*kept,entry]})
    return entry

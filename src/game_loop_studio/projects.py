"""Task groups and their flow packages.

Vocabulary: a project (e.g. a game) holds task groups; each row of the `projects` table is one task group with its
own flow pack under <data>/packs/<flow id>/, and `projects.umbrella` names the project it belongs to."""
import json
import time
from .production_boundary import asset_tree
import uuid
from contextlib import contextmanager, ExitStack
from pathlib import Path
from functools import lru_cache
from copy import deepcopy

import yaml

from . import flows, item_import, store


def starter_files(name, key):
    flow = {
        "schema_version":1, "id":key, "name":name, "entry":"produce",
        "capabilities":{"produce":"制作交付"},
        "stages":[
            {"id":"produce","name":"制作交付","kind":"agent","required_capabilities":["produce"],
             "prompt_file":"produce.md","transitions":{"PASS":"review"}},
            {"id":"review","name":"人工签收","kind":"human_gate","question":"请检查本次交付，确认是否通过。",
             "transitions":{"PASS":"done","REWORK":"produce"}},
            {"id":"done","name":"已完成","kind":"terminal"},
        ],
    }
    return {"workflow.yaml":yaml.safe_dump(flow,allow_unicode=True,sort_keys=False),
            "produce.md":"根据工作项标题与 metadata.instruction 完成制作。把成品放在本次运行目录，在 attachments 中填写成品路径。需求或素材不足时填写需确认的问题。"}


EXAMPLE_ITEMS = [
    {"id":"ART-001","title":"绘制港口标志","group":"港口","priority":50,
     "metadata":{"instruction":"制作港口标志的初稿，并交付可预览文件。"}},
    {"id":"ART-002","title":"制作港口路牌","depends_on":[["ART-001","DONE"]]},
]


def create_project(db,home,name):
    name = name.strip()
    if not name:
        raise ValueError("请填写项目名称")
    key = "project_"+uuid.uuid4().hex[:12]
    folder = Path(home)/"packs"/key
    folder.mkdir(parents=True)
    files = starter_files(name,key)
    try:
        for filename,source in files.items():
            (folder/filename).write_text(source,"utf-8")
        return flows.activate(db,folder/"workflow.yaml")
    except BaseException:
        for filename in files:
            (folder/filename).unlink(missing_ok=True)
        folder.rmdir()
        raise


@lru_cache(maxsize=32)
def _template_source(text):
    # Cache by content. A template edited in place takes effect immediately.
    return yaml.safe_load(text)


def templates():
    """Built-in packs that declare `template: true` in workflow.yaml."""
    import workflow_packs
    from . import work_order
    found = []
    for folder in sorted(Path(workflow_packs.__file__).parent.iterdir()):
        path = folder/"workflow.yaml"
        if not path.is_file():
            continue
        flow = _template_source(path.read_text("utf-8-sig"))
        if isinstance(flow,dict) and flow.get("template"):
            found.append({"key":folder.name,"name":flow["name"],"description":flow.get("description","").strip().splitlines()[0]
                          if flow.get("description") else "","folder":folder,
                          "customer_template":flow.get("customer_template") is True,
                          "typed":work_order.typed(flow),"inputs":deepcopy(work_order.slots(flow))})
    return found


def group_template(template, name, *, customer=False):
    if not name.strip():
        raise ValueError("请填写项目名称")
    available = templates()
    chosen = next((t for t in available if t["key"]==template),None)
    if not chosen:
        raise ValueError(f"没有名为 {template} 的模板。可用：" + "、".join(t["key"] for t in available))
    if customer and not (chosen["customer_template"] and chosen["typed"]):
        raise ValueError(f"客户批次需要已纳入认证的类型化模板：{template}")
    return chosen


@contextmanager
def publish_template_group(db, home, chosen, name):
    """Create group-owned directories, then publish the group with the caller’s initial brief and input rows."""
    import shutil
    from . import input_staging, library
    with input_staging.workspace(db) as journal, ExitStack() as rollback:
        key = f"{chosen['key']}_{uuid.uuid4().hex[:8]}"
        store.atomic_text(journal/"group.json",json.dumps(key))
        folder = Path(home)/"packs"/key
        folder.mkdir(parents=True)
        rollback.callback(shutil.rmtree,folder)
        (folder/".gls-preparing").write_text(journal.name,"utf-8")
        inputs = library.root(home,key)
        inputs.mkdir(parents=True)
        rollback.callback(shutil.rmtree,inputs)
        (inputs/".gls-preparing").write_text(journal.name,"utf-8")
        asset_tree(chosen["folder"])
        shutil.copytree(chosen["folder"],folder,ignore=shutil.ignore_patterns("__pycache__",".gls-preparing"),dirs_exist_ok=True)
        path = folder/"workflow.yaml"
        path.write_text(retitle(path.read_text("utf-8-sig"),key,name.strip()),"utf-8")
        with store.transaction(db):
            if db.execute("SELECT 1 FROM projects WHERE flow_key=?",(key,)).fetchone():
                raise ValueError("新任务组编号与已有记录冲突，请重试")
            db.execute("INSERT INTO settings(key,value) VALUES(?,'1')",("input_import:"+journal.name,))
            yield flows.activate(db,path),folder
        rollback.pop_all()


def new_template_group(db, home, template, name, *, customer=False):
    return publish_template_group(db,home,group_template(template,name,customer=customer),name)


def create_from_template(db, home, template, name, *, before_commit=None):
    """Create an expert group with the template's example brief and any bundled originals."""
    from . import briefs, library
    chosen = group_template(template,name)
    sample = chosen["folder"]/"example_brief.json"
    raw = sample.read_text("utf-8") if sample.is_file() else None
    bundled = json.loads(raw).get("inputs",{}) if raw is not None else {}
    files = {slot:[chosen["folder"]/p for p in paths] for slot,paths in bundled.items()} if isinstance(bundled,dict) else {}
    with (library.stage_inputs(db,chosen,files) as prepared,
          publish_template_group(db,home,chosen,name) as (pid,_)):
        if before_commit is not None:
            before_commit(pid)
        examples = 0
        if raw is not None:
            bid = briefs.create(db,pid,raw,source="模板示例",origin="template:"+template)
            library.register_inputs(db,bid,prepared,source="模板示例")
            examples = len(json.loads(briefs.load(db,bid)["plan"]))
    return pid,examples


def retitle(source, key, name):
    """The same flow under a new id and display name; a copied template is no longer a template."""
    import re
    source = re.sub(r"(?m)^id:.*$",lambda _: f"id: {key}",source,count=1)
    source = re.sub(r"(?m)^name:.*$",lambda _: "name: "+json.dumps(name,ensure_ascii=False),source,count=1)
    return re.sub(r"(?m)^(?:template|customer_template):.*\n","",source)


def copy_flow(db, home, pid, name, *, before_commit=None):
    """A new task group running the active flow of an existing one (pack files included), with no work items."""
    import re
    import shutil
    row = db.execute("""SELECT p.flow_key,p.path,v.source FROM projects p JOIN workflow_versions v
                        ON v.id=p.active_version WHERE p.id=?""",(pid,)).fetchone()
    if not row:
        raise ValueError("要复制流程的任务组不存在")
    base = re.sub(r"_[0-9a-f]{8,12}$","",row["flow_key"])
    key = f"{base}_{uuid.uuid4().hex[:8]}"
    folder = Path(home)/"packs"/key
    if folder.resolve().is_relative_to(Path(row["path"]).resolve().parent):
        raise ValueError("流程包不能复制到自身目录内")
    asset_tree(Path(row["path"]).parent)
    shutil.copytree(Path(row["path"]).parent,folder,ignore=shutil.ignore_patterns("__pycache__","items.json"))
    try:
        path = folder/"workflow.yaml"
        path.write_text(retitle(row["source"],key,name),"utf-8")
        with store.transaction(db):
            new = flows.activate(db,path)
            if before_commit is not None:
                before_commit(new)
            # Who works each stage is the copied group's current choice, not the pack's suggestion.
            db.execute("DELETE FROM stage_preferences WHERE project=?",(new,))
            db.execute("DELETE FROM review_assignments WHERE project=?",(new,))
            from .stage_assignment import copy as copy_assignment
            copy_assignment(db,pid,new)
        return new
    except BaseException:
        shutil.rmtree(folder,ignore_errors=True)
        raise


def source_pack(db, source):
    """(pack folder, workflow text) for ("template",key) | ("copy",task group id) | ("folder",path)."""
    kind,key = source
    if kind=="template":
        chosen = next((t for t in templates() if t["key"]==key),None)
        if not chosen:
            raise ValueError(f"没有名为 {key} 的模板")
        return chosen["folder"],(chosen["folder"]/"workflow.yaml").read_text("utf-8-sig")
    if kind=="copy":
        row = db.execute("""SELECT p.path,v.source FROM projects p JOIN workflow_versions v ON v.id=p.active_version
                            WHERE p.id=?""",(key,)).fetchone()
        if not row:
            raise ValueError("要复制流程的任务组不存在")
        return Path(row["path"]).parent,row["source"]
    if kind=="folder":
        folder = Path(key)
        return folder,(folder/"workflow.yaml").read_text("utf-8-sig")
    raise ValueError(f"未知的流程来源 {kind}")


PACK_SKIP = ("__pycache__","items.json","example_brief.json","workflow.yaml")


def replace_flow(db, home, pid, source):
    """Run another flow in a task group whose work has not started yet (e.g. right after importing its first brief).
    Queued items that never ran move to the new flow's entry stage. The group keeps its id, name and pack folder;
    the new flow becomes its next version. Drafted briefs are re-checked against the new stages.
    Returns the new flow's display name."""
    import shutil
    from . import briefs,stage_assignment
    from .workflow import entry,parse
    if started_items(db,pid):
        raise ValueError("这个任务组已经有工作项开工，不能整套换流程。请用这套流程新建任务组，再把任务书移过去")
    row = db.execute("SELECT flow_key,name,path FROM projects WHERE id=?",(pid,)).fetchone()
    if not row:
        raise ValueError("任务组不存在")
    folder,text = source_pack(db,source)
    target = Path(row["path"]).parent
    if folder.resolve()!=target.resolve():
        if target.resolve().is_relative_to(folder.resolve()):
            raise ValueError("流程包不能复制到自身目录内")
        asset_tree(folder)
        asset_tree(target)
        shutil.copytree(folder,target,dirs_exist_ok=True,ignore=shutil.ignore_patterns(*PACK_SKIP))
    label = parse(text).get("name","")
    path = target/"workflow.yaml"
    source_text = retitle(text,row["flow_key"],row["name"])
    with store.transaction(db):
        # Unstarted items begin the new flow from its entry, so none is left on a stage that no longer exists.
        db.execute("UPDATE work_items SET stage=? WHERE project=? AND status!='DONE'",(entry(parse(source_text)),pid))
        flows.activate(db,path,source_text,write=True)
    with store.transaction(db):
        db.execute("DELETE FROM stage_preferences WHERE project=?",(pid,))
        db.execute("DELETE FROM review_assignments WHERE project=?",(pid,))
        if source[0]=="copy":
            stage_assignment.copy(db,source[1],pid)
        else:
            stage_assignment.seed(db,pid,target)
        store.event(db,"POLICY",f"任务组流程换成「{label}」",pid)
    for brief in briefs.pending(db,pid):
        if brief["status"]=="DRAFT":
            briefs.revise(db,brief["id"],brief["raw"],"流程已更换，已按新流程重新校验")
    return label


def started_items(db, pid):
    """How many of the group's work items have run any stage, are running, or are done."""
    return db.execute("""SELECT count(*) FROM work_items i WHERE i.project=? AND (i.status IN ('RUNNING','DONE')
                         OR EXISTS (SELECT 1 FROM stage_runs r WHERE r.item=i.id))""",(pid,)).fetchone()[0]


def full_name(umbrella, name):
    return name if name==umbrella else f"{umbrella} · {name}"


def _check_unique_group(db, umbrella, name, *, exclude=None):
    existing = db.execute("SELECT id,name FROM projects WHERE umbrella=? ORDER BY id",(umbrella,))
    duplicate = next((r for r in existing if r["id"]!=exclude and store.group_label(r["name"])==name),None)
    if duplicate:
        raise ValueError(f"项目「{umbrella}」已有任务组「{name}」（#{duplicate['id']}），请换一个任务组名称")


def create_group(db, home, umbrella, name, source=("blank",None)):
    """New task group under a project. source: ("blank",None) | ("template",key) | ("copy",task group id) | ("folder",pack).
    Returns (task group id, number of example tasks staged as a draft brief)."""
    umbrella,name = (umbrella or "").strip(),(name or "").strip()
    if not umbrella:
        raise ValueError("请填写所属项目，例如游戏名")
    if not name:
        raise ValueError("请填写任务组名称，例如 ICON-B 或 第一卷")
    if " · " in umbrella:
        raise ValueError("项目名称里不要使用「 · 」，它用于分隔项目与任务组")
    kind,key = source
    title = full_name(umbrella,name)
    # Fail fast before staging pack files or bundled inputs on disk.
    _check_unique_group(db,umbrella,name)

    def bind_umbrella(pid):
        _check_unique_group(db,umbrella,name,exclude=pid)
        db.execute("UPDATE projects SET umbrella=? WHERE id=?",(umbrella,pid))

    if kind=="template":
        # Keep file copying and input_staging outside any outer transaction so SQLite write locks are not held
        # during I/O and workspace() reconciles & cleans up staging dirs immediately on exit.
        return create_from_template(db,home,key,title,before_commit=bind_umbrella)
    if kind=="copy":
        return copy_flow(db,home,key,title,before_commit=bind_umbrella),0
    if kind=="folder":         # a flow Loop 助手 designed for a brief
        import shutil
        source_pack(db,source)
        pid = None
        pack_folder = None
        try:
            with store.transaction(db):
                _check_unique_group(db,umbrella,name)
                pid = create_project(db,home,title)
                pack_folder = Path(db.execute("SELECT path FROM projects WHERE id=?",(pid,)).fetchone()[0]).parent
                replace_flow(db,home,pid,source)
                db.execute("UPDATE projects SET umbrella=? WHERE id=?",(umbrella,pid))
        except BaseException:
            if pack_folder is not None:
                shutil.rmtree(pack_folder,ignore_errors=True)
            raise
        return pid,0
    with store.transaction(db):
        _check_unique_group(db,umbrella,name)
        pid = create_project(db,home,title)
        db.execute("UPDATE projects SET umbrella=? WHERE id=?",(umbrella,pid))
    return pid,0


def read_items(path):
    try:
        rows = json.loads(Path(path).read_text("utf-8-sig"))
    except json.JSONDecodeError as exc:
        raise ValueError(f"任务 JSON 第 {exc.lineno} 行、第 {exc.colno} 列有误") from exc
    if not isinstance(rows,list):
        raise ValueError("任务清单的最外层需要是数组 [ … ]")
    return rows


def import_package(db,path,source,rows):
    with store.transaction(db):
        pid = flows.activate(db,path,source,expected=source)
        added = item_import.import_items(db,pid,rows) if rows is not None else 0
    return pid,added


def export_example(parent):
    folder = Path(parent)/"studio-example"
    if folder.exists():
        raise ValueError("所选目录已有 studio-example，请选另一个目录")
    folder.mkdir()
    files = starter_files("港口美术示例","harbor_example")
    files["items.json"] = json.dumps(EXAMPLE_ITEMS,ensure_ascii=False,indent=2)
    for filename,source in files.items():
        (folder/filename).write_text(source,"utf-8")
    return folder


def rename_group(db, pid, name):
    """Rename one task group; its project, flow, items and inbox folder stay as they are."""
    name = (name or "").strip()
    if not name:
        raise ValueError("请填写任务组名称，例如 ICON-B 或 第一卷")
    if " · " in name:
        raise ValueError("任务组名称里不要使用「 · 」，它用于分隔项目与任务组")
    row = db.execute("SELECT name,umbrella FROM projects WHERE id=?",(pid,)).fetchone()
    if row is None:
        raise ValueError("这个任务组已经不存在")
    umbrella = row["umbrella"] or store.split_name(row["name"])[0]
    old = store.group_label(row["name"])
    if name==old:
        return old
    with store.transaction(db):
        clash = next((r for r in db.execute("SELECT id,name FROM projects WHERE umbrella=? AND id!=?",(umbrella,pid))
                      if store.group_label(r["name"])==name),None)
        if clash:
            raise ValueError(f"项目「{umbrella}」已有任务组「{name}」（#{clash['id']}），请换一个名称")
        db.execute("UPDATE projects SET name=? WHERE id=?",(full_name(umbrella,name),pid))
        store.event(db,"PROJECT",f"任务组「{old}」重命名为「{name}」",pid)
    return name


def group_footprint(db, pid):
    """What deleting a task group would remove, for the confirmation dialog."""
    count = lambda sql: db.execute(sql,(pid,)).fetchone()[0]
    return {"items":count("SELECT count(*) FROM work_items WHERE project=?"),
            "done":count("SELECT count(*) FROM work_items WHERE project=? AND status='DONE'"),
            "runs":count("SELECT count(*) FROM stage_runs r JOIN work_items i ON i.id=r.item WHERE i.project=?"),
            "running":count("SELECT count(*) FROM stage_runs r JOIN work_items i ON i.id=r.item WHERE i.project=? AND r.status='RUNNING'"),
            "briefs":count("SELECT count(*) FROM briefs WHERE project=?"),
            "planning":count("SELECT count(*) FROM briefs WHERE project=? AND status='PLANNING'"),
            "reports":count("SELECT count(*) FROM digests WHERE project=?")}


def delete_group(db, home, pid, *, cancel_planning=False, expected_key=None):
    """Remove a task group and everything recorded under it. A copy of the database and the group's flow pack
    go to <data>/backups first, so a mistaken delete can be restored by hand. Returns the backup file."""
    import shutil
    import sqlite3
    import time
    from contextlib import closing
    stamp = time.strftime("%Y%m%d-%H%M%S")+"-"+uuid.uuid4().hex[:8]
    backups = Path(home)/"backups"
    backups.mkdir(parents=True,exist_ok=True)
    target = backups/f"studio-{stamp}-before-delete-group-{pid}.db"
    items = "SELECT id FROM work_items WHERE project=?"
    runs = f"SELECT id FROM stage_runs WHERE item IN ({items})"
    briefs = "SELECT id FROM briefs WHERE project=?"
    with store.transaction(db):
        row = db.execute("SELECT name,flow_key FROM projects WHERE id=?",(pid,)).fetchone()
        if row is None or expected_key is not None and row["flow_key"]!=expected_key:
            raise ValueError("这个任务组已经不存在")
        if db.execute("SELECT count(*) FROM projects").fetchone()[0]<=1:
            raise ValueError("这是唯一的任务组，不能删除。可以先新建一个任务组，再删除这个")
        footprint = group_footprint(db,pid)
        if footprint["running"]:
            raise ValueError("这个任务组还有正在执行的阶段。先暂停派单，等运行中的阶段回件后再删除")
        if footprint["planning"] and not cancel_planning:
            raise ValueError(f"有 {footprint['planning']} 份任务书正在规划。可等待回件，或选择取消规划并删除")
        # Hold the write lock across the backup and deletion so no new run or plan can slip in.
        with closing(store.connect(home)) as reader, closing(sqlite3.connect(target)) as copy:
            reader.backup(copy)
        for sql in (f"DELETE FROM resource_locks WHERE run IN ({runs})",
                    f"UPDATE executions SET run=NULL WHERE run IN ({runs})",   # keep worker usage history
                    f"DELETE FROM decisions WHERE item IN ({items})",
                    f"DELETE FROM stage_runs WHERE item IN ({items})",
                    f"DELETE FROM rerun_requests WHERE item IN ({items})",
                    f"DELETE FROM dependencies WHERE item IN ({items}) OR prerequisite IN ({items})",
                    f"DELETE FROM passed_stages WHERE item IN ({items})",
                    f"DELETE FROM item_holds WHERE item IN ({items})",
                    "DELETE FROM settings WHERE key IN (SELECT 'consistency:'||id FROM work_items WHERE project=?)",
                    "DELETE FROM library_inputs WHERE project=?",
                    f"DELETE FROM brief_items WHERE brief IN ({briefs}) OR item IN ({items})",
                    "DELETE FROM surveys WHERE project=?",
                    f"DELETE FROM events WHERE project=? OR item IN ({items})",
                    "DELETE FROM work_items WHERE project=?",
                    "DELETE FROM briefs WHERE project=?",
                    "DELETE FROM digests WHERE project=?",
                    "DELETE FROM lessons WHERE project=?",
                    "DELETE FROM group_rules WHERE project=?",
                    "DELETE FROM stage_preferences WHERE project=?",
                    "DELETE FROM review_assignments WHERE project=?",
                    "DELETE FROM workflow_drafts WHERE project=?",
                    "UPDATE projects SET active_version=NULL WHERE id=?",
                    "DELETE FROM workflow_versions WHERE project=?",
                    "DELETE FROM projects WHERE id=?"):
            db.execute(sql,(pid,)*sql.count("?"))
        db.execute("DELETE FROM settings WHERE key LIKE 'group_of:%' AND value=?",(str(pid),))
        db.execute("DELETE FROM settings WHERE key='board_project' AND value=?",(str(pid),))
        db.execute("DELETE FROM settings WHERE key IN (?,?,?) OR key GLOB ? OR key GLOB ?",
                   (f"handoff_done:{pid}",f"handoff_partial:{pid}",f"client_todo:{pid}",
                    f"rule_hint_off:{pid}:*",f"inbox_receipt:{pid}:*"))
        store.event(db,"PROJECT",f"已删除任务组「{row['name']}」，删除前的数据备份在 {target.name}")
    pack = Path(home)/"packs"/row["flow_key"]
    if pack.is_dir():
        shutil.move(str(pack),str(backups/f"pack-{stamp}-{row['flow_key']}"))
    inbox = Path(home)/"inbox"/row["flow_key"]
    if inbox.is_dir() and not any(inbox.iterdir()):
        inbox.rmdir()
    return target


# Where a task group stands, for the selector marker, the status command and the archive check.
# key -> (label, light colour used by the selector icon)
STATES = {"ARCHIVED":("已归档","gray"),"DONE":("已完成","blue"),"NEEDS_YOU":("待你处理","red"),
          "RUNNING":("进行中","green"),"PAUSED":("已暂停","amber"),"PLANNING":("规划中","amber"),
          "FROZEN":("全部冻结","gray"),"REMOVED":("全部移出","gray"),"EMPTY":("未开始","gray")}


def group_state(db, pid):
    """{'key','label','color','detail', counts...}: one task group's overall state.

    已归档 > 待你处理（未决定事项、待确认任务书）> 规划中（只有任务书、还没有工作项）>
    已完成（所有工作项已完成或冻结，且至少完成一项）> 进行中 / 已暂停 > 未开始。"""
    row = db.execute("SELECT paused,archived FROM projects WHERE id=?",(pid,)).fetchone()
    if row is None:
        raise ValueError("这个任务组已经不存在")
    count = lambda sql: db.execute(sql,(pid,)).fetchone()[0]
    total,done,frozen,removed = db.execute("SELECT total,done,frozen,removed FROM batch_progress WHERE project=?",(pid,)).fetchone()
    facts = {"items":total,"done":done,"frozen":frozen,"removed":removed,"open":total-done-frozen,
             "decisions":count("""SELECT count(*) FROM decisions d JOIN work_items i ON i.id=d.item
                                  WHERE i.project=? AND d.resolved IS NULL"""),
             "drafts":count("SELECT count(*) FROM briefs WHERE project=? AND status='DRAFT'"),
             "planning":count("SELECT count(*) FROM briefs WHERE project=? AND status='PLANNING'"),
             "running":count("""SELECT count(*) FROM stage_runs r JOIN work_items i ON i.id=r.item
                                WHERE i.project=? AND r.status='RUNNING'"""),
             "paused":bool(row["paused"]),"archived":row["archived"]}
    progress = f"{done}/{total} 项完成"+(f"，{frozen} 项冻结" if frozen else "")
    if removed:
        progress += f"，另有 {removed} 项已移出本批"
    if row["archived"]:
        key,detail = "ARCHIVED",f"归档于 {time.strftime('%Y-%m-%d',time.localtime(row['archived']))} · {progress}"
    elif facts["decisions"] or facts["drafts"]:
        key = "NEEDS_YOU"
        detail = "，".join(x for x in (f"{facts['decisions']} 项待决定" if facts["decisions"] else "",
                                       f"{facts['drafts']} 份任务书待确认" if facts["drafts"] else "") if x)
    elif facts["planning"] and not facts["open"]:
        key,detail = "PLANNING",f"{facts['planning']} 份任务书正在规划"
    elif total and not facts["open"] and done:
        key,detail = "DONE",progress
    elif facts["open"]:
        key,detail = ("PAUSED" if row["paused"] else "RUNNING"),progress
    elif frozen or removed:
        key,detail = ("FROZEN" if frozen else "REMOVED"),progress
    else:
        key,detail = "EMPTY","还没有工作项"
    label,color = STATES[key]
    return {**facts,"key":key,"label":label,"color":color,"detail":detail}


def archive_blockers(state):
    """Why a task group cannot be archived yet; empty when it can."""
    reasons = []
    if state["running"]:
        reasons.append(f"还有 {state['running']} 个阶段正在执行")
    if state["open"]:
        reasons.append(f"还有 {state['open']} 个工作项没有完成（可先完成或冻结）")
    if state["decisions"]:
        reasons.append(f"还有 {state['decisions']} 项待决定")
    if state["drafts"] or state["planning"]:
        reasons.append(f"还有 {state['drafts']+state['planning']} 份任务书待确认或正在规划")
    if not state["done"]:
        reasons.append("还没有完成任何工作项")
    return reasons


def archive_group(db, pid):
    """Put a finished task group away: dispatch stays off and the selector hides it; nothing is deleted."""
    with store.transaction(db):
        state = group_state(db,pid)
        if state["archived"]:
            return state
        blockers = archive_blockers(state)
        if blockers:
            raise ValueError("这个任务组还不能归档：" + "；".join(blockers))
        db.execute("UPDATE projects SET archived=?,paused=1 WHERE id=?",(time.time(),pid))
        store.event(db,"PROJECT",f"任务组已归档（{state['detail']}），记录与交付都保留，可随时取消归档",pid)
    return group_state(db,pid)


def unarchive_group(db, pid, reason="已取消归档"):
    """Bring an archived task group back to the selector. Dispatch stays paused until someone turns it on."""
    if db.execute("SELECT 1 FROM projects WHERE id=?",(pid,)).fetchone() is None:
        raise ValueError("这个任务组已经不存在")
    return store.reopen_archived(db,pid,reason)

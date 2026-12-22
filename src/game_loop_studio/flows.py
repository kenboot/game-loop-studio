"""任务组的流程：读取生效流程（含任务组的阶段分工），以及校验并激活新的流程版本。"""
import hashlib
import time
from pathlib import Path

from .assignments import effective_flow
from .store import atomic_text, data_dir, event, next_due, open_decision, split_name, transaction
from .workflow import parse, stages, validate


def project_flow(db, project):
    row = db.execute("""SELECT v.source FROM workflow_versions v JOIN projects p
                        ON p.active_version=v.id WHERE p.id=?""", (project,)).fetchone()
    if not row:
        raise ValueError("任务组不存在")
    return effective_flow(db,project,parse(row[0]))


def migrate_delivery_boundary(db, home):
    """Retire active integration flows. Retain past flow versions, decisions and receipts."""
    import yaml
    from .group_policy import EVIDENCE, FILES, INTEGRATE, STANDARDS, delivery_flow
    from .production_boundary import PROJECT_SIDE
    if db.execute("SELECT 1 FROM settings WHERE key='project_side_acceptance_v1'").fetchone():
        return
    managed = (Path(home)/"packs").resolve()
    rows = db.execute("""SELECT p.id,p.path,v.source FROM projects p
                         JOIN workflow_versions v ON p.active_version=v.id""").fetchall()
    pending = False
    for pid, raw, source in rows:
        path = Path(raw).resolve()
        try:
            flow = parse(source)
            projected = delivery_flow(flow,path.parent)
            if projected == flow:
                continue
            text = yaml.safe_dump(projected, allow_unicode=True, sort_keys=False, width=200)
            write = (path.is_relative_to(managed) and path.is_file() and path.read_text("utf-8-sig") == source)
            activate(db,path,text,write=write,expected=source if write else None)
        except (ValueError,OSError) as exc:
            # A running stage or missing pack must not take down unrelated groups.
            pending = True
            with transaction(db):
                message = f"{PROJECT_SIDE} 旧流程等待迁移：{exc}"
                if not db.execute("SELECT 1 FROM events WHERE project=? AND message=?", (pid,message)).fetchone():
                    event(db,"POLICY",message,pid)
    with transaction(db):
        db.execute("UPDATE projects SET delivery_mode=? WHERE delivery_mode IS NULL OR delivery_mode=?", (FILES,INTEGRATE))
        db.execute("UPDATE projects SET done_standard=? WHERE done_standard=?", (STANDARDS[FILES],STANDARDS[INTEGRATE]))
        db.execute("UPDATE projects SET evidence_scope=? WHERE evidence_scope=?", (EVIDENCE[FILES],EVIDENCE[INTEGRATE]))
        if not pending:
            db.execute("INSERT OR IGNORE INTO settings(key,value) VALUES('project_side_acceptance_v1','1')")


def activate(db, path, source=None, write=False, expected=None):
    from . import stage_assignment
    path = Path(path).resolve()
    source = source if source is not None else path.read_text("utf-8-sig")
    legacy = None
    if stage_assignment.has_legacy(source):
        # Who works a stage belongs to the task group, not to the flow: move it there and drop it from the file.
        import yaml
        legacy = yaml.safe_load(source)
        source = stage_assignment.strip_source(source)
        write = True
    flow = validate(source, path.parent)
    from .group_policy import delivery_flow
    projected = delivery_flow(flow, path.parent)
    if projected != flow:
        import yaml
        source = yaml.safe_dump(projected, allow_unicode=True, sort_keys=False, width=200)
        flow = validate(source, path.parent)
        write = write or path.is_relative_to((data_dir(db)/"packs").resolve())
    stamp = time.time()
    digest = hashlib.sha256(source.encode()).hexdigest()
    with transaction(db):
        if expected is not None and path.read_text("utf-8-sig") != expected:
            raise ValueError("磁盘文件已改变，请重载后再保存")
        added = db.execute("""INSERT OR IGNORE INTO projects(flow_key,name,path,created,next_digest)
                      VALUES(?,?,?,?,?)""", (flow["id"],flow["name"],str(path),stamp,next_due(db,None,stamp)))
        project = db.execute("SELECT * FROM projects WHERE flow_key=?", (flow["id"],)).fetchone()
        pid = project["id"]
        if added.rowcount:
            db.execute("UPDATE projects SET delivery_mode='files' WHERE id=?", (pid,))
            db.execute("DELETE FROM settings WHERE key IN (?,?)",(f"handoff_done:{pid}",f"handoff_partial:{pid}"))
            if (data_dir(db)/"handoff"/flow["id"]).exists():
                # Re-importing a deleted flow must leave its published report at its original address.
                import uuid
                db.execute("UPDATE projects SET handoff_key=? WHERE id=?",(flow["id"]+"-"+uuid.uuid4().hex,pid))
        if not project["umbrella"]:
            db.execute("UPDATE projects SET umbrella=? WHERE id=?",(split_name(flow["name"])[0],pid))
        if added.rowcount:
            stage_assignment.seed(db,pid,path.parent)     # a pack's suggested stage assignment, written into the group
        if legacy is not None and stage_assignment.absorb(db,pid,legacy):
            event(db,"POLICY","流程里的工人分配已移到「任务组设定 → 阶段分工」与「验收指派」",pid)
        latest = db.execute("SELECT digest FROM workflow_versions WHERE id=?", (project["active_version"],)).fetchone()
        if latest and latest[0] == digest and project["path"] == str(path):
            if write and path.read_text("utf-8-sig") != source:
                atomic_text(path, source)
            return pid
        active = db.execute("SELECT * FROM work_items WHERE project=? AND status NOT IN ('DONE','FROZEN')",(pid,)).fetchall()
        running = {i["stage"] for i in active if i["status"]=="RUNNING"}
        if running:
            # A running stage keeps the definition it started with; only changes to that stage itself must wait.
            previous=db.execute("SELECT source FROM workflow_versions WHERE id=?",(project["active_version"],)).fetchone()
            def policy_free(stage):
                return {k:v for k,v in stage.items() if k not in ("review_order","worker_routes","prefer")}
            old = stages(parse(previous[0])) if previous else {}
            new = stages(flow)
            changed = sorted(sid for sid in running
                             if sid not in new or sid not in old or policy_free(old[sid])!=policy_free(new[sid]))
            if changed or project["path"]!=str(path):
                names = "、".join(old.get(sid,{}).get("name",sid) for sid in changed) or "当前阶段"
                raise ValueError(f"「{names}」正在执行，请等待本轮回件后再调整这个阶段")
        valid = stages(flow)
        for i in active:
            if i["stage"] not in valid:
                open_decision(db,i["id"],"WORKFLOW_MIGRATION",f"原阶段 {i['stage']} 已删除，请选择新的阶段")
        version = db.execute("""INSERT INTO workflow_versions(project,source,digest,created)
                                VALUES(?,?,?,?)""",(pid,source,digest,stamp)).lastrowid
        db.execute("UPDATE projects SET path=?,active_version=? WHERE id=?",(str(path),version,pid))
        if write:
            atomic_text(path,source)
        event(db,"WORKFLOW",f"已应用流程版本 {version}",pid)
    return pid

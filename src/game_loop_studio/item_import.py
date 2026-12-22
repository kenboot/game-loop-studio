"""把工作项清单导入任务组：校验、写入、建立前置依赖并按依赖排队。"""
import json
import time

from . import delivery_gate
from .dependencies import dependency_wait
from .flows import project_flow
from .publication import REPLAY, REQUIRE_WRITE
from .store import event, open_decision, reopen_archived, transaction
from .workflow import absolute_delivery, encode, entry, stages


# These are decisions and execution receipts. Importing an updated brief can replace
# its specifications, but only the workbench may create or clear these records.
RUNTIME_FIELDS = {"after_run","removed",REPLAY,"accepted_files","accepted_text","accepted_at",
                  "changed_after_acceptance","bypassed_checks"}


def import_items(db, pid, rows):
    if isinstance(rows,(dict,str,bytes)):
        raise ValueError("任务清单需要是 JSON 数组，每项填写 id 和 title")
    try:
        rows=list(rows)
    except TypeError as exc:
        raise ValueError("任务清单需要是 JSON 数组，每项填写 id 和 title") from exc
    seen = set()
    added = 0
    with transaction(db):
        flow = project_flow(db,pid)
        ids = stages(flow)
        default = entry(flow)
        for number,row in enumerate(rows,1):
            if not isinstance(row,dict):
                raise ValueError(f"第 {number} 项需要是对象")
            external, title = row.get("id"),row.get("title")
            if not isinstance(external,str) or not external.strip() or not isinstance(title,str) or not title.strip():
                raise ValueError("每个工作项需要非空 id 和 title")
            if external in seen:
                raise ValueError(f"第 {number} 项的编号 {external} 在本次清单中重复")
            seen.add(external)
            if not isinstance(row.get("group",""),str) or not isinstance(row.get("question",""),str):
                raise ValueError(f"{external} 的 group 和 question 需要是文本")
            deps = row.get("depends_on",[])
            if not isinstance(deps,list) or any(not isinstance(dep,(list,tuple)) or len(dep)!=2 or
                    not all(isinstance(part,str) for part in dep) for dep in deps):
                raise ValueError(f"{external} 的 depends_on 需要是 [任务编号, 阶段或 DONE] 的列表")
            metadata = row.get("metadata", {})
            if not isinstance(metadata,dict):
                raise ValueError("metadata 需要是对象")
            metadata = {k:v for k,v in metadata.items() if k not in RUNTIME_FIELDS}
            if REQUIRE_WRITE in metadata and type(metadata[REQUIRE_WRITE]) is not bool:
                raise ValueError(f"{external} 的 metadata.{REQUIRE_WRITE} 需要是布尔值")
            if row.get("acceptance") and "acceptance" not in metadata:
                # A list may carry acceptance criteria next to id/title; reviewers need them in metadata.acceptance.
                criteria = row["acceptance"]
                metadata = {**metadata,"acceptance":[c for c in (criteria if isinstance(criteria,list) else
                                                                 str(criteria).replace("；","\n").splitlines()) if str(c).strip()]}
            try:
                metadata = absolute_delivery(flow,metadata)
            except ValueError as exc:
                raise ValueError(f"{external}：{exc}") from exc
            priority = row.get("priority",100)
            if type(priority) is not int or not -2147483647<=priority<=2147483647:
                raise ValueError(f"{external} 的优先级必须是 32 位整数")
            stage = row.get("stage",default)
            if not isinstance(stage,str) or stage not in ids:
                raise ValueError(f"{external} 的阶段 {stage} 不存在")
            status = delivery_gate.arrival_status(flow,stage,metadata)
            values = (pid,external,title,row.get("group",""),encode(metadata),stage,status,time.time())
            inserted = db.execute("""INSERT OR IGNORE INTO work_items
                (project,external_id,title,group_name,metadata,stage,status,updated,priority) VALUES(?,?,?,?,?,?,?,?,?)""",(*values,priority))
            added += inserted.rowcount
            if not inserted.rowcount:
                current = db.execute("SELECT metadata FROM work_items WHERE project=? AND external_id=?",
                                     (pid,external)).fetchone()
                metadata.update({k:v for k,v in json.loads(current[0]).items() if k in RUNTIME_FIELDS})
                refreshed = encode(metadata)
                db.execute("""UPDATE work_items SET title=?,group_name=?,metadata=?,updated=?
                    WHERE project=? AND external_id=? AND (title!=? OR group_name!=? OR metadata!=?)""",
                    (title,values[3],refreshed,time.time(),pid,external,title,values[3],refreshed))
                if "priority" in row:
                    db.execute("UPDATE work_items SET priority=? WHERE project=? AND external_id=?",(priority,pid,external))
            elif row.get("question") and status != "DONE":
                item = db.execute("SELECT id FROM work_items WHERE project=? AND external_id=?",(pid,external)).fetchone()[0]
                open_decision(db,item,"PRESTART_QUESTION",row["question"])
        keys = dict(db.execute("SELECT external_id,id FROM work_items WHERE project=?",(pid,)))
        for row in rows:
            item = keys[row["id"]]
            db.execute("DELETE FROM dependencies WHERE item=?",(item,))
            for other, milestone in row.get("depends_on",[]):
                if other not in keys or milestone != "DONE" and milestone not in ids:
                    raise ValueError(f"{row['id']} 的依赖无效：{other} / {milestone}")
                db.execute("INSERT INTO dependencies VALUES(?,?,?)",(item,keys[other],milestone))
        cycle = db.execute("""WITH RECURSIVE trail(a,b) AS (
            SELECT item,prerequisite FROM dependencies UNION
            SELECT t.a,d.prerequisite FROM trail t JOIN dependencies d ON d.item=t.b
        ) SELECT 1 FROM trail WHERE a=b LIMIT 1""").fetchone()
        if cycle:
            raise ValueError("工作项的前置依赖形成循环")
        deliveries = {}
        for item in db.execute("SELECT id,status FROM work_items WHERE project=? AND status IN ('QUEUED','WAITING_DEPS')",(pid,)).fetchall():
            state = "WAITING_DEPS" if dependency_wait(db,item["id"],flow,deliveries) else "QUEUED"
            if state!=item["status"]:
                db.execute("UPDATE work_items SET status=? WHERE id=?",(state,item["id"]))
        event(db,"IMPORT",f"同步 {len(rows)} 项，新增 {added} 项",pid)
        if added:
            reopen_archived(db,pid,f"新增 {added} 个工作项，已取消归档")
    return added

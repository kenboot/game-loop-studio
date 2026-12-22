"""工作项之间的前置依赖：每项前置是否满足、为什么还在等。调度、导入和人工决定共用。

交付契约：一个制作类工作项（流程里有制作阶段，或工单写了交付目录）被其他工作项依赖时，它的完成必须留下交付文件。
没有任何文件的「完成」不放行下游——否则下游每一项领单后都只能各自回来问「前置的文件在哪」。"""
import json
from pathlib import Path

from . import delivery_access, delivery_gate
from .flows import project_flow
from .store import data_dir, stored_metadata
from .workflow import skip, stages

NO_FILES = "没有任何交付文件"


def expects_files(flow, metadata):
    """Whether finishing this item means files: it names a delivery folder, or its route makes something.
    `outputs: []` declares a pure decision item (a budget or scope approval) that delivers no files."""
    if metadata.get("outputs")==[]:
        return False
    if metadata.get("delivery"):
        return True
    return any(s["kind"]=="agent" and "produce" in s.get("required_capabilities",[]) and not skip(s,metadata)
               for s in stages(flow).values())


def has_deliverable(db, item_id, metadata, flow):
    """At least one file from this item: an attachment a passed run registered, or a file in its delivery folder.
    Whether registered files are still in place is the delivery gate's and the reviewers' job; this only catches an
    item that finished with nothing at all."""
    for (result,) in db.execute("""SELECT result FROM stage_runs WHERE item=? AND status='COMPLETED' AND verdict='PASS'
                                   ORDER BY id DESC""",(item_id,)):
        if any(isinstance(p,str) and p.strip() for p in json.loads(result or "{}").get("attachments",[])):
            return True
    delivery = metadata.get("delivery")
    if isinstance(delivery,str) and delivery.strip():
        verified,_ = delivery_gate.inspect(flow,metadata)
        if verified:
            return True
        try:
            root = Path(delivery).resolve()
            return any(delivery_gate.readable_file(p,root,True) for p in root.rglob("*") if p.is_file())
        except (OSError,ValueError,RuntimeError):
            return False
    return False


def missing_deliverables(db, item_id, metadata, flow, *, judged=False):
    """The reason a finished producing item does not yet count as delivered, or ''. Only items finished through the
    workbench count (a completed run, a decision someone made, or `judged`: a person signing it off right now); one
    imported as already finished elsewhere has nothing here to judge."""
    if not expects_files(flow,metadata) or has_deliverable(db,item_id,metadata,flow):
        return ""
    worked = judged or db.execute("""SELECT EXISTS(SELECT 1 FROM stage_runs WHERE item=? AND status='COMPLETED') OR
        EXISTS(SELECT 1 FROM decisions WHERE item=? AND resolved IS NOT NULL AND action!='superseded')""",
        (item_id,item_id)).fetchone()[0]
    return NO_FILES if worked else ""


def dependents(db, item_id):
    return db.execute("SELECT count(DISTINCT item) FROM dependencies WHERE prerequisite=?",(item_id,)).fetchone()[0]


def prerequisite_states(db, item, flow=None, cache=None, *, reconcile=False):
    """Yield each dependency and its actual hold reason, for dispatch and the task board."""
    cache = {} if cache is None else cache
    for dep in db.execute("""SELECT p.id,p.project,p.external_id,p.metadata,p.status,d.milestone,s.stage passed
            FROM dependencies d JOIN work_items p ON p.id=d.prerequisite
            LEFT JOIN passed_stages s ON s.item=p.id AND s.stage=d.milestone WHERE d.item=?""",(item,)):
        reason = ""
        if dep["status"]!="DONE" and dep["passed"] is None:
            reason = "等待前置 "+dep["external_id"]
        else:
            meta = stored_metadata(dep["metadata"])
            if meta is None:
                yield dep,"前置 "+dep["external_id"]+" 的工单数据异常，请修复该前置项"
                continue
            if flow is None:
                flow = project_flow(db,dep["project"])
            key = dep["id"],dep["status"]
            if key not in cache:
                try:
                    external = delivery_gate.external_delivery(flow,meta)
                    problem = delivery_gate.inspect(flow,meta)[1] if dep["status"]=="DONE" or external else ""
                    if reconcile and problem and dep["status"]=="DONE" and meta.get("accepted_files"):
                        repaired = follow_moves(db,dep,meta)
                        if repaired is not None:
                            meta = repaired
                            problem = delivery_gate.inspect(flow,meta)[1]
                    if not problem and dep["status"]=="DONE":
                        problem = missing_deliverables(db,dep["id"],meta,flow)
                except (ValueError,KeyError,TypeError,AttributeError) as exc:
                    yield dep,f"前置 {dep['external_id']} 的流程或交付记录异常：{exc}"
                    continue
                cache[key] = (external,problem)
            external,problem = cache[key]
            if external and dep["status"]!="DONE" and skip(stages(flow).get(dep["milestone"],{}),meta):
                reason = "等待前置 "+dep["external_id"]+" 完成交付"
            elif problem==NO_FILES:
                reason = f"前置 {dep['external_id']} 已完成但{NO_FILES}：请补交它的文件或重跑它的制作阶段，补齐后自动开工"
            elif (dep["milestone"]=="DONE" or dep["passed"] is None or external) and problem:
                reason = dep["external_id"]+" · "+problem
        yield dep,reason


_moves_checked = {}


def follow_moves(db, dep, metadata):
    """Return the updated record, throttling only unsuccessful scans of this database and item."""
    import time
    key = (data_dir(db),dep["id"])
    now = time.monotonic()
    if now-_moves_checked.get(key,float("-inf"))<60:
        return None
    root = delivery_access.delivery_root(metadata)
    try:
        delivery_access.check_accepted(db,dep["project"],root,{"id":-1,"external_id":"目录整理"},time.time())
    except OSError:
        return None
    current = db.execute("SELECT metadata FROM work_items WHERE id=?",(dep["id"],)).fetchone()
    if current and current[0]!=dep["metadata"]:
        return stored_metadata(current[0])
    _moves_checked[key] = now
    return None


def dependency_wait(db, item, flow=None, cache=None, *, reconcile=True):
    return next((reason for _,reason in prerequisite_states(db,item,flow,cache,reconcile=reconcile) if reason),"")


def dependencies_ready(db, item):
    return not dependency_wait(db,item)

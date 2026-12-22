import json
import os
import re
import time
from contextlib import contextmanager
from datetime import date
from pathlib import Path

from . import accounts, adapters, capabilities, delivery_access, provenance, delivery_gate, faults, inputs, publication, studio
from .run_outcome import Action, Rework, classify, rework_action
from .dependencies import dependencies_ready, dependency_wait
from .flows import project_flow
from .item_control import EXTERNAL_EVIDENCE
from .production_boundary import check_job, delivery_problem
from .store import data_dir, event, group_blocked, next_run_id, open_decision, stored_metadata, transaction
from .assignments import CODEX_LOCAL_START_ERROR,OPT_IN_BACKENDS,RERUN_LABELS,assignment_text,availability,cooldown_until,routed_only,effective_flow,is_review,ordered_review_workers,review_order,review_rank
from .workflow import absolute_delivery, encode, parse, pass_path, skip, stages, verdict


def release_dependents(db, item, now):
    """Publish satisfied milestones even when the scheduler is paused or running a single item."""
    children = db.execute("""SELECT w.id,w.project FROM dependencies d JOIN work_items w ON w.id=d.item
        WHERE d.prerequisite=? AND w.status='WAITING_DEPS'""",(item,)).fetchall()
    for child in children:
        if dependencies_ready(db,child["id"]):
            db.execute("UPDATE work_items SET status='QUEUED',updated=? WHERE id=?",(now,child["id"]))
            event(db,"READY","前置条件已满足",child["project"],child["id"])


def advance_skipped(db,item,stage,by_id,metadata,now):
    for stage in pass_path(stage,by_id):
        if stage["kind"]=="terminal" or not skip(stage,metadata):
            return stage
        db.execute("INSERT OR IGNORE INTO passed_stages VALUES(?,?)",(item["id"],stage["id"]))
        following = by_id[stage["transitions"]["PASS"]]
        db.execute("UPDATE work_items SET stage=?,updated=? WHERE id=?",(following["id"],now,item["id"]))
        event(db,"SKIP",f"满足跳过条件，进入 {following['name']}",item["project"],item["id"])


def worker_roster(db, backend=None):
    """Count each global slot once and name its owner from the same snapshot."""
    return db.execute("""WITH occupied(worker,owner) AS (
            SELECT r.worker,'任务组 #'||p.id||' '||p.name||' · '||i.external_id||'（运行 #'||r.id||'）'
            FROM stage_runs r JOIN work_items i ON i.id=r.item JOIN projects p ON p.id=i.project
            WHERE r.status='RUNNING'
            UNION ALL
            SELECT e.worker,COALESCE((SELECT '任务组 #'||p.id||' '||p.name||' · 任务书规划 #'||b.id
                FROM briefs b JOIN projects p ON p.id=b.project WHERE b.planning_execution=e.id),
                '试调用 #'||e.id)
            FROM executions e WHERE e.run IS NULL AND e.finished IS NULL AND e.updated>?
        ), usage AS (
            SELECT worker,count(*) busy,group_concat(owner,'、') busy_sources FROM occupied GROUP BY worker
        )
        SELECT w.*,COALESCE((SELECT max(r.id) FROM stage_runs r WHERE r.worker=w.id),0) last_run,
            COALESCE(usage.busy,0) busy,COALESCE(usage.busy_sources,'') busy_sources
        FROM workers w LEFT JOIN usage ON usage.worker=w.id WHERE (? IS NULL OR backend=?) AND backend!='gemini'
        ORDER BY CASE role WHEN 'PRIMARY' THEN 0 WHEN 'BACKUP' THEN 1 ELSE 2 END,priority,id""",
        (time.time()-900,backend,backend)).fetchall()


def workspace_key(path):
    return "workspace:"+os.path.normcase(str(Path(path).resolve()))


def write_scope(item,stage,flow):
    """The directory a run of this stage writes. A plain writable workspace is narrowed to the item's own delivery
    folder when that folder lies inside it, so different items can work side by side; git workspaces (a shared
    automation worktree and its commits) and stages that declare lock_scope: workspace keep the whole directory."""
    space = flow.get("workspaces",{}).get(stage.get("workdir"))
    if not space:
        return None
    root = Path(space["path"]).resolve()
    if space.get("git_write") or stage.get("lock_scope")=="workspace":
        return root
    metadata = absolute_delivery(flow,item["metadata"] if isinstance(item["metadata"],dict) else json.loads(item["metadata"] or "{}"))
    from .inputs import delivery_of
    delivery = delivery_of(metadata)          # metadata.delivery, else the output path the instruction names
    if isinstance(delivery,str) and delivery.strip():
        target = Path(delivery).resolve()
        if target!=root and target.is_relative_to(root):
            return target
    return root


def resource_keys(item,stage,flow,worker):
    keys = {f"item:{item['id']}"}
    names = stage.get("locks",[]) + json.loads(worker["locks"])
    if stage.get("workdir"):
        scope = write_scope(item,stage,flow)
        if scope is not None:
            keys.add(workspace_key(scope))
        else:
            names.append("workspace:"+stage["workdir"])
    for name in names:
        key = name.replace("{{item.id}}",str(item["id"]))
        if key.startswith("workspace:"):
            label = key.partition(":")[2]
            space = flow.get("workspaces",{}).get(label)
            key = workspace_key(space["path"]) if space else f"workspace:{item['project']}:{label}"
        keys.add(key)
    return keys


def lock_conflict(keys,locked):
    """The held lock that blocks these keys, or None. Directory locks nest: a lock on a folder also covers
    everything inside it, so a whole-workspace run and a run in one delivery folder of it never overlap."""
    for key in keys:
        if key in locked:
            return key
        if not key.startswith("workspace:") or not os.path.isabs(key[10:]):
            continue
        mine = key[10:].rstrip("\\/")+os.sep
        for held in locked:
            if held.startswith("workspace:") and os.path.isabs(held[10:]):
                theirs = held[10:].rstrip("\\/")+os.sep
                if mine.startswith(theirs) or theirs.startswith(mine):
                    return held
    return None


def route_matches(worker,stage,metadata,*,pinned=None):
    """Apply the review roster, then allow explicit item pins and the group's automatic routing."""
    from .stage_assignment import rank
    if isinstance(worker,str):
        return worker not in OPT_IN_BACKENDS or any(entry["worker"]==worker for entry in stage.get("prefer") or [])
    if is_review(stage) and review_order(stage):
        return review_rank(stage,worker) is not None
    return worker["id"]==pinned or not routed_only(worker) or rank(stage,worker,metadata) is not None


def preference_order(stage,workers,metadata,scores=None,project=None):
    """Preferred workers first (in the group's order), then everyone else by role, priority and fairness."""
    from .stage_assignment import rank
    def key(w):
        r = rank(stage,w,metadata)
        learned = -scores.get((project,stage["id"],w["id"]),0.5) if scores else 0
        return (r is None,r or 0,w["role"]!="PRIMARY",w["priority"],learned,w["last_run"],w["id"])
    return sorted(workers,key=key)


def recent_launch_failures(db,project,now):
    """Prefer healthy workers inside the stage's permitted roster, including for review."""
    rows = db.execute("""SELECT r.stage,r.worker FROM stage_runs r
        JOIN projects p ON p.active_version=r.version
        JOIN workers w ON w.id=r.worker AND w.account IS r.claimed_account
        WHERE p.id=? AND r.finished>=? AND (r.status IN ('LAUNCH_ERROR','TOOL_DENIED')
            OR (r.status='COMPLETED' AND r.verdict IN ('PASS','REWORK')))
        AND NOT (r.dispatch_mode='single' AND r.status='LAUNCH_ERROR' AND r.summary LIKE ?)
        AND (r.claimed_pool!='' OR r.claimed_label='')
        GROUP BY r.stage,r.worker
        HAVING max(CASE WHEN r.status IN ('LAUNCH_ERROR','TOOL_DENIED') THEN r.finished ELSE 0 END)
             > max(CASE WHEN r.status='COMPLETED' THEN r.finished ELSE 0 END)""",(project,now-86400,CODEX_LOCAL_START_ERROR+"%"))
    return set(map(tuple,rows))


def stage_item_pin(stage, workers, pinned):
    """The item's pin applies only in stages that use it and can run that kind of worker."""
    if pinned is None or not stage.get("use_item_pin",not is_review(stage)):
        return None
    owner = next((worker for worker in workers if worker["id"]==pinned),None)
    if owner is not None and (owner["backend"]=="script")!=(stage["kind"]=="script"):
        return None
    return pinned


def pending_rerun(db,item,stage,workers,requested,origin):
    """An item pin set since the last dispatch gets the next applicable claim, including on older queues."""
    if requested is not None and (origin or "").startswith("auto_") and stage_item_pin(stage,workers,item["pinned"]) is not None:
        # An automatic retry is queued by the previous run's receipt. A PIN after its DISPATCH
        # hasn't had a chance to run yet, even if the operator chose the same worker again.
        last = db.execute("""SELECT kind FROM events WHERE item=? AND kind IN ('PIN','DISPATCH')
                             ORDER BY id DESC LIMIT 1""",(item["id"],)).fetchone()
        if last and last["kind"]=="PIN":
            return None,None
    return requested,origin


def find_worker(item,stage,flow,workers,locked,now,*,requested=None,origin="rerun",worker_backend=None,
                scores=None,launch_failures=(),limits=None):
    from .acceptance_gate import blocked
    gate = blocked(item,stage,flow)
    if gate:
        return None,set(),gate          # no criteria, nothing for a reviewer to judge against: fix before work starts
    if publication.replay_request(item,stage):
        for worker in workers:
            if (worker["backend"]=="script" and worker_backend in (None,"script")
                    and not availability(worker,now)):
                keys = resource_keys(item,stage,flow,worker)
                if not lock_conflict(keys,locked):
                    return worker,keys,""
                return None,set(),"等待本项交付目录释放"
        return None,set(),"等待本地脚本工人重新发布"
    from .inputs import waiting
    held = waiting(item,stage,flow)
    if held and (requested is None or origin!="rerun"):
        return None,set(),held          # inputs not there yet: wait quietly, start by itself once they arrive
    required = set(stage.get("required_capabilities",[]))
    pinned = stage_item_pin(stage,workers,item["pinned"])
    if worker_backend is not None:
        workers = [w for w in workers if w["backend"]==worker_backend]
    ordered = is_review(stage) and bool(review_order(stage))
    if requested is not None:
        workers = [w for w in workers if w["id"]==requested]
        if not workers:
            return None,set(),"本次指定的工人不在可选名单中"
        pinned = None
    elif ordered:
        workers = ordered_review_workers(stage,workers)
    elif scores or stage.get("prefer"):
        # The group's preferences first; learned routing (opt-in) breaks ties among equal role and priority.
        workers = preference_order(stage,workers,item["metadata"],scores,item["project"])
    if requested is None and stage["kind"]=="agent" and launch_failures:
        workers = sorted(workers,key=lambda w:(stage["id"],w["id"]) in launch_failures)
    reasons = []
    if requested is None and pinned is None and limits:
        # A worker that said it cannot do what this stage needs (listen to audio, say), in any group, is left out
        # while someone else could take it; with nobody else it still runs, and its answer goes to a person.
        gaps = {w["id"]:gap for w in workers if (gap:=capabilities.applies(limits.get(w["id"]),stage,item))}
        if gaps and any(w["id"] not in gaps and able(w,stage,item["metadata"],required) for w in workers):
            reasons = [w["name"]+" "+capabilities.cannot(gaps[w["id"]]["capability"]) for w in workers if w["id"] in gaps]
            workers = [w for w in workers if w["id"] not in gaps]
    skipped = set()
    missing = set()
    opt_in = []      # capable workers left out only because they take explicitly routed stages
    for w in workers:
        if pinned is not None and w["id"]!=pinned:
            skipped.add("pin")
            continue
        if (stage["kind"]=="script")!=(w["backend"]=="script"):
            if requested is not None:
                return None,set(),w["name"]+" 的类型与本阶段不符"
            skipped.add("kind")
            continue
        if requested is None and not route_matches(w,stage,item["metadata"],pinned=pinned):
            # An explicit 「指定工人重跑」 overrides the stage assignment; capability and availability still apply.
            skipped.add("route")
            if pinned is None and w["role"]!="DISABLED" and required.issubset(json.loads(w["tags"])):
                opt_in.append(w["name"])   # 「编辑工人 → 身份与能力」或「任务组设定 → 阶段分工」可以放开
            continue
        if problem := adapters.stage_problem(adapters.get(w["backend"]),stage):
            reasons.append(w["name"]+" "+problem)
            continue
        lacking = required.difference(json.loads(w["tags"]))
        if lacking:
            if requested is not None or pinned is not None:
                prefix = NO_MATCH if pinned is not None else ""
                return None,set(),prefix+w["name"]+" 缺少能力 "+"、".join(sorted(lacking))
            skipped.add("caps")
            missing.update(lacking)
            continue
        reason = availability(w,now)
        if not reason:
            keys = resource_keys(item,stage,flow,w)
            if (stage["id"],w["id"]) in launch_failures:
                keys.add(f"environment-retry:{item['project']}:{stage['id']}:{w['id']}")
            held = lock_conflict(keys,locked)
            if held is None:
                return w,keys,""
            reason = ("等待目录 "+held[10:]+" 释放（另一项正在写）" if held.startswith("workspace:")
                      else "正在用一项任务验证工人恢复情况" if held.startswith("environment-retry:")
                      else "等待本项上一轮结束" if held.startswith("item:") else "等待工作区或工具释放")
        reasons.append(w["name"]+" "+reason)
    note = ("；"+"、".join(opt_in)+" 只接阶段分工里指定给它的阶段") if opt_in else ""
    return None,set(),("、".join(reasons) or unmatched_reason(stage,pinned,skipped,missing))+note


def able(w, stage, metadata, required, *, pinned=None):
    """Whether this worker could take the stage at all, busy or cooling aside."""
    return (w["role"]!="DISABLED" and not w["auth_error"] and (stage["kind"]=="script")==(w["backend"]=="script")
            and route_matches(w,stage,metadata,pinned=pinned) and not accounts.needs_account(w)
            and not adapters.stage_problem(adapters.get(w["backend"]),stage)
            and required.issubset(json.loads(w["tags"])))


def unmatched_reason(stage,pinned,skipped,missing):
    """Explain a structural mismatch in words the operator can act on."""
    kind = "本地脚本" if stage["kind"]=="script" else "模型"
    if pinned is not None:
        return NO_MATCH+"指定工人不满足本阶段条件，可在详情中改为自动匹配"
    if "caps" in skipped:
        return NO_MATCH+f"没有{kind}工人具备能力 "+"、".join(sorted(missing))
    if "route" in skipped:
        return NO_MATCH+"具备能力的工人都只接指定给它的阶段，可在「任务组设定 → 阶段分工」点名，或在工人设置里放开"
    return NO_MATCH+f"没有{kind}工人"


NO_MATCH = "缺少匹配工人："


def learned_scores(db):
    row = db.execute("SELECT value FROM settings WHERE key='learned_routing'").fetchone()
    if not row or row[0]!="1":
        return None
    from .insights import stage_scores
    return stage_scores(db)


@delivery_access.preview_deliveries()
def rerun_options(db,item,stage,flow):
    """Explain the exact worker checks used for an explicitly requested claim."""
    locked = {r[0] for r in db.execute("SELECT key FROM resource_locks")}
    now = time.time()
    return [(w,find_worker(item,stage,flow,[w],locked,now,requested=w["id"])[2])
            for w in worker_roster(db)]


def current_rerun_worker(db,item,stage,requested,origin):
    if requested is None or origin=="rerun":
        return requested,""
    review = is_review(stage)
    skipped = ()
    if not review:
        current = next((w for w in worker_roster(db) if w["id"]==requested),None)
        if current is not None and able(current,stage,item["metadata"],set(stage.get("required_capabilities",[]))):
            return requested,""
        skipped = (requested,)
    if origin in ("auto_write_retry","auto_capability"):
        previous = db.execute("SELECT worker FROM stage_runs WHERE item=? AND stage=? ORDER BY id DESC LIMIT 1",
                              (item["id"],stage["id"])).fetchone()
        if previous:
            skipped += (previous["worker"],)
    # A queued automatic retry may outlive changes to workers and the group's stage assignments.
    replacement = failover_worker(db,item,stage,origin,skip_workers=skipped)
    if replacement:
        return replacement["id"],""
    return None,("当前验收名单没有其他可接手的工人，请检查验收指派或人工处理" if review else
                 "当前阶段没有其他可自动重派的工人，请检查阶段分工或指定本次重跑的工人")


def holds(db, now):
    """Items waiting out an environment fault: {item: (until, cause)}."""
    return {r[0]:(r[1],r[2]) for r in db.execute("SELECT item,until,reason FROM item_holds WHERE until>?",(now,))}


GROUP_WINDOW = 1800          # seconds in which environment answers of one group's items are read together
GROUP_ITEMS = 3              # distinct items, from at least two workers, stopped the same way: the group, not a worker
DELIVERY_ITEMS = 2           # folder grants refused across distinct items and workers


def block_group(db, pid, iid, stage, cause, now, fault):
    """Stop the whole group with one decision, instead of one decision per item and a rest for every worker.

    For a cause that is the same for every item, such as a delivery folder no worker may write: another worker or
    another run gives the same answer. Dispatch of the group pauses; per-item decisions with an environment cause
    fold into this one; workers rested for it come back for the other groups."""
    if not group_blocked(db,pid):
        waiting = db.execute("SELECT count(*) FROM work_items WHERE project=? AND status NOT IN ('DONE','FROZEN')",
                             (pid,)).fetchone()[0]
        check = ("修好制作工作区或交付目录的写权限后复查交付目录。" if fault[0]=="$.delivery_fault" else
                 "请先用报错工人的运行环境复测失败的命令或工具。")
        question = (f"「{stage.get('name',stage['id'])}」整组受阻：{cause}\n"
                    f"已暂停本组派单，尚有 {waiting} 项未完成。{check}通过后可继续本组派单。")
        open_decision(db,iid,"GROUP_BLOCKED",question,"BLOCKED")
        event(db,"GROUP_BLOCKED",f"整组暂停派单：{cause}",pid,iid)
    folded = db.execute("""SELECT d.id,d.item FROM decisions d JOIN work_items i ON i.id=d.item
        WHERE i.project=? AND d.item!=? AND d.resolved IS NULL AND d.reason='STAGE_BLOCKED' AND d.question LIKE ?
        AND (SELECT json_extract(r.result,?) FROM stage_runs r WHERE r.item=d.item AND r.stage=?
             ORDER BY r.id DESC LIMIT 1)=?""",
        (pid,iid,f"连续 {faults.ANSWER_LIMIT} 次因运行环境受阻%",fault[0],stage["id"],fault[1])).fetchall()
    for decision,item in folded:
        db.execute("UPDATE decisions SET resolved=?,action='group_blocked',notes='并入整组受阻' WHERE id=?",(now,decision))
        db.execute("UPDATE work_items SET status='QUEUED',summary='等待整组受阻项修复',updated=? WHERE id=?",(now,item))
    db.execute("""DELETE FROM item_holds WHERE item IN (SELECT i.id FROM work_items i JOIN stage_runs r ON r.item=i.id
        WHERE i.project=? AND r.stage=? AND json_extract(r.result,?)=?)""",(pid,stage["id"],*fault))
    db.execute("""UPDATE workers SET cooldown=0,error='' WHERE (error LIKE ? OR error LIKE '工具权限受限：%')
        AND id IN (SELECT r.worker FROM stage_runs r JOIN work_items i ON i.id=r.item
                   WHERE i.project=? AND r.stage=? AND r.finished>=? AND json_extract(r.result,?)=?)
        AND (?='$.delivery_fault' OR error=?)""",
        (faults.ANSWER_PREFIX+"%",pid,stage["id"],now-GROUP_WINDOW,*fault,fault[0],faults.ANSWER_PREFIX+str(fault[1])))
    if not db.execute("SELECT paused FROM projects WHERE id=?",(pid,)).fetchone()[0]:
        db.execute("UPDATE projects SET paused=1 WHERE id=?",(pid,))
        event(db,"CONTROL","已暂停派单（整组受阻）",pid)


def group_fault(db, job, cause, delivery, now):
    """True when an environment answer is the group's problem rather than the worker's or the item's; the group
    then stops with one decision (see block_group). `delivery`: the answer says the item's delivery folder refused."""
    i, stage, run = job["item"],job["stage"],job["run"]
    iid, pid, sid = i["id"],i["project"],stage["id"]
    db.execute("""UPDATE stage_runs SET result=json_set(coalesce(result,'{}'),'$.environment_fault',?,'$.delivery_fault',?)
                  WHERE id=?""",(cause,1 if delivery else 0,run))
    fault = ("$.delivery_fault",1) if delivery else ("$.environment_fault",cause)
    if stopped := group_blocked(db,pid):
        # Runs already in flight can still report independent faults while the group is paused.
        original = db.execute("""SELECT json_extract(r.result,?) FROM stage_runs r JOIN decisions d ON d.item=r.item
            WHERE d.id=? AND r.stage=? ORDER BY r.id DESC LIMIT 1""",(fault[0],stopped[0],sid)).fetchone()
        if original and original[0]==fault[1]:
            event(db,"ENVIRONMENT",f"本组整组受阻尚未处理（{cause}），本项回到队列，修好后随本组恢复",pid,iid)
            return True
        return False
    resumed = db.execute("""SELECT max(d.resolved) FROM decisions d JOIN work_items i ON i.id=d.item
        WHERE i.project=? AND d.reason='GROUP_BLOCKED'""",(pid,)).fetchone()[0] or 0
    since = max(now-GROUP_WINDOW,resumed)

    def spread():
        return db.execute("""SELECT count(DISTINCT r.item),count(DISTINCT r.worker) FROM stage_runs r
            JOIN work_items i ON i.id=r.item WHERE i.project=? AND r.stage=? AND r.finished>=?
            AND json_extract(r.result,?)=?""",(pid,sid,since,*fault)).fetchone()
    if delivery:
        if delivery_access.problem(job["flow"],stage,i["metadata"],fresh=True):
            # This computer's account cannot write it either: the item waits quietly before dispatch until the folder
            # is fixed (inputs.waiting), and the task board lists it. Not the worker's fault, not a decision.
            event(db,"ENVIRONMENT",f"本机账户也写不进本项交付目录（{cause}），本项等目录可写后自动开工",pid,iid)
            return True
        items,workers = spread()
        if items>=DELIVERY_ITEMS and workers>=2:
            block_group(db,pid,iid,stage,
                        f"{items} 个工作项的工人都报告写不进各自的交付目录（最近一次：{cause}）。这台电脑的账户能写这些目录，"
                        "说明工人的沙箱没有拿到写权限：请在「流程编排」确认制作阶段的工作区包含交付目录",now,fault)
            return True
        return False
    items,workers = spread()
    if items>=GROUP_ITEMS and workers>=2:
        block_group(db,pid,iid,stage,
                    f"同一阶段已有 {items} 个工作项、{workers} 个工人报告相同的运行环境故障：{cause}",now,fault)
        return True
    return False


def environment_answer(db, job, cause, result, now, *, delivery=False):
    """A worker or script answered that its environment, not the work, stopped this stage (see faults).

    Returns False once it has happened ANSWER_LIMIT times in a row on this item and stage: then a person is asked.
    `delivery`: the item's own delivery folder refused the write. That says nothing about the worker, so it is not
    rested; the item goes back to the queue."""
    i, w, stage, run = job["item"],job["worker"],job["stage"],job["run"]
    iid, pid, sid = i["id"],i["project"],stage["id"]
    db.execute("UPDATE stage_runs SET result=json_set(coalesce(result,'{}'),'$.environment_fault',?) WHERE id=?",(cause,run))
    streak = 0
    for row in db.execute(f"""SELECT result FROM stage_runs WHERE item=? AND stage=? AND id<=? AND started>={HUMAN_SINCE}
            ORDER BY id DESC LIMIT ?""",(iid,sid,run,iid,faults.ANSWER_LIMIT)):
        if not json.loads(row[0] or "{}").get("environment_fault"):
            break
        streak += 1
    if streak>=faults.ANSWER_LIMIT:
        db.execute("DELETE FROM item_holds WHERE item=?",(iid,))
        return False
    if stage["kind"]=="agent" and delivery:
        event(db,"ENVIRONMENT",f"{w['name']} 报告写不进本项交付目录（{cause}），不暂缓该工人，本项回到队列重试",pid,iid)
    elif stage["kind"]=="agent":
        # That worker's setup is broken: rest it and let another capable worker take the item now.
        delay = rest_for_environment(db,w["id"],faults.ANSWER_PREFIX+cause,now,run)
        event(db,"ENVIRONMENT",f"{w['name']} 报告运行环境故障（{cause}），暂缓该工人 {delay//60} 分钟，本项回到队列由其他工人接手",pid,iid)
    else:
        # A local tool (Blender, Godot…) failed on this computer: try again shortly, it is often transient.
        delay = ENVIRONMENT_RETRY*2**(streak-1)
        db.execute("INSERT OR REPLACE INTO item_holds(item,until,reason) VALUES(?,?,?)",(iid,now+delay,cause))
        event(db,"AUTO",f"「{stage['name']}」遇到本机运行环境故障（{cause}），{max(1,delay//60)} 分钟后自动重试",pid,iid)
    return True


def capability_gap(db, job, gap, summary, reason, conclusion, message, now):
    """Record what the worker cannot do, for every group, and hand the stage to a worker who can."""
    i, w, stage, run = job["item"],job["worker"],job["stage"],job["run"]
    iid, pid = i["id"],i["project"]
    name = capabilities.cannot(gap)
    capabilities.record(db,w,gap,summary,stage,i,now)
    db.execute("UPDATE stage_runs SET result=json_set(coalesce(result,'{}'),'$.capability_gap',?) WHERE id=?",(gap,run))
    alternative = failover_worker(db,i,stage,"auto_capability",skip_workers=(w["id"],))
    if alternative:
        auto_route(db,i,stage,alternative,reason,"auto_capability",
                   f"{w['name']} {name}，「{stage['name']}」改由 {alternative['name']} 接手；"
                   f"以后各任务组需要这种能力的阶段，有别的工人能接时不再派给 {w['name']}（不暂缓它接其他工作）")
    else:
        open_decision(db,iid,reason,f"{w['name']} {name}，没有别的工人能接「{stage['name']}」。"
                      f"可以在工人设置里启用一个具备这种能力的工人后点「重跑本阶段」，或亲自完成这一步后按人工判断通过。"
                      f"工人说明：{message}",conclusion)


ENVIRONMENT_RETRY = 120       # first wait before a script stage stopped by its environment runs again; doubles


@delivery_access.preview_deliveries()
def project_queue(db,project,flow,items,now=None):
    """Projected polling order within the project. No claims, transitions or lock changes."""
    candidates = sorted((i for i in items if i["project"]==project and i["status"] in ("QUEUED","WAITING_DEPS")),
                        key=lambda i:(i["priority"],i["id"]))
    if not candidates:
        return {}
    now = time.time() if now is None else now
    by_id = stages(flow)
    roster = worker_roster(db)
    scores = learned_scores(db)
    launch_failures = recent_launch_failures(db,project,now)
    gaps = capabilities.limits(db,now)
    locked = {r[0] for r in db.execute("SELECT key FROM resource_locks")}
    requests = {(r["item"],r["stage"]):(r["worker"],r["origin"]) for r in db.execute("""SELECT q.* FROM rerun_requests q
                JOIN work_items i ON i.id=q.item WHERE i.project=?""",(project,))}
    queue = {}
    deliveries = {}
    rank = 0
    held = holds(db,now)
    group_stop = group_blocked(db,project)
    for i in candidates:
        sid = i["stage"]
        requested,origin = requests.get((i["id"],sid),(None,None))
        reason = ""
        position = None
        worker = None
        try:
            reason = (f"整组受阻，等待复查（决定 #{group_stop[0]}）" if group_stop else
                      dependency_wait(db,i["id"],flow,deliveries,reconcile=False))
            if not reason and i["id"] in held:
                until,cause = held[i["id"]]
                reason = f"运行环境故障（{cause}），{time.strftime('%H:%M',time.localtime(until))} 自动重试"
            if not reason and sid not in by_id:
                reason = "等待选择阶段"
            elif not reason:
                stage = by_id[sid]
                metadata = absolute_delivery(flow,json.loads(i["metadata"]))
                check_job(data_dir(db),flow,stage,metadata)
                requested,origin = pending_rerun(db,i,stage,roster,requested,origin)
                if requested is None and not publication.replay_request(i,stage):
                    stage = next(node for node in pass_path(stage,by_id) if node["kind"]=="terminal" or not skip(node,metadata))
                sid = stage["id"]
                if stage["kind"] in ("human_gate","terminal"):
                    checkpoint = delivery_gate.awaiting_confirmation(db,i["id"],metadata) if stage["kind"]=="terminal" else ""
                    reason = delivery_gate.before_gate(flow,stage,metadata,pending_signoff=bool(checkpoint) or stage["kind"]=="human_gate") or (
                        "转人工签收" if stage["kind"]=="human_gate" else
                        f"等待项目方{delivery_gate.CHECKPOINT}" if checkpoint
                        else "登记完成")
                else:
                    rank+=1
                    position=rank
                    requested,reason = current_rerun_worker(db,i,stage,requested,origin)
                    reason = reason or inputs.review_wait(db,i,stage)
                    if not reason:
                        worker,_,reason=find_worker(i,stage,flow,roster,locked,now,requested=requested,origin=origin,scores=scores,
                                                   launch_failures=launch_failures,limits=gaps)
        except (ValueError,KeyError,TypeError,AttributeError) as exc:
            reason = f"工单或流程数据异常：{exc}"
        queue[i["id"]] = (position,sid,worker["name"] if worker else None,reason)
    return queue


@contextmanager
def claim_candidate(db,row):
    try:
        with transaction(db):
            yield
    except (ValueError,KeyError,TypeError,AttributeError) as exc:
        # No run/lock/quota from a partially prepared claim may survive.
        message = f"无法派发 {row['external_id']} 的 {row['stage']} 阶段：{exc}。请核对工单或流程后重跑。"
        open_decision(db,row["id"],"EXEC_ERROR",message)
        event(db,"DECISION",message,row["project"],row["id"])


def claim(db, now=None, *, item_id=None, worker_backend=None):
    # Skip the writer lock when all enabled groups are empty. Recheck inside the claim transaction.
    if item_id is None and not db.execute("""SELECT 1 FROM work_items i JOIN projects p ON p.id=i.project
        WHERE i.status IN ('QUEUED','WAITING_DEPS') AND p.paused=0 AND p.archived IS NULL
        AND p.active_version IS NOT NULL AND p.id NOT IN (SELECT project FROM open_group_stops) LIMIT 1""").fetchone():
        return None
    now = time.time() if now is None else now
    with transaction(db):
        items = db.execute("""SELECT i.*,p.active_version,p.delivery_mode,p.path,v.source,q.worker requested_worker,q.origin
            FROM work_items i JOIN projects p ON i.project=p.id JOIN workflow_versions v ON p.active_version=v.id
            LEFT JOIN rerun_requests q ON q.item=i.id AND q.stage=i.stage
            WHERE p.archived IS NULL AND p.id NOT IN (SELECT project FROM open_group_stops)
            AND ((? IS NULL AND p.paused=0) OR i.id=?)
            AND i.status IN ('QUEUED','WAITING_DEPS') ORDER BY i.priority,i.id""",(item_id,item_id)).fetchall()
        if not items:
            return None
        today = date.fromtimestamp(now).isoformat()
        db.execute("UPDATE workers SET used=0,usage_day=? WHERE usage_day!=?",(today,today))
        workers = worker_roster(db)
        deliveries = {}
        scores = learned_scores(db)
        launch_failures = {}
        gaps = capabilities.limits(db,now)
        locked = {r[0] for r in db.execute("SELECT key FROM resource_locks")}
        held = holds(db,now)
        flows_by_project = {}
        for row in items:
            i = dict(row)
            iid, pid = i["id"], i["project"]
            if item_id is None and iid in held:
                continue                    # waiting out an environment fault; a person running it directly may go now
            with claim_candidate(db,row):
                if pid not in flows_by_project:
                    raw_flow = parse(i["source"])
                    flow = effective_flow(db,pid,raw_flow)
                    flows_by_project[pid] = raw_flow,flow,stages(flow)
                raw_flow,flow,by_id = flows_by_project[pid]
                if i["stage"] not in by_id:
                    question = f"原阶段 {i['stage']} 已删除，请选择新的阶段"
                    open_decision(db,iid,"WORKFLOW_MIGRATION",question)
                    event(db,"DECISION",question,pid,iid)
                    continue
                waiting = dependency_wait(db,iid,raw_flow,deliveries)
                if waiting:
                    if i["status"] != "WAITING_DEPS":
                        db.execute("UPDATE work_items SET status='WAITING_DEPS',updated=? WHERE id=?",(now,iid))
                        event(db,"WAITING_DEPS",waiting,pid,iid)
                    continue
                if i["status"] == "WAITING_DEPS":
                    db.execute("UPDATE work_items SET status='QUEUED',updated=? WHERE id=?",(now,iid))
                    event(db,"READY","前置条件已满足",pid,iid)
                stage = by_id[i["stage"]]
                metadata = absolute_delivery(flow,json.loads(i["metadata"]))
                check_job(data_dir(db),flow,stage,metadata)
                requested = i.pop("requested_worker")
                origin = i.pop("origin")
                if requested is not None:
                    requested,origin = pending_rerun(db,i,stage,workers,requested,origin)
                    if requested is None:
                        db.execute("DELETE FROM rerun_requests WHERE item=?",(iid,))
                        event(db,"CONTROL",f"「{stage['name']}」按最新指定工人排队，已取消先前的自动换人安排",pid,iid)
                if requested is None and not publication.replay_request(i,stage):
                    stage = advance_skipped(db,i,stage,by_id,metadata,now)
                sid, kind = stage["id"], stage["kind"]
                if kind in ("human_gate","terminal"):
                    asked = delivery_gate.awaiting_confirmation(db,iid,metadata) if kind=="terminal" else ""
                    waiting = delivery_gate.before_gate(flow,stage,metadata,pending_signoff=bool(asked) or kind=="human_gate")
                    if waiting:
                        if waiting!=i["summary"]:
                            db.execute("UPDATE work_items SET summary=?,updated=? WHERE id=?",(waiting,now,iid))
                            event(db,"WAITING_DELIVERY",waiting,pid,iid)
                        continue
                if kind == "terminal" and asked:
                    question = delivery_gate.checkpoint_question(asked)
                    open_decision(db,iid,"STAGE_NEED_HUMAN",question)
                    event(db,"DECISION",question,pid,iid)
                    continue
                if kind == "terminal":
                    db.execute("UPDATE work_items SET status='DONE',updated=? WHERE id=?",(now,iid))
                    delivery_access.remember_accepted(db,iid)
                    event(db,"DONE","流程已完成",pid,iid)
                    release_dependents(db,iid,now)
                    continue
                if kind == "human_gate":
                    from .group_policy import gate_question
                    question = gate_question(db,pid,stage.get("question",stage["name"]))
                    open_decision(db,iid,"STAGE_NEED_HUMAN",question)
                    event(db,"DECISION",question,pid,iid)
                    continue
                requested,issue = current_rerun_worker(db,i,stage,requested,origin)
                if issue:
                    reason = "REWORK_LIMIT" if origin=="auto_switch" else "EXEC_ERROR"
                    open_decision(db,iid,reason,issue)
                    event(db,"DECISION",issue,pid,iid)
                    continue
                if inputs.review_wait(db,i,stage):
                    continue
                if pid not in launch_failures:
                    launch_failures[pid] = recent_launch_failures(db,pid,now)
                w,keys,_ = find_worker(i,stage,flow,workers,locked,now,requested=requested,origin=origin,
                                       worker_backend=worker_backend,scores=scores,
                                       launch_failures=launch_failures[pid],limits=gaps)
                if w:
                    attempt = db.execute("SELECT count(*)+1 FROM stage_runs WHERE item=? AND stage=?",(iid,sid)).fetchone()[0]
                    run = next_run_id(db)
                    db.execute("""INSERT INTO stage_runs(id,item,version,stage,worker,attempt,status,started,dispatch_mode)
                                  VALUES(?,?,?,?,?,?,'RUNNING',?,?)""",(run,iid,i["active_version"],sid,w["id"],attempt,
                                  now,"single" if item_id is not None else "auto"))
                    db.executemany("INSERT INTO resource_locks VALUES(?,?,?)",[(k,run,now+60) for k in keys])
                    db.execute("UPDATE workers SET used=used+1 WHERE id=?",(w["id"],))
                    if is_review(stage):
                        roster=worker_roster(db)
                        pos=review_rank(stage,w)
                        policy=assignment_text(stage,roster)
                        cause=[]
                        for other in roster:
                            rank=review_rank(stage,other)
                            if requested is None and pos and rank is not None and rank<pos:
                                _,_,reason=find_worker(i,stage,flow,[other],locked,now,limits=gaps)
                                if reason:
                                    cause.append(reason if reason.startswith(other["name"]+" ") else other["name"]+" "+reason)
                                elif (sid,other["id"]) in launch_failures[pid]:
                                    cause.append(other["name"]+" 在此阶段有执行环境故障，优先使用可用备选")
                        method=RERUN_LABELS[origin] if origin else "单项指定" if worker_backend else "备选接手" if pos else ""
                        note=policy+"　实际签收 "+w["name"]+(f"（{method}）" if method else "")+("　"+"、".join(cause) if cause else "")
                        db.execute("UPDATE stage_runs SET assignment=? WHERE id=?",(note,run))
                        event(db,"REVIEW_ASSIGN",note,pid,iid)
                    elif origin:
                        db.execute("UPDATE stage_runs SET assignment=? WHERE id=?",(RERUN_LABELS[origin]+" · "+w["name"],run))
                    db.execute("DELETE FROM rerun_requests WHERE item=?",(iid,))
                    db.execute("UPDATE work_items SET status='RUNNING',updated=? WHERE id=?",(now,iid))
                    label = accounts.label_of(db,w) if w["backend"]!="script" else "本地脚本"
                    pool = accounts.claimed_pool(w)
                    db.execute("UPDATE stage_runs SET claimed_account=?,claimed_label=?,claimed_pool=? WHERE id=?",
                               (w["account"],label,pool,run))
                    event(db,"DISPATCH",f"{w['name']} 领取 {stage['name']} · 第 {attempt} 次 · {label}",pid,iid)
                    i["stage"] = sid
                    i["metadata"] = metadata
                    i["reworks"] = json.loads(i["reworks"])
                    previous = db.execute("""SELECT result,id,stage,worker FROM stage_runs WHERE item=? AND id<?
                        AND status='COMPLETED' ORDER BY id DESC LIMIT 1""",(iid,run)).fetchone()
                    i["previous_result"] = json.loads(previous[0]) if previous else {}
                    i.update(handoff(db,iid,run,by_id,flow=flow))
                    i["shared_delivery"] = shared_delivery(db,i,flow)
                    if is_review(stage):
                        upcoming = []
                        node = by_id[stage["transitions"]["PASS"]]
                        for node in pass_path(node,by_id):
                            if not skip(node,metadata) and is_review(node):
                                upcoming.append(node.get("name",node["id"]))
                        i["upcoming_reviews"] = upcoming
                    if stage.get("prepare_script") and attempt>1:
                        review = db.execute("""SELECT id,result FROM stage_runs WHERE item=? AND stage=? AND id<?
                            AND status='COMPLETED' ORDER BY id DESC LIMIT 1""",(iid,sid,run)).fetchone()
                        if review:
                            receipt = json.loads(review["result"])
                            i["previous_review"] = {"run":review["id"],**{k:receipt.get(k,"") for k in ("verdict","summary","feedback")}}
                    if w["backend"]=="kimi":
                        from .kimi import claim_hints
                        i.update(claim_hints(db,iid,sid,w,run,previous))
                    i.pop("source")
                    return dict(run=run,item=i,stage=stage,worker=dict(w),flow=flow,attempt=attempt,
                                republish=publication.replay_request(i,stage))
    return None


def shared_delivery(db, item, flow):
    """Other items of the group that deliver into this item's folder: their files are not this item's extras."""
    def place(metadata):
        try:
            value = absolute_delivery(flow,metadata).get("delivery")
        except ValueError:
            return None
        return os.path.normcase(str(Path(value).resolve())) if isinstance(value,str) and value.strip() else None
    mine = place(item["metadata"] if isinstance(item["metadata"],dict) else json.loads(item["metadata"] or "{}"))
    if not mine:
        return []
    found = []
    labels = {"DONE":"已完成","FROZEN":"已冻结","RUNNING":"进行中"}
    for row in db.execute("SELECT id,external_id,title,status,metadata FROM work_items WHERE project=? AND id!=?",
                          (item["project"],item["id"])):
        metadata = stored_metadata(row["metadata"])
        if not metadata or metadata.get("removed") or place(metadata)!=mine:
            continue
        outputs = metadata.get("outputs")
        if isinstance(outputs,str):
            outputs = [outputs]
        found.append({"id":row["external_id"],"title":row["title"],"status":labels.get(row["status"],"待做"),
                      "outputs":[str(o) for o in outputs] if isinstance(outputs,list) else []})
    return found


def handoff(db, iid, run, by_id, trail=5, *, flow=None):
    """What the upstream chain left for this run: per-stage receipts, rework trail and fresh human notes."""
    from .publication import review_attachments
    from .review_materials import submitted
    results, rework = {}, []
    finished = last_completed = 0
    for r in db.execute("""SELECT r.id,r.stage,r.result,r.finished,w.name FROM stage_runs r LEFT JOIN workers w
            ON w.id=r.worker WHERE r.item=? AND r.id<? AND r.status='COMPLETED' ORDER BY r.id""",(iid,run)):
        data = json.loads(r["result"])
        receipt = {"run":r["id"],"stage_name":by_id.get(r["stage"],{}).get("name",r["stage"]),
                   "worker":r["name"] or "人工",**{k:data.get(k,"") for k in ("verdict","summary","feedback")},
                   "attachments":review_attachments(data)}
        for key in ("publication","republication"):
            if key in data:
                receipt[key] = data[key]
        results[r["stage"]] = receipt
        if data.get("metrics"):
            receipt["metrics"] = data["metrics"]
        finished = max(finished,r["finished"] or 0)
        last_completed = r["id"]
        if data.get("verdict")=="REWORK":
            rework.append({"stage":r["stage"],**{k:receipt[k] for k in ("stage_name","worker","feedback","summary","run","attachments")}})
    # Resolutions can land in the same clock tick as a human PASS. The recorded
    # last completed run remains valid until a later receipt consumes the note.
    fresh = "CASE WHEN last_completed_run IS NULL THEN resolved>? ELSE last_completed_run>=? END"
    notes = [dict(row) for row in db.execute(f"""SELECT action,notes,question FROM decisions WHERE item=?
            AND ({fresh}) AND notes!='' ORDER BY resolved,id""",(iid,finished,last_completed))]
    human_notes = notes[-1] if notes else {}
    answers = [dict(row) for row in db.execute(f"""SELECT id,question,notes FROM decisions
        WHERE item=? AND action IN ('answer','republish') AND notes!='' AND NOT ({fresh})
        ORDER BY resolved DESC,id DESC LIMIT 12""",(iid,finished,last_completed))]
    if len(notes)>1:
        human_notes = {**human_notes,"notes":"\n".join(n["question"]+"\n"+n["notes"] for n in notes)}
    # Deliverables of prerequisite items, so e.g. a chapter can read the world-building it waited for.
    upstream = {}
    for dep in db.execute("""SELECT p.id,p.project,p.external_id,p.title,p.metadata,d.milestone FROM dependencies d
            JOIN work_items p ON p.id=d.prerequisite WHERE d.item=?""",(iid,)).fetchall():
        passed = {}
        for r in db.execute("""SELECT r.stage,r.result,w.name FROM stage_runs r LEFT JOIN workers w ON w.id=r.worker
                WHERE r.item=? AND r.status='COMPLETED' AND r.verdict='PASS' ORDER BY r.id""",(dep["id"],)):
            data = json.loads(r["result"])
            passed[r["stage"]] = {"stage_name":by_id.get(r["stage"],{}).get("name",r["stage"]),"worker":r["name"] or "人工",
                                  "summary":data.get("summary",""),"attachments":review_attachments(data)}
            for key in ("publication","republication"):
                if key in data:
                    passed[r["stage"]][key] = data[key]
        upstream[dep["external_id"]] = {"title":dep["title"],"milestone":dep["milestone"],"results":passed}
        if materials := submitted(db,dep["id"]):
            upstream[dep["external_id"]]["review_materials"] = materials
        meta = json.loads(dep["metadata"] or "{}")
        delivery = meta.get("delivery")
        if delivery:
            upstream[dep["external_id"]]["delivery"] = delivery
            if dep["milestone"]=="DONE":
                if flow is None:
                    flow = project_flow(db,dep["project"])
                verified,_ = delivery_gate.inspect(flow,meta,all_matches=True)
                if verified:
                    upstream[dep["external_id"]]["delivery_files"] = verified
        # A manual gate can approve an item without creating a stage run. Preserve its
        # decision as such, including on older projects; it is not a file delivery.
        gate = db.execute("""SELECT id,action,notes,reviewed_run FROM decisions
            WHERE item=? AND (reason='STAGE_NEED_HUMAN' OR action='project_review') AND resolved IS NOT NULL
            ORDER BY resolved DESC,id DESC LIMIT 1""",(dep["id"],)).fetchone()
        if gate and gate["action"] in ("approve","project_review"):
            upstream[dep["external_id"]]["gate_approval"] = dict(gate)
    # Lessons the operator adopted from earlier batches for the stage this run is about to do.
    current = db.execute("SELECT r.stage,i.project FROM stage_runs r JOIN work_items i ON i.id=r.item WHERE r.id=?",(run,)).fetchone()
    lessons = [r[0] for r in db.execute("""SELECT text FROM lessons WHERE project=? AND stage=? AND active=1
                                           ORDER BY id DESC LIMIT 8""",(current["project"],current["stage"]))] if current else []
    from .group_policy import prompt_context
    policy = prompt_context(db,current["project"]) if current else {"standard":"","rules":[],"evidence":""}
    return {"stage_results":results,"rework_trail":rework[-trail:],"upstream_items":upstream,
            "human_notes":human_notes,"prior_answers":answers,"lessons":lessons,"group_standard":policy["standard"],"group_rules":policy["rules"],
            "group_evidence":policy.get("evidence",""),"studio_profile":studio_view(db,current["project"] if current else None),
            "review_materials":submitted(db,iid)}


def studio_view(db, pid):
    """The studio profile as this group's kind of work sees it (customer comments of its own template only)."""
    data = studio.load(db)
    if pid is None:
        return data
    row = db.execute("SELECT flow_key FROM projects WHERE id=?",(pid,)).fetchone()
    return studio.for_template(data,studio.template_of(row[0] if row else ""))


# Start of the current window: the last decision a human (not the automation) resolved for the item.
# A note (补充说明) answers nothing and must not restart the counts that decide when to switch workers or ask.
HUMAN_SINCE = """COALESCE((SELECT max(resolved) FROM decisions WHERE item=? AND action NOT LIKE 'auto%'
                 AND reason!='HUMAN_NOTE'),0)"""


def failover_worker(db, item, stage, origin, skip_workers=()):
    """Another enabled, logged-in worker that could take this stage at all; busy or cooling workers still count."""
    metadata = item["metadata"] if isinstance(item["metadata"],dict) else json.loads(item["metadata"])
    required = set(stage.get("required_capabilities",[]))
    iid,sid = item["id"],stage["id"]
    if origin=="auto_switch":
        exclude = {r[0] for r in db.execute("""SELECT DISTINCT worker FROM stage_runs WHERE item=? AND stage=?
                        AND status='COMPLETED'""",(iid,sid))}
    elif origin=="auto_capability":
        # The worker that cannot do it was replaced because of earlier failures here (Example: Antigravity timed
        # out twice, Codex could not listen). A worker that failed can still do the work; the other road is a person.
        exclude = set()
    else:
        exclude = {r[0] for r in db.execute(f"""SELECT DISTINCT worker FROM stage_runs WHERE item=? AND stage=?
            AND status IN ('FAILED','TIMEOUT','CANCELLED') AND started>={HUMAN_SINCE}
            AND NOT (status='FAILED' AND summary LIKE ?)
            AND NOT (status='CANCELLED' AND summary LIKE '{STOPPED_BY_HAND}%')""",(iid,sid,iid,faults.INTERNAL_PREFIX+'%'))}
    workers = worker_roster(db)
    if is_review(stage) and review_order(stage):
        workers = ordered_review_workers(stage,workers)
    else:
        workers = preference_order(stage,workers,metadata)
    if stage["kind"]=="agent":
        failed = recent_launch_failures(db,item["project"],time.time())
        if origin=="auto_switch":
            # An extra art revision needs a different functioning maker.
            exclude.update(wid for failed_stage,wid in failed if failed_stage==sid)
        else:
            workers = sorted(workers,key=lambda w:(sid,w["id"]) in failed)
    gaps = capabilities.limits(db)
    for w in workers:
        if (w["id"] in exclude or w["id"] in skip_workers or not able(w,stage,metadata,required)
                or capabilities.applies(gaps.get(w["id"]),stage,item)):
            continue
        return w
    return None


def customer_batch(db, pid):
    """A batch handed in on the customer page: it runs to the end without asking anyone midway."""
    return db.execute("SELECT 1 FROM briefs WHERE project=? AND origin='customer'",(pid,)).fetchone() is not None


def auto_route(db, item, stage, worker, reason, action, message):
    """Resolve a would-be decision by the automation itself, leaving an audit record instead of asking a human."""
    now = time.time()
    db.execute("INSERT OR REPLACE INTO rerun_requests(item,stage,worker,origin) VALUES(?,?,?,?)",
               (item["id"],stage["id"],worker["id"],action))
    db.execute("""INSERT INTO decisions(item,reason,question,created,resolved,action,notes)
                  VALUES(?,?,?,?,?,?,'')""",(item["id"],reason,message,now,now,action))
    event(db,"AUTO",message,item["project"],item["id"])


def referenced_delivery(item, question):
    """Answer a missing upstream file query with the actual verified files. Never decide acceptance here."""
    if not re.search(r"缺少|缺失|未找到|找不到|未收到|请提供|没有找到|无法定位|missing|cannot find",question,re.I):
        return ""
    references = []
    for key,upstream in item.get("upstream_items",{}).items():
        if not re.search(r"(?<![A-Za-z0-9_-])"+re.escape(key)+r"(?![A-Za-z0-9_-])",question,re.I):
            continue
        paths = upstream.get("delivery_files",[])
        root = upstream.get("delivery")
        if root and paths and all(delivery_gate.readable_file(Path(p),Path(root).resolve(),False) for p in paths):
            references.append(key+" 已登记的交付文件："+ "、".join(paths))
    return "\n".join(references)


LAUNCH_REST = 600          # seconds a worker whose program could not be started stays out of dispatch


def rest_for_environment(db,worker_id,detail,now,run=None):
    # A late production error must not replace another concurrent call's quota block.
    # In particular, a shell error can be ignored for text planning, but a quota block cannot.
    delay = LAUNCH_REST
    if run is not None:
        previous = db.execute("""SELECT r.status FROM stage_runs r JOIN stage_runs current ON current.id=?
            WHERE r.worker=current.worker AND r.version=current.version AND r.stage=current.stage
            AND r.claimed_account IS current.claimed_account AND r.finished<=current.started AND r.id<current.id
            AND r.finished>=? AND NOT (r.dispatch_mode='single' AND r.status='LAUNCH_ERROR' AND r.summary LIKE ?)
            ORDER BY r.finished DESC,r.id DESC LIMIT 3""",(run,now-86400,CODEX_LOCAL_START_ERROR+"%"))
        for row in previous:
            if row["status"] not in ("LAUNCH_ERROR","TOOL_DENIED"):
                break
            delay = min(delay*2,3600)
    db.execute("""UPDATE workers SET cooldown=max(cooldown,?),error=? WHERE id=?
                  AND (cooldown<=? OR error LIKE '启动失败：%' OR error LIKE '工具权限受限：%')""",
               (now+delay,detail,worker_id,now))
    return delay


def previous_attempts(db, iid, sid, run, status, summary):
    if status not in ("FAILED","TIMEOUT","TOOL_DENIED"):
        return ()
    if status=="TOOL_DENIED" or faults.is_internal(summary):
        return db.execute("""SELECT worker,status,summary FROM stage_runs WHERE item=? AND stage=? AND id<?
            ORDER BY id DESC LIMIT ?""",(iid,sid,run,faults.INTERNAL_LIMIT-1)).fetchall()
    return db.execute("""SELECT worker,status,summary FROM stage_runs WHERE item=? AND stage=? AND id<?
        AND started>=COALESCE((SELECT max(resolved) FROM decisions WHERE item=? AND reason!='HUMAN_NOTE'),0)
        ORDER BY id DESC LIMIT 1""",(iid,sid,run,iid)).fetchall()


def apply_execution_failure(db, job, receipt, outcome, now):
    i,w,stage,run = job["item"],job["worker"],job["stage"],job["run"]
    iid,pid,sid = i["id"],i["project"],stage["id"]
    action,status,summary = outcome.action,outcome.status,outcome.summary
    if action is Action.BLOCK_ACCOUNT:
        binding = {**dict(w),"account":receipt["claimed_account"]} if receipt["claimed_pool"] else w
        pool = receipt["claimed_pool"] or accounts.claimed_pool(binding)
        label = receipt["claimed_label"] or accounts.label_of(db,binding)
        until = cooldown_until(summary,now) if status=="RATE_LIMITED" else 1
        accounts.record_block(db,binding,pool,status,until,summary,now)
        summary = f"{label} · {summary}"
    elif action in (Action.RETRY_TOOL,Action.REST_TOOL):
        retry_note = "；已自动重新排队"
        if action is Action.REST_TOOL:
            delay = rest_for_environment(db,w["id"],"工具权限受限："+summary,now,run)
            retry_note = f"；暂缓此工人 {delay//60} 分钟，重新匹配"
        event(db,"ENVIRONMENT",summary+retry_note,pid,iid)
    elif action is Action.RETRY_SINGLE:
        event(db,"LAUNCH",summary+"；单项执行环境启动失败，本项回到队列，可由日常调度接手",pid,iid)
    elif action is Action.REST_LAUNCH:
        rest_for_environment(db,w["id"],"启动失败："+summary,now,run)
        event(db,"LAUNCH",summary+"；本项回到队列，由其他具备能力的工人接手",pid,iid)
    elif action is Action.WAIT_INPUT:
        event(db,"WAITING_INPUT",summary,pid,iid)
    elif action is Action.CANCEL:
        event(db,"CONTROL",summary+"；本项回到队列，下一轮会读到补充说明",pid,iid)
    elif action is Action.ESCALATE_INTERNAL:
        open_decision(db,iid,"EXEC_ERROR",summary+f"（连续 {faults.INTERNAL_LIMIT} 次，详情见数据目录 crash 文件夹）")
    elif action is Action.RETRY_INTERNAL:
        event(db,"INTERNAL",summary+"；本项回到队列，稍后重试",pid,iid)
    elif action is Action.FAIL_OVER:
        current_stages = stages(project_flow(db,pid))
        current_stage = current_stages.get(sid,stage)
        alternative = failover_worker(db,i,current_stage,"auto_failover")
        onward = current_stages.get(current_stage.get("transitions",{}).get("PASS"))
        if alternative:
            auto_route(db,i,stage,alternative,"EXEC_ERROR","auto_failover",
                       f"「{stage['name']}」连续两次执行失败，已安排 {alternative['name']} 自动重试")
        elif current_stage["kind"]=="script" and onward and onward.get("kind")=="agent" and is_review(onward):
            # A machine check whose own program keeps breaking is not a verdict on the work. Take the other
            # road: the next review judges against the criteria, and the report says this check did not run.
            note = (f"「{stage['name']}」的本机校验程序连续出错，没有给出结论：{summary[:160]}。"
                    f"本项改由「{onward['name']}」按验收标准逐条复核，规格类条目请逐项核对文件本身。")
            metadata = json.loads(db.execute("SELECT metadata FROM work_items WHERE id=?",(iid,)).fetchone()[0])
            metadata["bypassed_checks"] = [*metadata.get("bypassed_checks",[]),{"stage":sid,"name":stage["name"],
                                           "error":summary[:300],"at":now}]
            db.execute("INSERT OR IGNORE INTO passed_stages VALUES(?,?)",(iid,sid))
            db.execute("UPDATE work_items SET stage=?,status='QUEUED',metadata=?,feedback=?,summary=?,updated=? WHERE id=?",
                       (onward["id"],encode(metadata),note,note,now,iid))
            event(db,"REROUTE",note,pid,iid)
        else:
            scope = "当前验收名单中" if is_review(current_stage) and review_order(current_stage) else ""
            open_decision(db,iid,"EXEC_ERROR",summary+f"（{scope}可接手的工人都已尝试）")
    return summary


def apply_blocked_answer(db, job, result, outcome, now):
    i,w,stage,run = job["item"],job["worker"],job["stage"],job["run"]
    iid,pid,sid = i["id"],i["project"],stage["id"]
    summary,conclusion = outcome.summary,outcome.verdict
    answered_environment = outcome.cause if outcome.action is Action.ENVIRONMENT_ANSWER else ""
    reason = "WORKER_QUESTION" if conclusion=="NEED_HUMAN" else "STAGE_BLOCKED"
    message = result.get("feedback") or summary
    explanation = summary+" "+message
    delivery = i["metadata"].get("delivery")
    if result.get("publication_blocked") or (
            delivery_access.producing(stage) and delivery_access.mentioned_child(explanation, delivery)):
        open_decision(db,iid,"STAGE_BLOCKED",f"本项交付文件无法发布。{message}","BLOCKED")
        event(db,"ENVIRONMENT","本项交付文件受阻，其他工作项继续派单",pid,iid)
        return
    if outcome.action is Action.CAPABILITY_GAP:
        capability_gap(db,job,outcome.cause,summary,reason,conclusion,message,now)
        return
    explanation = explanation.casefold()
    space = job["flow"].get("workspaces",{}).get(stage.get("workdir"),{})
    alternate = None
    if (conclusion=="BLOCKED" and stage["kind"]=="agent" and space.get("access")=="write"
            and not space.get("git_write") and not i.get("pinned") and i["metadata"].get("delivery")
            and stage.get("sandbox_mode")!="read-only" and "produce" in stage.get("required_capabilities",[])
            and any(word in explanation for word in ("交付目录","delivery directory",str(i["metadata"]["delivery"]).casefold()))
            and any(word in explanation for word in ("写入被拒","拒绝写入","拒绝访问","permission denied","access denied","拒写"))):
        switched = db.execute(f"""SELECT 1 FROM decisions WHERE item=? AND action='auto_write_retry'
                AND resolved>={HUMAN_SINCE}""",(iid,iid)).fetchone()
        if not switched:
            alternate = failover_worker(db,i,stage,"auto_write_retry",skip_workers=(w["id"],))
    supplied = (referenced_delivery(i,explanation) if conclusion=="NEED_HUMAN" and stage["kind"]=="agent" else "")
    touches_delivery = bool(answered_environment) and delivery_access.mentioned(explanation,i["metadata"].get("delivery"))
    if answered_environment and group_fault(db,job,answered_environment,touches_delivery,now):
        pass
    elif supplied and not db.execute(f"""SELECT 1 FROM stage_runs WHERE item=? AND stage=? AND id<?
            AND started>={HUMAN_SINCE} AND json_extract(result,'$.supplied_upstream_files') IS NOT NULL""",
            (iid,sid,run,iid)).fetchone():
        note = supplied+"\n请依据这些文件继续本阶段。若仍有无法解决的问题，请指出具体缺失内容。"
        db.execute("UPDATE stage_runs SET result=? WHERE id=?",(encode({**result,"supplied_upstream_files":supplied}),run))
        db.execute("UPDATE work_items SET feedback=? WHERE id=?",(note,iid))
        event(db,"AUTO","已自动补充本工单引用的上游材料，重新排队。"+supplied,pid,iid)
    elif alternate:
        auto_route(db,i,stage,alternate,reason,"auto_write_retry",
                   f"制作工人报告交付目录拒写，已安排 {alternate['name']} 在本项交付目录重试，保留原复核意见")
    elif answered_environment and environment_answer(db,job,answered_environment,result,now,delivery=touches_delivery):
        pass
    elif (not answered_environment and stage["kind"]=="agent" and
          (absent:=inputs.missing_in_text(summary+"\n"+message,i["metadata"],ignore=(data_dir(db),)))):
        # The worker stopped because input files are not there yet. That is a wait, not a question: the item
        # resumes by itself once they exist (see inputs.waiting). If they exist and it asks again, a person sees it.
        awaited = sorted(set(i["metadata"].get(inputs.AWAITED) or [])|set(absent))
        db.execute("UPDATE work_items SET metadata=json_set(metadata,?,json(?)),summary=? WHERE id=?",
                   ("$."+inputs.AWAITED,encode(awaited),
                    "等待输入："+inputs.listing(absent)+" 还不存在，到位后自动开工",iid))
        event(db,"AUTO",f"{w['name']} 报告缺少输入：{inputs.listing(absent)}。不交给你决定，文件到位后自动重新开工",pid,iid)
    elif answered_environment:
        open_decision(db,iid,"STAGE_BLOCKED",f"连续 {faults.ANSWER_LIMIT} 次因运行环境受阻（已换人或重试）：{answered_environment}。"
                      f"请修好这台电脑上的环境后点「重跑本阶段」。最近一次说明：{message}","BLOCKED")
    elif conclusion=="NEED_HUMAN" and customer_batch(db,pid) and not db.execute(
            f"""SELECT 1 FROM decisions WHERE item=? AND action='auto_convention' AND resolved>={HUMAN_SINCE}
                AND question LIKE ?""",(iid,iid,f"「{stage['name']}」%")).fetchone():
        # A customer batch does not stop to ask in the middle: what the requirement leaves open is decided
        # by the studio profile and common practice, and said in the result. Asking twice at the same stage
        # means it really cannot go on; then it stops, and the delivery report names it.
        note = (f"工人提问：{message}\n这一批不在中途询问客户。请按工作室档案和行业惯例自行决定，"
                "在 summary 写明「这里按 X 处理」，然后完成本阶段。")
        db.execute("""INSERT INTO decisions(item,reason,question,created,resolved,action,notes)
                      VALUES(?,?,?,?,?,'auto_convention',?)""",
                   (iid,reason,f"「{stage['name']}」{message}"[:500],now,now,"按惯例处理"))
        db.execute("UPDATE work_items SET status='QUEUED',feedback=?,summary=?,updated=? WHERE id=?",
                   (note,"按惯例处理工人提问，重新排队",now,iid))
        event(db,"AUTO",f"{w['name']} 提问「{message[:80]}」：客户批次不中途询问，已要求按档案和惯例处理并注明",pid,iid)
    else:
        open_decision(db,iid,reason,message,conclusion)


def apply_work_verdict(db, job, result, outcome, now):
    i,stage = job["item"],job["stage"]
    iid,pid,sid = i["id"],i["project"],stage["id"]
    summary,conclusion = outcome.summary,outcome.verdict
    target = stage["transitions"].get(conclusion)
    if conclusion == "PASS":
        db.execute("INSERT OR IGNORE INTO passed_stages VALUES(?,?)",(iid,sid))
        if job.get("republish"):
            i["metadata"].pop(publication.REPLAY,None)
            db.execute("UPDATE work_items SET metadata=json_remove(metadata,?) WHERE id=?",
                       ("$."+publication.REPLAY,iid))
    else:
        counts = dict(i["reworks"])
        counts[sid] = counts.get(sid,0)+1
        db.execute("UPDATE work_items SET reworks=? WHERE id=?",(encode(counts),iid))
        limit = stage.get("max_reworks",job["flow"].get("defaults",{}).get("rework_cap",3))
        maker,switched,alternative = {},None,None
        if target and counts[sid]>limit:
            maker = stages(project_flow(db,pid)).get(target,{})
            switched = db.execute(f"""SELECT action FROM decisions WHERE item=? AND action IN ('auto_switch','auto_revision')
                AND resolved>={HUMAN_SINCE}""",(iid,iid)).fetchone()
            alternative = None if switched or maker.get("kind")!="agent" else failover_worker(db,i,maker,"auto_switch")
        action = rework_action(counts[sid],limit,target,used_extra=bool(switched),alternative=alternative,
                               maker=maker,stage=stage,result=result,
                               previous_verdict=i.get("stage_results",{}).get(target,{}).get("verdict"))
        if action is Rework.MISSING_ROUTE:
            open_decision(db,iid,"NO_REWORK_ROUTE",f"「{stage['name']}」要求返修，但流程没有配置返修出口。"
                          f"请打回到制作阶段或在流程编排补上返修连线。{result.get('feedback') or summary}")
        elif action is Rework.SWITCH_MAKER:
            auto_route(db,i,maker,alternative,"REWORK_LIMIT","auto_switch",
                       f"「{stage['name']}」已返修 {counts[sid]} 次，自动改由 {alternative['name']} 做一轮「{maker['name']}」")
        elif action is Rework.DIRECTED_REVISION:
            # Use the existing single extra round with a proven maker when there is no eligible replacement.
            # The original reviewer still judges the new submission. Count the extra round before dispatch.
            message = f"「{stage['name']}」已达到返修上限，按本轮实测材料和复核意见安排最后一轮定向返修"
            db.execute("""INSERT INTO decisions(item,reason,question,created,resolved,action,notes)
                VALUES(?,'REWORK_LIMIT',?,?,?,'auto_revision','')""",(iid,message,now,now))
            event(db,"AUTO",message,pid,iid)
        elif action is Rework.ASK:
            open_decision(db,iid,"REWORK_LIMIT",f"返修 {counts[sid]} 次，允许 {limit} 次"
                          +({"auto_switch":"，已换过制作工人","auto_revision":"，定向返修已用完"}.get(switched[0],"") if switched else "")
                          +f"。{result.get('feedback') or summary}")
            target = None
    if target:
        if conclusion=="PASS":
            by_id = stages(job["flow"])
            target = advance_skipped(db,i,by_id[target],by_id,i["metadata"],now)["id"]
        state = delivery_gate.arrival_status(job["flow"],target,i["metadata"])
        if state=="DONE" and delivery_gate.awaiting_confirmation(db,iid,i["metadata"]):
            state = "QUEUED"            # the next pass asks for the confirmation (claim)
        db.execute("UPDATE work_items SET stage=?,status=? WHERE id=?",(target,state,iid))
        if state=="DONE":
            delivery_access.remember_accepted(db,iid)
        if conclusion=="PASS":
            release_dependents(db,iid,now)


def finish(db, job, status, result, log, now=None):
    now = time.time() if now is None else now
    i,w,stage,run = job["item"],job["worker"],job["stage"],job["run"]
    iid,pid,sid = i["id"],i["project"],stage["id"]
    receipt = db.execute("""SELECT claimed_account,claimed_label,claimed_pool,dispatch_mode FROM stage_runs
                            WHERE id=? AND status='RUNNING'""",(run,)).fetchone()
    if receipt is None:
        return
    if status == "COMPLETED":
        result = verdict(result)
        if (is_review(stage) and result.get("review_disposition")=="external_evidence"
                and result["verdict"] in ("REWORK","NEED_HUMAN")):
            result = {**result,"verdict":"NEED_HUMAN"}
        if result["verdict"]=="PASS" and delivery_access.producing(stage):
            if violation := delivery_problem(job["flow"],i["metadata"]):
                result = {**result,"verdict":"BLOCKED","summary":"交付目录超出制作边界","feedback":violation}
        if result["verdict"]=="PASS" and stage["transitions"].get("REWORK"):
            following = stages(job["flow"])[stage["transitions"]["PASS"]]
            missing = delivery_gate.before_gate(job["flow"],following,i["metadata"])
            if missing:
                result = {**result,"verdict":"REWORK","summary":"工作台交付核验未通过","feedback":missing}
        if (result["verdict"]=="PASS" and stage["kind"]=="script" and stage.get("script")=="scripts/deliverables_check.py"
                and stage["transitions"].get("REWORK")
                and (lack:=provenance.problems(absolute_delivery(job["flow"],i["metadata"])))):
            # "必须用真实录音" (a sample order) had no check of its own: the recordings and their rights must
            # be in the delivery before a reviewer spends a run on it. Here, not in the pack's copy of the script, so
            # every group gets it.
            result = {**result,"verdict":"REWORK","summary":"工作台出处核对未通过","feedback":"；".join(lack)}
    with transaction(db):
        history = previous_attempts(db,iid,sid,run,status,result["summary"])
        outcome = classify(status,result,stage["kind"],worker=w["id"],mode=receipt["dispatch_mode"],previous=history)
        status,summary,conclusion = outcome.status,outcome.summary,outcome.verdict
        result = {**result,"summary":summary}
        if conclusion is None:
            result.pop("verdict",None)
        updated = db.execute("""UPDATE stage_runs SET status=?,verdict=?,summary=?,result=?,finished=?,log=?
            WHERE id=? AND status='RUNNING'""",(status,conclusion,summary,encode(result),now,str(log),run))
        if not updated.rowcount:
            return
        if usage := job.get("pending_usage"):
            # These fields were recorded in memory when the final telemetry write encountered a busy database.
            columns = ("activity","updated","state","finished","called","prompt_bytes","response_bytes",
                       "input_tokens","output_tokens","cached_tokens","total_tokens","model")
            fields = [key for key in columns if key in usage]
            if fields:
                db.execute("UPDATE executions SET "+",".join(key+"=?" for key in fields)+" WHERE run=?",
                           (*[usage[key] for key in fields],run))
        if outcome.action is not Action.ENVIRONMENT_ANSWER:
            db.execute("DELETE FROM item_holds WHERE item=?",(iid,))
        if status=="COMPLETED" and outcome.action is not Action.ENVIRONMENT_ANSWER:
            # A real answer proves the worker's environment works again.
            if faults.is_environment_error(db.execute("SELECT error FROM workers WHERE id=?",(w["id"],)).fetchone()[0]):
                db.execute("UPDATE workers SET error='' WHERE id=? AND cooldown<=?",(w["id"],now))
        db.execute("DELETE FROM resource_locks WHERE run=?",(run,))
        db.execute("UPDATE work_items SET status='QUEUED',summary=?,feedback=?,updated=? WHERE id=?",
                   (summary,result.get("feedback",""),now,iid))
        if status!="COMPLETED":
            summary = apply_execution_failure(db,job,receipt,outcome,now)
        elif conclusion=="NEED_HUMAN" and is_review(stage) and result.get("review_disposition")=="external_evidence":
            open_decision(db,iid,EXTERNAL_EVIDENCE,
                          "请在「核对与处理」补充项目侧材料或写明签认结论，然后继续本阶段复核。\n"+
                          (result.get("feedback") or summary),"NEED_HUMAN")
        elif outcome.action in (Action.QUESTION,Action.CAPABILITY_GAP,Action.ENVIRONMENT_ANSWER):
            apply_blocked_answer(db,job,result,outcome,now)
        else:
            apply_work_verdict(db,job,result,outcome,now)
        event(db,status,f"{stage['name']} · {conclusion or status} · {summary}",pid,iid)
        from .item_control import after_run
        after_run(db,iid,now)      # a freeze or removal asked for while this run was out takes effect now
        if stage["kind"]=="agent" and "produce" in stage.get("required_capabilities",[]):
            try:
                delivery_access.check_accepted(db,pid,delivery_access.delivery_root(i["metadata"]),i,now)
            except OSError as exc:
                event(db,"ACCEPTED_CHANGED",f"没能核对同目录已验收的文件：{exc}",pid,iid)


STOPPED_BY_HAND = "已按人工要求中止"     # summary of a run a person cancelled (runner.Cancelled), not an interruption


def recover(db):
    """Called only under the exclusive daemon lock, after the former daemon exited."""
    from .item_control import after_run
    with transaction(db):
        for r in db.execute("""SELECT r.id,r.item,r.stage,i.project,EXISTS(
                             SELECT 1 FROM executions e WHERE e.run=r.id AND e.backend!='script'
                             AND e.called>0 AND e.state='COMPLETED' AND e.finished IS NOT NULL
                             ) AS worker_finished FROM stage_runs r JOIN work_items i
                             ON i.id=r.item WHERE r.status='RUNNING'""").fetchall():
            message = "调度进程中断，请查看交付文件和运行日志，再重跑或附意见打回。"
            if r["worker_finished"]:
                message = f"模型已完成运行 #{r['id']}，调度在登记回件前中断。请核对 runs/{r['id']} 的回件和交付文件，再决定是否重跑。"
            db.execute("UPDATE stage_runs SET status='CANCELLED',summary=?,finished=? WHERE id=?",(message,time.time(),r["id"]))
            db.execute("UPDATE executions SET state='CANCELLED',activity=?,updated=?,finished=? WHERE run=? AND finished IS NULL",
                       (message,time.time(),time.time(),r["id"]))
            db.execute("DELETE FROM resource_locks WHERE run=?",(r["id"],))
            try:
                controlled = after_run(db,r["item"],time.time())
            except (ValueError,TypeError,AttributeError) as exc:
                note = f"运行 #{r['id']} 中断，恢复时无法读取工单控制信息：{exc}。请核对工单后重跑。"
                open_decision(db,r["item"],"EXEC_ERROR",note)
                event(db,"RECOVERY",note,r["project"],r["item"])
                continue
            if controlled:
                continue
            if r["worker_finished"]:
                open_decision(db,r["item"],"EXEC_ERROR",message)
                event(db,"RECOVERY",message,r["project"],r["item"])
                continue
            # An interruption (crash, shutdown, update) is the workbench's fault, not the work's: requeue unless the
            # same stage keeps getting interrupted.
            prior = db.execute(f"""SELECT status,summary FROM stage_runs WHERE item=? AND stage=? AND id<?
                AND started>={HUMAN_SINCE} ORDER BY id DESC LIMIT ?""",
                (r["item"],r["stage"],r["id"],r["item"],faults.INTERNAL_LIMIT-1)).fetchall()
            if len(prior)>=faults.INTERNAL_LIMIT-1 and all(p["status"]=="CANCELLED" and not (p["summary"] or "").startswith(STOPPED_BY_HAND)
                                                       for p in prior):
                open_decision(db,r["item"],"EXEC_ERROR",message)
                event(db,"RECOVERY",message,r["project"],r["item"])
            else:
                # First interruption: requeue by itself; the next worker is told to check files already written.
                note = "调度进程曾中断，本阶段已自动重新排队。请先核对已落盘的文件，只补未完成的部分。"
                db.execute("UPDATE work_items SET status='QUEUED',feedback=?,updated=? WHERE id=?",(note,time.time(),r["item"]))
                event(db,"AUTO",note,r["project"],r["item"])

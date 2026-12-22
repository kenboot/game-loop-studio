"""Explain why work is not moving, separating what waits by itself from what needs the operator."""
import json
import time
from dataclasses import dataclass

from .assignments import availability,is_review,review_order,review_rank,routed_only
from .dependencies import NO_FILES
from .inputs import REQUIRED_PREFIX,UNWRITABLE_PREFIX
from .scheduler import NO_MATCH,worker_roster
from .store import daemon_online as online, get_setting

# Reasons that clear without anyone touching the workbench.
WAITS = ("并发已满","冷却至","等待工作区或工具释放","等待目录","等待本项上一轮结束","达到每日上限")

DECISION_REASONS = {"PRESTART_QUESTION":"开工前提问","WORKER_QUESTION":"工人请你裁定","EXTERNAL_EVIDENCE":"待项目方补证",
                    "STAGE_NEED_HUMAN":"人工签收","STAGE_BLOCKED":"阶段阻塞","REWORK_LIMIT":"返修超限",
                    "NO_REWORK_ROUTE":"缺少返修出口","EXEC_ERROR":"执行异常","WORKFLOW_MIGRATION":"流程迁移",
                    "GROUP_BLOCKED":"整组受阻","HUMAN_NOTE":"补充说明"}


def open_decisions(db, pid):
    """Open decisions of a project, each with how many downstream items still wait on that item; most-blocking first."""
    return db.execute("""
        WITH waiting AS (
            SELECT d.prerequisite, count(DISTINCT d.item) AS total
            FROM dependencies d JOIN work_items child ON child.id=d.item
            LEFT JOIN passed_stages pass ON pass.item=d.prerequisite AND pass.stage=d.milestone
            WHERE child.project=? AND child.status IN ('QUEUED','WAITING_DEPS') AND pass.item IS NULL
            GROUP BY d.prerequisite
        )
        SELECT i.id AS item_id, d.id AS decision_id, i.external_id, i.title, d.reason, d.question,
               coalesce(waiting.total,0) AS waiting_count,
               (SELECT r.summary FROM stage_runs r WHERE r.item=i.id AND r.stage=i.stage ORDER BY r.id DESC LIMIT 1) AS latest_summary
        FROM decisions d JOIN work_items i ON i.id=d.item
        LEFT JOIN waiting ON waiting.prerequisite=i.id
        WHERE i.project=? AND d.resolved IS NULL
        ORDER BY waiting_count DESC, i.priority, d.created, d.id
    """,(pid,pid)).fetchall()


@dataclass(frozen=True)
class ProjectAction:
    kind: str
    target: int
    title: str
    detail: str
    button: str


def project_actions(db, pid, stages, items, queue, decisions=None):
    actions = []
    if decisions is None:
        decisions = open_decisions(db,pid)
    for row in decisions:
        reason = DECISION_REASONS.get(row["reason"],"待决定")
        waiting = f" · {row['waiting_count']} 项等候" if row["waiting_count"] else ""
        actions.append(ProjectAction("decision",row["decision_id"],
            f"{reason} · {row['external_id']} {row['title']}{waiting}",row["question"],"查看并处理"))
    members = {i["id"]:i for i in items}
    from .boundary import group_problems
    try:
        wrong = [message for level,message in group_problems(db,pid,cli=False) if level=="error"]
    except (ValueError,OSError):
        wrong = []
    if wrong:
        actions.append(ProjectAction("boundary",pid,f"交付边界有 {len(wrong)} 处矛盾，相关工作会卡住",
            "\n".join(wrong),"确定交付边界"))
    from .boundary import FILES,mode,unconfirmed
    try:
        guessed = unconfirmed(db,pid) if mode(db,pid)==FILES else []
    except (ValueError,OSError):
        guessed = []
    if guessed:
        names = "、".join(item["external_id"] for item,_ in guessed[:4])+(" 等" if len(guessed)>4 else "")
        actions.append(ProjectAction("boundary",pid,f"{len(guessed)} 项读起来像项目方的工作，待确认归属",
            f"{names}　确认前照常派单，不会冻结。是项目方的工作就列为交付后待办，是工人的活就不再提醒","确认归属"))
    from .acceptance_gate import REASON as NO_CRITERIA
    missing = sorted({i for (sid,reason),ids in stalled_items(queue) if reason==NO_CRITERIA for i in ids},
                     key=lambda i:(members[i]["priority"],i))
    if missing:
        names = "、".join(members[i]["external_id"] for i in missing[:4])+(" 等" if len(missing)>4 else "")
        actions.append(ProjectAction("criteria",missing[0],f"{len(missing)} 项缺少验收标准，暂不派单",
            f"{names}　复核要按验收标准判断。可让 Loop 助手按工单和原稿起草，你一次确认","补齐验收标准"))
    for (sid,reason),ids in stalled_items(queue):
        if reason==NO_CRITERIA:
            continue
        stage = stages.get(sid,{})
        first = members[ids[0]]
        if NO_FILES in reason:                    # one file-less upstream holds them all: fix it once, there
            upstream = reason.removeprefix("前置 ").split(" ",1)[0]
            row = db.execute("SELECT id FROM work_items WHERE project=? AND external_id=?",(pid,upstream)).fetchone()
            names = "、".join(members[i]["external_id"] for i in ids[:3])+(" 等" if len(ids)>3 else "")
            actions.append(ProjectAction("item",row[0] if row else first["id"],
                f"前置 {upstream} {NO_FILES}，{len(ids)} 项在等",f"{names}　{reason}","查看前置工作项"))
            continue
        if reason.startswith((REQUIRED_PREFIX,UNWRITABLE_PREFIX)):   # the work order or the folder needs fixing
            names = "、".join(members[i]["external_id"] for i in ids[:3])+(" 等" if len(ids)>3 else "")
            actions.append(ProjectAction("item",first["id"],f"{len(ids)} 项开工条件未满足 · {stage.get('name',sid)}",
                f"{names}　{reason}","查看工作项"))
            continue
        if reason.startswith("等待输入"):          # not a worker problem: the files have to arrive; nothing to decide
            names = "、".join(members[i]["external_id"] for i in ids[:3])+(" 等" if len(ids)>3 else "")
            actions.append(ProjectAction("item",first["id"],f"{len(ids)} 项等待输入，到位后自动开工",
                f"{names}　{reason}","查看工作项"))
            continue
        fix_item = reason=="等待选择阶段" or "指定工人" in reason or (
            first["pinned"] is not None and stage.get("use_item_pin",not is_review(stage)))
        action = "查看工作项" if fix_item else "配置工人"
        names = "、".join(members[i]["external_id"] for i in ids[:3])
        if len(ids)>3:
            names += " 等"
        actions.append(ProjectAction("item" if fix_item else "workers",first["id"],
            f"{len(ids)} 项无法自动派出 · {stage.get('name',sid)}",
            f"{names}　{reason.removeprefix(NO_MATCH)}",action))
    for row in db.execute("SELECT id,title,issues FROM briefs WHERE project=? AND status='DRAFT' ORDER BY id",(pid,)):
        errors = sum(i["level"]=="error" for i in json.loads(row["issues"]))
        detail = f"有 {errors} 处需要处理，打开后可编辑需求或重新拆解。" if errors else "核对任务、前置和验收标准后即可入队。"
        actions.append(ProjectAction("brief",row["id"],"任务书 · "+row["title"],detail,"核对任务书"))
    for row in db.execute("SELECT id,snapshot FROM surveys WHERE project=? AND status='PENDING' ORDER BY id",(pid,)):
        sheet = json.loads(row["snapshot"])
        actions.append(ProjectAction("survey",row["id"],"追踪调查 · "+sheet.get("title","已完成的任务"),
            f"{sheet.get('items',0)} 项已完成，自动评估 {sheet.get('auto_grade','—')}。请给出整体评价，并决定是否采纳改进经验。",
            "填写评价"))
    return actions


# Rough minutes a person spends per kind of pending item, for "about how long will this batch take".
EFFORT = {"PRESTART_QUESTION":2,"WORKER_QUESTION":2,"STAGE_NEED_HUMAN":3}
DEFAULT_BATCH, DEFAULT_WAIT = 5, 240


def setting(db, key, default):
    raw = get_setting(db,key,"")
    try:
        return int(raw) if raw else default
    except ValueError:
        return default


def human_call(db, pid, queue, decisions=None, now=None, *, dispatch_online=None):
    """Whether now is a good moment to call the operator for one batch, instead of interrupting per item.

    Call when the batch is big enough, the oldest item has waited long enough, or the automation has nothing
    left it can move on its own (running nothing, nothing claimable). Otherwise let the items accumulate."""
    now = time.time() if now is None else now
    decisions = open_decisions(db,pid) if decisions is None else decisions
    drafts = db.execute("SELECT id,created FROM briefs WHERE project=? AND status='DRAFT' ORDER BY id",(pid,)).fetchall()
    surveys = db.execute("SELECT id,created FROM surveys WHERE project=? AND status='PENDING' ORDER BY id",(pid,)).fetchall()
    count = len(decisions)+len(drafts)+len(surveys)
    if not count:
        return None
    batch,wait = setting(db,"human_batch_size",DEFAULT_BATCH),setting(db,"human_max_wait_minutes",DEFAULT_WAIT)
    created = db.execute("""SELECT min(d.created) FROM decisions d JOIN work_items i ON i.id=d.item
                            WHERE i.project=? AND d.resolved IS NULL""",(pid,)).fetchone()[0]
    # Surveys never make a batch urgent on their own; they ride along with the next batch.
    oldest = min([c for c in [created,*(r["created"] for r in drafts)] if c] or [now])
    minutes = sum(EFFORT.get(r["reason"],3) for r in decisions)+3*len(drafts)+2*len(surveys)
    if not decisions and not drafts:
        return {"ready":False,"count":count,"minutes":max(1,minutes),"oldest":now,"target":("survey",surveys[0]["id"]),
                "why":f"{len(surveys)} 份追踪调查会随下一批需要你的事项一起处理",
                "key":tuple(-1000000-r["id"] for r in surveys)}
    paused = db.execute("SELECT paused FROM projects WHERE id=?",(pid,)).fetchone()[0]
    running = db.execute("SELECT count(*) FROM work_items WHERE project=? AND status='RUNNING'",(pid,)).fetchone()[0]
    movable = any(pos is not None and (worker or not needs_action(reason)) for pos,_,worker,reason in queue.values())
    waited = (now-oldest)/60
    if dispatch_online is None:
        dispatch_online = online(db)
    if paused:
        ready,why = True,"自动派单已暂停，可以现在一并处理"
    elif not dispatch_online:
        ready,why = True,"后台调度已停止。你可以先处理待办，点击「启动调度」后才会继续派单"
    elif not running and not movable:
        ready,why = True,"自动流程已没有能自行推进的工作，正在等你"
    elif count>=batch:
        ready,why = True,f"已积累 {count} 项（集中处理阈值 {batch} 项）"
    elif wait and waited>=wait:
        ready,why = True,f"最早一项已等待 {waited/60:.1f} 小时"
    else:
        ready = False
        deadline = f"、最早一项等满 {wait} 分钟" if wait else ""
        why = f"自动派单已开启。攒到 {batch} 项{deadline}或流程需要你接手时提醒"
    target = ("decision",decisions[0]["decision_id"]) if decisions else ("brief",drafts[0]["id"])
    return {"ready":ready,"count":count,"why":why,"minutes":max(1,minutes),"oldest":oldest,"target":target,
            "key":tuple(sorted(r["decision_id"] for r in decisions))+tuple(-r["id"] for r in drafts)
                  +tuple(-1000000-r["id"] for r in surveys)}


def needs_action(reason):
    if not reason:
        return False
    if reason.startswith(NO_MATCH) or reason=="等待选择阶段":
        return True
    return not any(w in reason for w in WAITS)


def stalled_items(queue):
    groups = {}
    for iid,(pos,sid,worker,reason) in queue.items():
        # A dependency wait has no queue position; one on a file-less upstream still needs a person once.
        if worker or not needs_action(reason) or (pos is None and reason!="等待选择阶段" and NO_FILES not in reason):
            continue
        groups.setdefault((sid,reason),[]).append(iid)
    return sorted(groups.items(),key=lambda pair:-len(pair[1]))


def queue_problems(queue, by_id):
    return [(by_id.get(sid,{}).get("name",sid),reason.removeprefix(NO_MATCH),len(ids))
            for (sid,reason),ids in stalled_items(queue)]


def problem_text(problems, limit=2):
    if not problems:
        return ""
    total = sum(count for *_,count in problems)
    parts = [f"{stage}：{reason}" for stage,reason,_ in problems[:limit]]
    more = f" 等 {len(problems)} 类原因" if len(problems)>limit else ""
    return f"{total} 项无法自动派出 · "+"；".join(parts)+more


def stage_candidates(stage, roster):
    """Workers that could ever take this stage, ignoring per-item metadata filters and transient limits."""
    from .stage_assignment import named
    from . import adapters
    required = set(stage.get("required_capabilities",[]))
    ordered = is_review(stage) and bool(review_order(stage))
    return [w for w in roster if (stage["kind"]=="script")==(w["backend"]=="script")
            and required.issubset(json.loads(w["tags"]))
            and not adapters.stage_problem(adapters.get(w["backend"]),stage)
            and (review_rank(stage,w) is not None if ordered else not routed_only(w) or named(stage,w))]


def coverage(db, flow, *, check_programs=False):
    """Stages that no enabled, logged-in worker can take. Items reaching them would sit in the queue."""
    from .accounts import needs_account
    roster = worker_roster(db)
    gaps = []
    for stage in flow["stages"]:
        if stage["kind"] not in ("agent","script"):
            continue
        usable = stage_candidates(stage,roster)
        enabled = [w for w in usable if w["role"]!="DISABLED" and not w["auth_error"] and not needs_account(w)]
        if enabled:
            if check_programs:
                from .runner import executable
                if not any(executable(w["backend"],w["executable"]) for w in enabled):
                    names = "、".join(w["name"] for w in enabled)
                    gaps.append(f"{stage['name']}：未找到 {names} 的程序，安装或修正工人程序路径后自动恢复")
            continue
        if usable:
            detail = "、".join(w["name"]+" "+availability(w,time.time()) for w in usable)
        else:
            kind = "本地脚本" if stage["kind"]=="script" else "模型"
            needed = "、".join(stage.get("required_capabilities",[]))
            detail = f"没有{kind}工人具备能力 {needed}" if needed else f"没有{kind}工人"
        gaps.append(f"{stage['name']}：{detail}")
    return gaps


def worker_alerts(db, now=None):
    """Enabled workers that cannot take work right now and why."""
    now = time.time() if now is None else now
    alerts = []
    for w in worker_roster(db):
        if w["role"]=="DISABLED":
            continue
        reason = availability(w,now)
        if reason and not reason.startswith("并发已满"):
            alerts.append(f"{w['name']} · {reason}"+(f" · {w['error'][:120]}" if w["error"] else ""))
    return alerts


def integration_gaps(db, pid):
    """Stages that write into the game project (their prompt reads metadata.integration) in a task group that has
    no writable game project linked and whose work items give no integration details: the worker can only ask."""
    from pathlib import Path
    from .flows import project_flow
    row = db.execute("SELECT path FROM projects WHERE id=?",(pid,)).fetchone()
    if row is None:
        return []
    flow = project_flow(db,pid)
    spaces = flow.get("workspaces") or {}
    if any(s.get("git_write") or s.get("access")=="write" for s in spaces.values()):
        return []
    mode = db.execute("SELECT delivery_mode FROM projects WHERE id=?",(pid,)).fetchone()
    if mode and mode[0]=="files":
        return []
    if db.execute("SELECT 1 FROM work_items WHERE project=? AND status!='DONE' AND metadata LIKE '%\"integration\"%'",(pid,)).fetchone():
        return []
    pack = Path(row["path"]).parent
    gaps = []
    from .group_policy import integration_stages
    integration = set(integration_stages(flow,pack))
    for stage in flow["stages"]:
        if stage["id"] in integration and stage.get("game_project","write")=="write":
            gaps.append(f"「{stage['name']}」要把成品接入游戏工程，但这个任务组没有关联游戏工程，工作项也没写接入信息，"
                        "请将接入阶段移交项目侧，在工作台配置文件交付和预览核验。")
    return gaps

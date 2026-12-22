"""阶段分工：谁优先接哪个阶段——属于任务组设定，不属于流程。

流程只说明一个阶段需要什么能力（required_capabilities）。具体由谁来做是任务组的安排：
- 偏好只决定先找谁，从不排除其他具备能力的工人——首选不可用时，调度和「指定工人重跑」都能找到别人；
- 可以带条件，例如「ruling = 定稿返修 时优先 Kimi Code」；
- 勾选了「只接指定给它的阶段」的工人（例如 Kimi Code），只接这里点了它名字、且条件满足的阶段。
验收阶段的名单（验收指派）同样存在任务组里。旧流程里的 worker_routes / review_order 会被自动迁到这里并从流程文件中删除。"""
import json
import re
import time

import yaml

LEGACY = ("worker_routes","review_order")


def ensure(db):
    db.execute("""CREATE TABLE IF NOT EXISTS stage_preferences (
        id INTEGER PRIMARY KEY, project INTEGER NOT NULL REFERENCES projects, stage TEXT NOT NULL,
        worker TEXT NOT NULL, conditions TEXT NOT NULL DEFAULT '{}', position INTEGER NOT NULL DEFAULT 0,
        created REAL NOT NULL, UNIQUE(project,stage,worker,conditions))""")


def preferences(db, pid):
    """{stage: [{"worker": backend or worker id, "when": {...}, "rank": n}, …]}. Entries with the same rank are equals
    (they share the queue); a lower rank is asked first."""
    found = {}
    for row in db.execute("""SELECT stage,worker,conditions,position FROM stage_preferences WHERE project=?
                             ORDER BY stage,position,id""",(pid,)):
        worker = int(row["worker"][1:]) if row["worker"].startswith("#") else row["worker"]
        found.setdefault(row["stage"],[]).append({"worker":worker,"when":json.loads(row["conditions"] or "{}"),
                                                   "rank":row["position"]})
    return found


def listing(db, pid):
    return [dict(r) for r in db.execute("""SELECT id,stage,worker,conditions,position FROM stage_preferences
                                            WHERE project=? ORDER BY stage,position,id""",(pid,))]


def add(db, pid, stage, worker, conditions=None):
    from .store import event, transaction
    key = f"#{worker}" if isinstance(worker,int) else str(worker)
    conditions = {str(k).strip():str(v).strip() for k,v in (conditions or {}).items() if str(k).strip()}
    with transaction(db):
        position = db.execute("SELECT coalesce(max(position),-1)+1 FROM stage_preferences WHERE project=? AND stage=?",
                              (pid,stage)).fetchone()[0]
        db.execute("""INSERT OR IGNORE INTO stage_preferences(project,stage,worker,conditions,position,created)
                      VALUES(?,?,?,?,?,?)""",(pid,stage,key,json.dumps(conditions,ensure_ascii=False,sort_keys=True),
                                              position,time.time()))
        event(db,"POLICY",f"阶段分工：「{stage}」优先 {key}"+(f"（{describe_when(conditions)}）" if conditions else ""),pid)


def remove(db, preference_id):
    from .store import event, transaction
    with transaction(db):
        row = db.execute("SELECT project,stage,worker FROM stage_preferences WHERE id=?",(preference_id,)).fetchone()
        if row:
            db.execute("DELETE FROM stage_preferences WHERE id=?",(preference_id,))
            event(db,"POLICY",f"阶段分工：「{row['stage']}」不再优先 {row['worker']}",row["project"])


def describe_when(conditions):
    return "、".join(f"{k} = {v}" for k,v in conditions.items())


def matches(entry, worker, metadata):
    target = entry["worker"]
    if target not in (worker["backend"],worker["id"]):
        return False
    if isinstance(metadata,str):
        metadata = json.loads(metadata or "{}")
    return all(str((metadata or {}).get(k,""))==str(v) for k,v in entry.get("when",{}).items())


def rank(stage, worker, metadata):
    """Position of the first preference that names this worker and whose conditions hold; None if not preferred."""
    for index,entry in enumerate(stage.get("prefer") or []):
        if matches(entry,worker,metadata):
            return entry.get("rank",index)
    return None


def named(stage, worker):
    """Whether any preference names this worker at all, conditions aside."""
    return any(entry["worker"] in (worker["backend"],worker["id"]) for entry in stage.get("prefer") or [])


def runtime(flow, prefs, reviews):
    """The flow as the scheduler uses it: legacy keys dropped, the group's preferences and review lists attached."""
    stages = []
    for stage in flow["stages"]:
        legacy_routes = stage.get("worker_routes")
        legacy_order = stage.get("review_order")
        stage = {k:v for k,v in stage.items() if k not in LEGACY}
        sid = stage["id"]
        if sid in prefs:
            stage["prefer"] = prefs[sid]
        elif legacy_routes:                 # an unmigrated flow behaves the new way too
            stage["prefer"] = [{"worker":b,"when":dict(w or {}),"rank":0} for b,w in legacy_routes.items()]
        if sid in reviews:
            stage["review_order"] = reviews[sid]
        elif legacy_order:
            stage["review_order"] = list(legacy_order)
        stages.append(stage)
    return {**flow,"stages":stages}


def strip_source(source):
    """Flow text without worker choices. Keeps the author's layout when the keys sit on their own lines."""
    text = re.sub(r"(?m)^[ \t]*(?:worker_routes|review_order):[ \t]*[\[{][^\n]*\n?","",source)    # one-line values only
    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError:
        data = None
    if data is None or any(k in s for s in data.get("stages",[]) for k in LEGACY):   # block style: rewrite the YAML
        data = yaml.safe_load(source)
        for s in data["stages"]:
            for k in LEGACY:
                s.pop(k,None)
        text = yaml.safe_dump(data,allow_unicode=True,sort_keys=False,width=200)
    return text


def absorb(db, pid, flow):
    """Move a flow's worker_routes / review_order into this group's settings (unless the group already has its own)."""
    have = {r[0] for r in db.execute("SELECT DISTINCT stage FROM stage_preferences WHERE project=?",(pid,))}
    reviewed = {r[0] for r in db.execute("SELECT stage FROM review_assignments WHERE project=?",(pid,))}
    moved = 0
    now = time.time()
    for stage in flow.get("stages",[]):
        sid = stage["id"]
        routes = stage.get("worker_routes") or {}
        if routes and sid not in have and "review_order" not in stage:
            for backend,when in routes.items():
                db.execute("""INSERT OR IGNORE INTO stage_preferences(project,stage,worker,conditions,position,created)
                              VALUES(?,?,?,?,0,?)""",(pid,sid,backend,json.dumps(when or {},ensure_ascii=False,sort_keys=True),now))
                moved += 1
        if stage.get("review_order") and sid not in reviewed:
            db.execute("INSERT OR IGNORE INTO review_assignments(project,stage,workers) VALUES(?,?,?)",
                       (pid,sid,json.dumps(list(stage["review_order"]))))
            moved += 1
    return moved


def has_legacy(source):
    try:
        data = yaml.safe_load(source) or {}
    except yaml.YAMLError:
        return False
    return any(k in s for s in data.get("stages",[]) or [] for k in LEGACY)


SEED_FILE = "stage_assignment.yaml"


def seed(db, pid, pack):
    """Apply a pack's suggested stage assignment to a task group that has none yet (new groups only)."""
    from pathlib import Path
    path = Path(pack)/SEED_FILE
    if not path.is_file():
        return 0
    data = yaml.safe_load(path.read_text("utf-8")) or {}
    if db.execute("SELECT 1 FROM stage_preferences WHERE project=?",(pid,)).fetchone():
        return 0
    now = time.time()
    count = 0
    for stage,entries in (data.get("prefer") or {}).items():
        for entry in entries or []:
            worker,when = (entry,{}) if isinstance(entry,(str,int)) else (entry.get("worker"),entry.get("when") or {})
            key = f"#{worker}" if isinstance(worker,int) else str(worker)
            rank = 0 if isinstance(entry,(str,int)) else int(entry.get("rank",0))
            db.execute("""INSERT OR IGNORE INTO stage_preferences(project,stage,worker,conditions,position,created)
                          VALUES(?,?,?,?,?,?)""",(pid,stage,key,json.dumps(when,ensure_ascii=False,sort_keys=True),rank,now))
            count += 1
    for stage,order in (data.get("review") or {}).items():
        db.execute("INSERT OR IGNORE INTO review_assignments(project,stage,workers) VALUES(?,?,?)",(pid,stage,json.dumps(list(order))))
        count += 1
    return count


def copy(db, source_pid, target_pid):
    """A task group made by copying another one starts with the same stage assignment."""
    db.execute("""INSERT OR IGNORE INTO stage_preferences(project,stage,worker,conditions,position,created)
                  SELECT ?,stage,worker,conditions,position,? FROM stage_preferences WHERE project=?""",
               (target_pid,time.time(),source_pid))
    db.execute("""INSERT OR IGNORE INTO review_assignments(project,stage,workers)
                  SELECT ?,stage,workers FROM review_assignments WHERE project=?""",(target_pid,source_pid))

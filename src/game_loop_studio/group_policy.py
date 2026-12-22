"""任务组设定：交付方式、完成标准与本组规则——写一次，所有工人和人工签收都按它来。

- 交付方式：只交付文件（游戏接入交给项目 Agent，去掉流程里接入游戏工程的阶段），由项目侧接入和实机验收。
- 完成标准：本组怎样才算做完。所有工人的交接说明、人工签收的问题都附上这一段，不再各写各的。
- 本组规则：你在某个决定里给出的判断，勾选「作为本组规则」后，以后所有阶段的工人都会遵守。"""
import time
from pathlib import Path

import yaml

from . import flows, store

FILES = "files"
INTEGRATE = "integrate"
MODES = {FILES:"只交付文件",INTEGRATE:"接入游戏工程"}
STANDARDS = {
    FILES:"只交付文件：成品按交付目录和清单交付即算完成。游戏内接入由游戏项目的 Agent 按交付报告完成，不在本组验收；"
          "不要把游戏内实测或接入证据作为通过条件，也不要因为缺少接入信息停下来提问。触发、总线、空间化等接入建议写进交付说明。",
    INTEGRATE:"接入游戏工程：成品要在游戏工程的自动化副本里接入并能在游戏内触发，验收以游戏内实测为准。"
              "只改接入所需的资源与配置，提交到自动化分支，禁止 push。",
}


def ensure(db):
    """Schema for task group settings (called from schema.init)."""
    columns = {r["name"] for r in db.execute("PRAGMA table_info(projects)")}
    for name in ("delivery_mode","done_standard","evidence_scope"):
        if name not in columns:
            db.execute(f"ALTER TABLE projects ADD COLUMN {name} TEXT")
    db.execute("""CREATE TABLE IF NOT EXISTS group_rules (
        id INTEGER PRIMARY KEY, project INTEGER NOT NULL REFERENCES projects, text TEXT NOT NULL,
        source TEXT NOT NULL DEFAULT '', active INTEGER NOT NULL DEFAULT 1, created REAL NOT NULL,
        UNIQUE(project,text))""")


def integration_stages(flow, pack):
    """Stages that require a game build. Older packs identify writers in their prompt."""
    found = []
    for stage in flow["stages"]:
        space = (flow.get("workspaces") or {}).get(stage.get("workdir"), {})
        if (stage.get("game_project") in ("write","test","evidence")
                or stage.get("skip_if","").replace(" ", "").replace('"', "'") == "item.metadata.execution_owner!='project'"
                or ((space.get("git_write") or (stage.get("workdir") == "game" and space.get("access") == "write"))
                    and stage.get("sandbox_mode") != "read-only")):
            found.append(stage["id"])
            continue
        prompt = stage.get("prompt_file")
        if stage.get("kind")!="agent" or not prompt:
            continue
        try:
            if "metadata.integration" in (Path(pack)/prompt).read_text("utf-8"):
                found.append(stage["id"])
        except OSError:
            continue
    return found


def pack_dir(db, pid):
    row = db.execute("SELECT path FROM projects WHERE id=?",(pid,)).fetchone()
    if row is None:
        raise ValueError("这个任务组已经不存在")
    return Path(row["path"]).parent


def settings(db, pid):
    row = db.execute("SELECT delivery_mode,done_standard FROM projects WHERE id=?",(pid,)).fetchone()
    rules = [dict(r) for r in db.execute("""SELECT id,text,source,created FROM group_rules
                                            WHERE project=? AND active=1 ORDER BY id""",(pid,))]
    return {"mode":FILES,"standard":row["done_standard"] or "","rules":rules,
            "integration_stages":[],"integration_names":[],"game_path":""}



EVIDENCE = {
    FILES:"交付目录里的文件本身，以及工作台和工人在本阶段生成的预览（截图、四视图、独立加载截图、频谱、对比图等）。"
          "游戏内场景实测不在本组验收范围，由游戏项目的 Agent 接入后完成。",
    INTEGRATE:"交付文件与预览，加上自动化副本里接入后的游戏内截图、触发记录与运行日志。",
}


def evidence_scope(db, pid):
    """What a reviewer of this group may ask for. Evidence outside it is never a reason to ask a person."""
    row = db.execute("SELECT evidence_scope,delivery_mode FROM projects WHERE id=?",(pid,)).fetchone()
    if not row:
        return ""
    return row["evidence_scope"] or EVIDENCE[FILES]


def set_evidence(db, pid, text):
    with store.transaction(db):
        db.execute("UPDATE projects SET evidence_scope=? WHERE id=?",((text or "").strip() or None,pid))
        store.event(db,"POLICY","已更新本组复核认可的证据范围",pid)


def prompt_context(db, pid):
    """What every worker and every sign-off question of this group carries."""
    row = db.execute("SELECT done_standard FROM projects WHERE id=?",(pid,)).fetchone()
    rules = [r[0] for r in db.execute("SELECT text FROM group_rules WHERE project=? AND active=1 ORDER BY id",(pid,))
             if not trivial(r[0])]    # "ok" saved as a rule tells a worker nothing; older versions let that through
    return {"standard":(row["done_standard"] or "") if row else "","rules":rules,"evidence":evidence_scope(db,pid)}


def gate_question(db, pid, question):
    context = prompt_context(db,pid)
    return (question+(f"\n\n本组完成标准：{context['standard']}" if context["standard"] else "")
            +(f"\n认可的证据：{context['evidence']}" if context.get("evidence") else ""))


def set_standard(db, pid, text):
    with store.transaction(db):
        db.execute("UPDATE projects SET done_standard=? WHERE id=?",((text or "").strip() or None,pid))
        store.event(db,"POLICY","已更新本组完成标准",pid)


def add_rule(db, pid, text, source=""):
    text = " ".join((text or "").split())
    if not text:
        raise ValueError("规则内容是空的")
    if trivial(text):
        raise ValueError(f"「{text}」太笼统，当不了规则：写清楚以后遇到什么情况、工人该怎么处理")
    with store.transaction(db):
        db.execute("""INSERT INTO group_rules(project,text,source,created) VALUES(?,?,?,?)
                      ON CONFLICT(project,text) DO UPDATE SET active=1,source=excluded.source""",(pid,text,source,time.time()))
        store.event(db,"POLICY",f"新增本组规则：{text[:80]}",pid)
    return text


def remove_rule(db, rule_id):
    with store.transaction(db):
        row = db.execute("SELECT project,text FROM group_rules WHERE id=?",(rule_id,)).fetchone()
        if row:
            db.execute("UPDATE group_rules SET active=0 WHERE id=?",(rule_id,))
            store.event(db,"POLICY",f"停用本组规则：{row['text'][:80]}",row["project"])


def without_stages(flow, removed):
    """The flow with `removed` stages taken out and every route through them joined up to where they led."""
    by_id = {s["id"]:s for s in flow["stages"]}
    def onward(sid,seen=()):
        while sid in removed and sid not in seen:
            seen = (*seen,sid)
            sid = by_id[sid].get("transitions",{}).get("PASS")
        return sid
    stages = []
    for stage in flow["stages"]:
        if stage["id"] in removed:
            continue
        stage = dict(stage)
        routes = dict(stage.get("transitions",{}))
        for verdict, target in routes.items():
            dest = stage.get("files_rework") if verdict=="REWORK" and target in removed else None
            dest = dest or onward(target)
            if dest!=target:
                routes[verdict] = dest
        if routes:
            stage["transitions"] = routes
        if removed and stage.get("files_question"):
            stage["question"] = stage["files_question"]
        stages.append(stage)
    result = {**flow,"stages":stages}
    if flow.get("entry") in removed:
        result["entry"] = onward(flow["entry"])
    return result,{sid:onward(sid) for sid in removed}


def delivery_flow(flow, pack):
    """Remove old project-side stages and every saved path that could restore them."""
    removed = set(integration_stages(flow, pack))
    projected, _ = without_stages(flow, removed)
    if removed and all(s["kind"] == "terminal" for s in projected["stages"]):
        raise ValueError("流程中只有项目侧接入或实机验收，请先设置 Studio 的文件交付阶段")
    projected.pop("game_variant", None)
    spaces = projected.get("workspaces", {})
    retired = {key for key, spec in spaces.items() if spec.get("git_write") or spec.get("worktree_mode")
               or (key == "game" and spec.get("access") == "write")}
    if retired:
        projected["workspaces"] = {key: v for key,v in spaces.items() if key not in retired}
        if "context_files" in projected:
            projected["context_files"] = [c for c in projected["context_files"] if c["workspace"] not in retired]
    for stage in projected["stages"]:
        if stage.get("workdir") in retired:
            stage.pop("workdir")
        if stage.get("skip_if","").replace(" ", "").replace('"', "'") == "item.metadata.execution_owner=='project'":
            stage.pop("skip_if")
        if stage.get("prepare_script") == "scripts/capture.py" and stage.get("scene_review_prompt"):
            stage["name"] = stage["name"].replace("实机","独立模型预览")
            stage.pop("scene_review_prompt")
        if stage.get("sandbox_mode") == "danger-full-access":
            stage["sandbox_mode"] = "workspace-write"
        stage.pop("git_commit", None)
        stage.pop("context_writes", None)
    return projected


def set_delivery(db, home, pid, mode, game_path="", integration_notes=""):
    """Older clients may still request the retired integrate mode."""
    from .production_boundary import PROJECT_SIDE
    if mode != FILES or game_path:
        raise ValueError(PROJECT_SIDE)
    path = pack_dir(db,pid)/"workflow.yaml"
    with store.transaction(db):
        flows.activate(db,path)
        row = db.execute("SELECT done_standard FROM projects WHERE id=?",(pid,)).fetchone()
        standard = row[0] if row[0] and row[0] not in STANDARDS.values() else STANDARDS[FILES]
        db.execute("UPDATE projects SET delivery_mode=?,done_standard=? WHERE id=?",(FILES,standard,pid))
    if integration_notes.strip():
        add_rule(db,pid,"项目侧接入说明："+integration_notes,"任务组设定")
    return PROJECT_SIDE


TRIVIAL = {"ok","okay","同意","通过","可以","好","行","没问题","确认","批准"}
HINT_AFTER = 3
THEMES = (
    (r"实测|实机|游戏内|场景证据|装配|潮位|镜头|接入",
     "缺少游戏内实测时不必等人确认，按本项验收标准和本阶段生成的截图、预览判断"),
    (r"主美|项目方|美术总监|拍板|裁定|定稿",
     "细节与原稿有小偏差但满足验收标准时直接通过，不需要主美逐件确认；偏差影响识别或比例时打回并写明"),
    (r"原稿|工单|不一致|矛盾|未写明|未明确|不清楚|歧义",
     "原稿与工单表述不一致时以工单为准，工单没写明的细节按原稿判断"),
)


def trivial(notes):
    text = re_sub_space(notes).lower().strip("。.!！ ")
    return len(text)<=4 or text in TRIVIAL


def re_sub_space(text):
    return " ".join(str(text or "").split())


def rule_hint(db, pid, stage):
    """After a person waves the same kind of question through several times, a rule they can adopt, or None."""
    import re
    if db.execute("SELECT 1 FROM settings WHERE key=?",(f"rule_hint_off:{pid}:{stage}",)).fetchone():
        return None
    recent = db.execute("""SELECT d.action,d.notes,d.question FROM decisions d JOIN work_items i ON i.id=d.item
        WHERE i.project=? AND d.reason='WORKER_QUESTION' AND d.resolved IS NOT NULL
        AND EXISTS (SELECT 1 FROM stage_runs r WHERE r.item=d.item AND r.stage=? AND r.verdict='NEED_HUMAN')
        ORDER BY d.resolved DESC LIMIT 6""",(pid,stage)).fetchall()
    waved = [r for r in recent if r["action"]=="accept" and trivial(r["notes"])]
    if len(waved)<HINT_AFTER:
        return None
    text = " ".join(r["question"] or "" for r in waved)
    parts = [advice for pattern,advice in THEMES if re.search(pattern,text)]
    flow = flows.project_flow(db,pid)
    name = next((s.get("name",stage) for s in flow["stages"] if s["id"]==stage),stage)
    body = "；".join(parts) or "工人因无法判断而提问、但交付满足本项验收标准时直接通过"
    return {"count":len(waved),"stage":stage,"stage_name":name,"text":f"「{name}」：{body}。"}


def dismiss_hint(db, pid, stage):
    with store.transaction(db):
        store.set_setting(db,f"rule_hint_off:{pid}:{stage}","1")

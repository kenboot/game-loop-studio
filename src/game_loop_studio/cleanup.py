"""清理磁盘空间：只删工作台自己生成、任务完成后不再需要的东西。

会清理：已完成工作项的运行草稿（工人试做的脚本、测试输出、诊断目录）、过长的日志、
已确认任务书的规划目录、旧的工人探测目录、多余的备份，以及已完成任务组里干净的自动化工作副本（分支保留）。
不会碰：外包交付目录、输入包、游戏工程本身、数据库、工人账号文件夹，以及交付报告引用到的证据文件。"""
import json
import shutil
import time
from pathlib import Path

from . import flows, store

KEEP = {"result.json","input.json","preparation.json"}        # small records of what a run was asked and returned
LOGS = {"output.log","provider.log","errors.log"}
LOG_TAIL = 256*1024
PROBE_DAYS = 7
KEEP_BACKUPS = 5
CATEGORIES = {
    "runs":("运行草稿","已完成工作项的运行目录里，工人试做的脚本、测试输出和诊断文件；保留结果、交付证据和日志末尾"),
    "planning":("任务书规划目录","已确认或已放弃的任务书，AI 规划时留下的临时目录；Loop 助手设计后没有采用的流程草案"),
    "probes":("工人探测目录",f"{PROBE_DAYS} 天前的连接测试与环境检测临时目录"),
    "backups":("旧备份",f"只保留最近 {KEEP_BACKUPS} 份数据库备份；30 天前删除任务组时移走的流程包"),
    "worktrees":("自动化工作副本","已全部完成的任务组在游戏工程旁建的 git 工作副本；没有未提交改动才移除，分支和提交都保留"),
}


def size_of(path):
    path = Path(path)
    if path.is_file():
        return path.stat().st_size
    total = 0
    for p in path.rglob("*"):
        try:
            if p.is_file():
                total += p.stat().st_size
        except OSError:
            pass
    return total


def human(size):
    for unit,step in (("GB",1<<30),("MB",1<<20),("KB",1<<10)):
        if size>=step:
            return f"{size/step:.1f} {unit}"
    return f"{size} B"


def auto_enabled(db):
    row = db.execute("SELECT value FROM settings WHERE key='auto_cleanup'").fetchone()
    return bool(row and row[0]=="1")


def groups(db, pid=None):
    return [r["id"] for r in db.execute("SELECT id FROM projects WHERE ? IS NULL OR id=?",(pid,pid))]


def protected_paths(db, home):
    """A group may refer to another group's run, even after the referring group is deleted."""
    keep = set()
    def protect(path):
        if isinstance(path,str) and path:
            keep.add(Path(path).absolute())
            keep.add(Path(path).resolve())

    for row in db.execute("SELECT metadata FROM work_items"):
        meta = json.loads(row["metadata"])
        protect(meta.get("delivery"))
        protect(meta.get("package"))
    for run in db.execute("SELECT result FROM stage_runs WHERE result LIKE '%attachments%' OR result LIKE '%publication%'"):
        receipt = json.loads(run["result"])
        for path in receipt.get("attachments",[]) or []:
            protect(path)
        for file in receipt.get("publication",[]) or []:
            protect(file.get("source"))
    for report in (Path(home)/"handoff").glob("*/handoff.json"):
        for item in json.loads(report.read_text("utf-8-sig"))["items"]:
            protect(item.get("delivery_dir"))
            for key in ("delivered_files","delivery_files","evidence"):
                for entry in item.get(key,[]):
                    protect(entry.get("path"))
    return keep,{parent for path in keep for parent in path.parents}


def run_targets(db, home, pid=None, *, protection=None):
    """(path, bytes, action) for scratch inside the run folders of finished work items."""
    targets = []
    runs_root = Path(home)/"runs"
    keep,parents = protection or protected_paths(db,home)
    def inspect(entry,top_level=False):
        actual = entry.resolve()
        if actual in keep or any(p in keep for p in actual.parents) or entry.is_symlink() or entry.is_junction():
            return
        if actual in parents:
            if entry.is_dir():
                for child in entry.iterdir():
                    inspect(child)
            return
        if top_level and entry.name in KEEP:
            return
        if top_level and entry.is_file() and entry.name in LOGS:
            size = entry.stat().st_size
            if size>LOG_TAIL*2:
                targets.append((entry,size-LOG_TAIL,"truncate"))
        else:
            targets.append((entry,size_of(entry),"delete"))

    for pid_ in groups(db,pid):
        for item in db.execute("SELECT id FROM work_items WHERE project=? AND status='DONE'",(pid_,)).fetchall():
            for run in db.execute("SELECT id FROM stage_runs WHERE item=? AND status!='RUNNING'",(item["id"],)):
                folder = runs_root/str(run["id"])
                if not folder.is_dir() or folder.is_symlink() or folder.is_junction():
                    continue
                for entry in folder.iterdir():
                    inspect(entry,top_level=True)
    return targets


def planning_targets(db, home, pid=None):
    root = Path(home)/"planning"
    if not root.is_dir():
        return design_targets(home) if pid is None else []
    open_briefs = {str(r["id"]) for r in db.execute("SELECT id FROM briefs WHERE status IN ('DRAFT','PLANNING')")}
    scope = None if pid is None else {str(r["id"]) for r in db.execute("SELECT id FROM briefs WHERE project=?",(pid,))}
    found = [(p,size_of(p),"delete") for p in root.iterdir()
             if p.is_dir() and p.name not in open_briefs and (scope is None or p.name in scope)]
    return found+design_targets(home) if pid is None else found


def design_targets(home):
    """Flow drafts Loop 助手 made for a brief and nobody applied (applied ones are removed on use)."""
    root = Path(home)/"designs"
    cutoff = time.time()-86400
    return [(p,size_of(p),"delete") for p in root.iterdir() if p.is_dir() and p.stat().st_mtime<cutoff] if root.is_dir() else []


def probe_targets(home):
    root = Path(home)/"probes"
    cutoff = time.time()-PROBE_DAYS*86400
    return [(p,size_of(p),"delete") for p in root.iterdir() if p.is_dir() and p.stat().st_mtime<cutoff] if root.is_dir() else []


def backup_targets(home):
    root = Path(home)/"backups"
    if not root.is_dir():
        return []
    dbs = sorted((p for p in root.glob("studio-*.db")),key=lambda p:p.stat().st_mtime,reverse=True)
    old_packs = [p for p in root.glob("pack-*") if p.is_dir() and p.stat().st_mtime<time.time()-30*86400]
    return [(p,size_of(p),"delete") for p in dbs[KEEP_BACKUPS:]+old_packs]


def worktree_targets(db, home, pid=None):
    from .handoff import checkout
    from .workspaces import WorkspaceBlocked,git
    targets = []
    for pid_ in groups(db,pid):
        row = db.execute("SELECT count(*) total,sum(status='DONE') done FROM work_items WHERE project=?",(pid_,)).fetchone()
        if not row["total"] or row["done"]!=row["total"]:
            continue
        flow = flows.project_flow(db,pid_)
        for key in (flow.get("workspaces") or {}):
            info = checkout(home,flow,key)
            if not info or not Path(info["checkout"]).is_dir():
                continue
            try:
                if git(info["checkout"],"status","--porcelain","--untracked-files=all"):
                    continue          # unfinished edits: never remove
            except (WorkspaceBlocked,OSError):
                continue
            targets.append((Path(info["checkout"]),size_of(info["checkout"]),"worktree:"+info["repository"]))
    return targets


def scan(db, home, pid=None):
    """What could be cleaned, by category: {key: {"label","about","bytes","count","targets"}}."""
    keep,parents = protected_paths(db,home)
    found = {"runs":run_targets(db,home,pid,protection=(keep,parents)),"planning":planning_targets(db,home,pid),
             "probes":probe_targets(home) if pid is None else [],"backups":backup_targets(home) if pid is None else [],
             "worktrees":worktree_targets(db,home,pid)}
    for key in ("planning","probes","backups","worktrees"):
        found[key] = [t for t in found[key] if (path:=t[0].resolve()) not in parents and path not in keep
                      and not any(p in keep for p in path.parents)]
    return {key:{"label":CATEGORIES[key][0],"about":CATEGORIES[key][1],"bytes":sum(t[1] for t in targets),
                 "count":len(targets),"targets":targets} for key,targets in found.items()}


def apply(db, home, keys, pid=None):
    """Clean the chosen categories. Returns (bytes freed, problems)."""
    from .workspaces import WorkspaceBlocked,git
    plan = scan(db,home,pid)
    freed,problems = 0,[]
    for key in keys:
        for path,size,action in plan.get(key,{}).get("targets",[]):
            try:
                if action=="truncate":
                    with open(path,"rb") as stream:
                        stream.seek(-LOG_TAIL,2)
                        tail = stream.read()
                    Path(path).write_bytes(b"[clean-up kept the last 256 KB]\n"+tail)
                elif action.startswith("worktree:"):
                    git(action.partition(":")[2],"worktree","remove",str(path))
                elif Path(path).is_dir():
                    shutil.rmtree(path)
                else:
                    Path(path).unlink()
                freed += size
            except (OSError,WorkspaceBlocked) as exc:
                problems.append(f"{path}：{exc}")
    if freed:
        with store.transaction(db):
            store.event(db,"CLEANUP",f"清理磁盘空间，释放 {human(freed)}"+(f"，{len(problems)} 项未能删除" if problems else ""),pid)
    return freed,problems

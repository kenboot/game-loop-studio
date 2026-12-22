"""任务组交付报告：一个任务组做完后，写清楚每件成品在哪、长什么样、谁签的字、游戏工程那边还差哪一步。

报告写到 <数据目录>/handoff/<任务组归档键>/handoff.json（给项目 Agent 读）和 handoff.md（给人看）。
任务组全部完成时自动生成，也可在「交付报告」页或命令行 `game-loop-studio handoff <任务组编号>` 生成。"""
import json
import os
import time
from pathlib import Path

from . import delivery_gate, flows, store
from .store import file_sha256 as sha256
from .workflow import absolute_delivery, parse, stages
from .workspaces import worktree_info as checkout

HASH_LIMIT = 64*1024*1024          # larger files are listed by size only
MAX_FILES = 400                    # per delivery folder


def folder(home, flow_key):
    return Path(home)/"handoff"/flow_key


def project_folder(db, home, pid):
    row = db.execute("SELECT coalesce(handoff_key,flow_key) FROM projects WHERE id=?",(pid,)).fetchone()
    if not row:
        raise ValueError("这个任务组已经不存在")
    return folder(home,row[0])


def describe_file(path, base=None):
    path = Path(path)
    entry = {"path":str(path),"exists":path.is_file()}
    if base is not None:
        try:
            entry["relative"] = str(path.relative_to(base)).replace("\\","/")
        except ValueError:
            pass
    if entry["exists"]:
        size = path.stat().st_size
        entry["bytes"] = size
        if size<=HASH_LIMIT:
            entry["sha256"] = sha256(path)
    return entry


def product_files(item):
    """Older reports could list draft evidence among delivered files. Use the formal directory when registered."""
    root = Path(item["delivery_dir"]) if item.get("delivery_dir") else None
    files = item.get("delivered_files", [])
    if root is None:
        return files
    return [entry for entry in files if Path(entry["path"]).is_relative_to(root)]


def listing(root):
    root = Path(root)
    files = sorted(p for p in root.rglob("*") if p.is_file())
    return [describe_file(p,root) for p in files[:MAX_FILES]],len(files)>MAX_FILES


def git_state(info):
    from .workspaces import WorkspaceBlocked,git
    state = dict(info,exists=Path(info["checkout"]).is_dir(),commits=[],changed_files=[],uncommitted=[])
    try:
        base = git(info["repository"],"merge-base","HEAD",info["branch"])
        log = git(info["repository"],"log","--format=%h %s",f"{base}..{info['branch']}")
        state["commits"] = [line for line in log.splitlines() if line.strip()]
        diff = git(info["repository"],"diff","--name-only",f"{base}..{info['branch']}")
        state["changed_files"] = [line for line in diff.splitlines() if line.strip()]
        state["base"] = base[:12]
        if state["exists"]:
            dirty = git(info["checkout"],"status","--porcelain","--untracked-files=all")
            state["uncommitted"] = [line[3:] for line in dirty.splitlines() if line.strip()]
    except (WorkspaceBlocked,OSError) as exc:
        state["error"] = str(exc)
    return state


def produces(stage):
    return "produce" in stage.get("required_capabilities",[])


def build(db, home, pid):
    home = Path(home)
    project = db.execute("SELECT * FROM projects WHERE id=?",(pid,)).fetchone()
    if project is None:
        raise ValueError("这个任务组已经不存在")
    flow = flows.project_flow(db,pid)
    by_id = stages(flow)
    stage_versions = {project["active_version"]:by_id}
    runs_root = (home/"runs").resolve()
    items = []
    removed = []
    counts = {"total":0,"done":0,"frozen":0,"open":0,"removed":0}
    for item in db.execute("SELECT * FROM batch_items WHERE project=? ORDER BY priority,id",(pid,)).fetchall():
        metadata = json.loads(item["metadata"] or "{}")
        if item["removed_from_batch"]:
            # Taken out of the batch by a person (a duplicate, say): not part of the delivery, listed once at the end.
            gone = metadata["removed"]
            counts["removed"] += 1
            removed.append({"id":item["external_id"],"title":item["title"],"reason":gone.get("reason",""),
                            "at":time.strftime("%Y-%m-%d %H:%M:%S",time.localtime(gone.get("at",0)))})
            continue
        counts["total"] += 1
        key = "done" if item["status"]=="DONE" else "frozen" if item["status"]=="FROZEN" else "open"
        counts[key] += 1
        runs = db.execute("""SELECT r.*,w.name worker_name FROM stage_runs r LEFT JOIN workers w ON w.id=r.worker
                             WHERE r.item=? ORDER BY r.id""",(item["id"],)).fetchall()
        final, workers_by_stage, evidence_run = {},{},{}
        for run in runs:
            if run["worker"] is not None:
                workers_by_stage[run["stage"]] = run["id"]
            if run["verdict"]=="PASS":
                final[run["stage"]] = run
                evidence_run[run["stage"]] = workers_by_stage.get(run["stage"],run["id"])
        metadata = absolute_delivery(flow,metadata)
        delivery = metadata.get("delivery")
        package = metadata.get("package")
        delivery_root = Path(delivery).resolve() if delivery else None
        if delivery_root:
            delivery = str(delivery_root)
        input_root = Path(package).resolve() if package else None
        delivered,evidence = {},{}
        for sid,run in final.items():
            result = json.loads(run["result"] or "{}")
            if run["version"] not in stage_versions:
                source = db.execute("SELECT source FROM workflow_versions WHERE id=?",(run["version"],)).fetchone()[0]
                stage_versions[run["version"]] = stages(parse(source))
            stage = stage_versions[run["version"]].get(sid,{})
            prepared = set()
            if produces(stage) and stage.get("prepare_script"):
                proof = runs_root/str(evidence_run[sid])/"preparation.json"
                if proof.is_file():
                    receipt = json.loads(proof.read_text("utf-8-sig"))
                    prepared = {Path(a).resolve() for a in receipt.get("attachments",[])}
            for path in result.get("attachments",[]) or []:
                actual = Path(path).resolve()
                record = actual.is_relative_to(runs_root) and (actual.suffix.lower()==".log" or
                    actual.name in {"input.json","result.json","preparation.json"})
                official = delivery_root and actual.is_relative_to(delivery_root)
                source = input_root and actual.is_relative_to(input_root)
                product = not delivery_root and produces(stage) and not source and not record and actual not in prepared
                target = delivered if official or product else evidence
                if actual not in target:
                    target[actual] = describe_file(actual,delivery_root if official else None)
            if delivery_root:
                for published in result.get("publication",[]):
                    actual = Path(published["target"]).resolve()
                    if actual.is_relative_to(delivery_root) and actual not in delivered:
                        delivered[actual] = describe_file(actual,delivery_root)
        if delivery_root:
            declared,_ = delivery_gate.inspect(flow,metadata,all_matches=True)
            accepted = [(delivery_root/name).resolve() for name in (metadata.get("accepted_files") or {})]
            for actual in sorted({*map(Path,declared), *accepted}):
                if actual.is_relative_to(delivery_root) and actual not in delivered:
                    delivered[actual] = describe_file(actual,delivery_root)
        for actual in delivered:
            evidence.pop(actual,None)
        delivery_files,truncated = (listing(delivery) if delivery and Path(delivery).is_dir() else ([],False))
        decisions = [{"reason":d["reason"],"action":d["action"],"notes":d["notes"],
                      "resolved":time.strftime("%Y-%m-%d %H:%M",time.localtime(d["resolved"]))}
                     for d in db.execute("""SELECT reason,action,notes,resolved FROM decisions
                                            WHERE item=? AND resolved IS NOT NULL ORDER BY id""",(item["id"],))
                     if d["action"]]
        items.append({
            "id":item["external_id"],"title":item["title"],"group":item["group_name"],"status":item["status"],
            "stage":item["stage"],"stage_name":by_id.get(item["stage"],{}).get("name",item["stage"]),
            "delivery_dir":delivery,"delivery_files":delivery_files,"delivery_files_truncated":truncated,
            "delivered_files":list(delivered.values()),"evidence":list(evidence.values()),
            "signed_off":[{"stage":sid,"stage_name":by_id.get(sid,{}).get("name",sid),"worker":run["worker_name"] or "人工",
                           "run":run["id"],"summary":run["summary"],
                           "finished":time.strftime("%Y-%m-%d %H:%M",time.localtime(run["finished"] or run["started"]))}
                          for sid,run in final.items()],
            "human_decisions":decisions,
            "held":held_reason(db,item),
            "metadata":{k:v for k,v in metadata.items() if k not in ("instruction","acceptance","brief_goal","batch_rules")},
            "acceptance":metadata.get("acceptance"),
        })
    workspaces = []
    for key,spec in (flow.get("workspaces") or {}).items():
        entry = {"key":key,"path":spec.get("path"),"access":spec.get("access","read"),"git_write":bool(spec.get("git_write"))}
        info = checkout(home,flow,key)
        if info:
            entry["automation"] = git_state(info)
        workspaces.append(entry)
    umbrella,label = project["umbrella"] or store.split_name(project["name"])[0],store.group_label(project["name"])
    from .boundary import client_todo
    after = [t["note"] for t in client_todo(db,pid)]
    for item in items:
        after += [f"{item['id']}：{text}" for text in item["metadata"].get("after_delivery") or []]
    return {"handoff_version":1,"generated":time.strftime("%Y-%m-%d %H:%M:%S"),
            "project":umbrella,"task_group":label,"task_group_id":pid,"flow_id":flow.get("id"),
            "complete":counts["total"]>0 and counts["done"]==counts["total"],"counts":counts,
            "workspaces":workspaces,"items":items,"removed":removed,"next_steps":next_steps(counts,workspaces),
            "after_delivery":list(dict.fromkeys(after))}


def next_steps(counts, workspaces):
    steps = []
    if counts["open"] or counts["frozen"]:
        steps.append(f"还有 {counts['open']+counts['frozen']} 项没有完成，下面的成品清单只包含已完成部分。")
    steps.append("接入时按已完成工单的 delivery_dir 和 delivered_files 取正式成品，以 sha256 核对后放入游戏工程对应位置。")
    for ws in workspaces:
        auto = ws.get("automation")
        if not auto:
            continue
        if auto.get("uncommitted"):
            steps.append(f"自动化工作副本 {auto['checkout']} 还有 {len(auto['uncommitted'])} 个未提交文件，先核对再合并。")
        if auto.get("commits"):
            steps.append(f"工作台在分支 {auto['branch']} 上有 {len(auto['commits'])} 个提交（改动 {len(auto['changed_files'])} 个文件），"
                         f"核对后合并到 {auto['repository']} 的主分支；合并后可在「清理磁盘空间」里移除这个工作副本。")
    steps.append("在游戏里按各项验收标准实机复核，并把结论写回项目的美术或音频记录。")
    return steps


def markdown(report):
    c = report["counts"]
    lines = [f"# {report['project']} · {report['task_group']} · 交付报告","",
             f"生成于 {report['generated']}　·　任务组编号 {report['task_group_id']}　·　流程 `{report['flow_id']}`","",
             "## 概况",
             f"共 {c['total']} 项：已完成 {c['done']} 项，冻结 {c['frozen']} 项，未完成 {c['open']} 项。"
             + ("全部完成。" if report["complete"] else "任务组尚未全部完成，以下为阶段性交付。")
             + (f"另有 {c['removed']} 项已移出本批，不计入交付（见文末）。" if c.get("removed") else ""),"",
             "## 接下来要做","",*[f"- {s}" for s in report["next_steps"]],"","## 工作区"]
    for ws in report["workspaces"]:
        lines.append(f"- `{ws['key']}`：{ws['path']}（{'可写' if ws['access']=='write' or ws['git_write'] else '只读'}）")
        auto = ws.get("automation")
        if auto:
            lines.append(f"  - 自动化工作副本：{auto['checkout']}（分支 `{auto['branch']}`，"
                         f"{'存在' if auto['exists'] else '已移除'}）")
            lines.append(f"  - 待合并：{len(auto['commits'])} 个提交，{len(auto['changed_files'])} 个文件"
                         + (f"；未提交 {len(auto['uncommitted'])} 个" if auto.get("uncommitted") else ""))
            lines += [f"    - `{f}`" for f in auto["changed_files"][:40]]
    later = report.get("after_delivery") or []
    if later:
        lines += ["","## 交付后由项目方完成","","这些不在本组的交付边界内，工作台不执行、复核也不按它们判断：",""]
        lines += [f"- {entry}" for entry in later]
    lines += ["","## 成品清单"]
    for item in report["items"]:
        mark = {"DONE":"已完成","FROZEN":"已冻结"}.get(item["status"],f"未完成 · {item['stage_name']}")
        lines += ["",f"### {item['id']} · {item['title']}（{mark}）"]
        if item.get("held"):
            lines.append(f"这一件没有完成，原因：{item['held']}")
        for check in item["metadata"].get("bypassed_checks",[]) if isinstance(item["metadata"].get("bypassed_checks"),list) else []:
            lines.append(f"「{check.get('name',check.get('stage'))}」的本机校验程序出错没有运行，这一件改由模型按验收标准复核")
        for change in item["metadata"].get("changed_after_acceptance") or []:
            if isinstance(change,dict):
                what = {"moved":f"被移到 {change.get('to')}（内容未变）","deleted":"被删除"}.get(change.get("kind"),"被改动")
                lines.append(f"注意：验收后 `{change.get('file')}` {what}，由 {change.get('by')} 造成，"
                             + ("登记位置已跟随。" if change.get("kind")=="moved" else "请核对现有文件是否仍符合本项验收。"))
        if item["delivery_dir"]:
            lines.append(f"交付目录：{item['delivery_dir']}（{len(item['delivery_files'])} 个文件）")
        if "delivered" in item["metadata"]:
            lines.append("已放入游戏工程：" + ("是" if item["metadata"]["delivered"] else "否，需要项目 Agent 接入"))
        products = {Path(f["path"]):f for f in product_files(item)}
        extra = [f for f in item["delivery_files"] if Path(f["path"]) not in products]
        historical = [f for f in item["delivered_files"] if Path(f["path"]) not in products]
        for label,files in (("正式成品",products.values()),("交付目录中的其他文件",extra),
                            ("审核与过程证据",item["evidence"]+historical)):
            if files:
                lines.append(f"\n**{label}**\n")
            for f in files:
                path = Path(f["path"])
                if f["exists"]:
                    lines.append(f"- [打开文件]({path.resolve().as_uri()})　{path}　{f['bytes']:,} 字节"
                                 + (f"　sha256 `{f['sha256']}`" if f.get("sha256") else ""))
                else:
                    lines.append(f"- {path}　文件缺失")
        for s in item["signed_off"]:
            lines.append(f"- 「{s['stage_name']}」{s['worker']} 通过 · {s['finished']}")
        for d in item["human_decisions"]:
            lines.append(f"- 人工决定 · {d['action']} · {d['resolved']}" + (f"：{d['notes']}" if d["notes"] else ""))
    if report.get("removed"):
        lines += ["","## 已移出本批","","这些工作项由人移出，不属于本次交付：",""]
        lines += [f"- {r['id']} · {r['title']}　{r['at']}" + (f"：{r['reason']}" if r["reason"] else "") for r in report["removed"]]
    return "\n".join(lines)+"\n"


def held_reason(db, item):
    """Why an unfinished item stopped, in one line: its open question, else its last summary; '' when it is moving."""
    if not item["held"]:
        return ""
    decided = db.execute("SELECT question FROM decisions WHERE item=? AND resolved IS NULL ORDER BY id DESC LIMIT 1",
                         (item["id"],)).fetchone()
    text = (decided["question"] if decided else "") or item["summary"] or "已冻结"
    text = " ".join(str(text).split())
    return text[:200]+("…" if len(text)>200 else "")


REPORT_STATES = """SELECT b.*, d.value published, h.value partial_stamp,
    EXISTS(SELECT 1 FROM briefs WHERE project=b.project AND origin='customer') customer
    FROM batch_progress b
    LEFT JOIN settings d ON d.key='handoff_done:'||b.project
    LEFT JOIN settings h ON h.key='handoff_partial:'||b.project"""


def report_state(db, pid):
    return db.execute(REPORT_STATES+" WHERE b.project=?",(pid,)).fetchone()


def due_report(state):
    """A final handoff for any group, or a customer report explaining every held item."""
    if state["total"]:
        stamp = str(state["stamp"])
        if state["done"]==state["total"]:
            return "done" if state["published"]!=stamp else None
        if state["customer"] and state["done"]+state["held"]==state["total"] and state["partial_stamp"]!=stamp:
            return "partial"
    return None


def write(db, home, pid, *, only_if_due=False):
    """Compute fingerprints without blocking dispatch, then publish the matching task snapshot."""
    while True:
        state = report_state(db,pid)
        if state is None:
            if only_if_due:
                return None
            raise ValueError("这个任务组已经不存在")
        kind = due_report(state) if only_if_due else None
        if only_if_due and not kind:
            return None
        report = build(db,home,pid)
        with store.transaction(db):
            if report_state(db,pid)!=state:   # includes another publisher finishing or an item reopening
                continue
            target = project_folder(db,home,pid)
            target.mkdir(parents=True,exist_ok=True)
            store.atomic_text(target/"handoff.json",json.dumps(report,ensure_ascii=False,indent=2))
            store.atomic_text(target/"handoff.md",markdown(report))
            store.event(db,"HANDOFF",f"已生成交付报告：{target/'handoff.md'}",pid)
            if kind:
                db.execute("""INSERT INTO settings(key,value) VALUES(?,?)
                    ON CONFLICT(key) DO UPDATE SET value=excluded.value""",(f"handoff_{kind}:{pid}",str(state["stamp"])))
                if kind=="partial":
                    store.event(db,"HANDOFF",f"已交付 {state['done']}/{state['total']} 件，未完成原因已写入报告",pid)
        break
    if kind=="done":
        from . import cleanup
        if cleanup.auto_enabled(db):
            try:
                cleanup.apply(db,home,["runs"],pid)
            except (OSError,ValueError) as exc:
                store.event(db,"CLEANUP","交付报告已生成，自动清理未完成："+str(exc),pid)
    return target


def on_progress(db, home, pid):
    """Called after work moves: once every item of the group is done, write the report (once per finish).
    When the rest has stopped, a report of what is done goes out now (once per state), naming what is not and why."""
    return write(db,home,pid,only_if_due=True)


def publish_pending(db, home):
    """Recover a missed completion after restart, including skipped gates with no worker run."""
    for row in db.execute(REPORT_STATES).fetchall():
        if due_report(row):
            try:
                on_progress(db,home,row["project"])
            except (OSError,ValueError) as exc:
                store.event(db,"HANDOFF","交付报告没有生成："+str(exc),row["project"])


def open_path(path):
    if os.name=="nt":
        os.startfile(str(path))

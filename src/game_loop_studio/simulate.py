"""全量模拟运行：在数据库副本里把每个任务组从头跑到尾，不调用任何模型、不改真实数据，找出会卡住流程的地方。

模拟用真实的调度（claim / finish / 依赖 / 跳过条件 / 开工闸门 / 锁 / 返修路由），只把「干活」换成假的：
- 模型阶段：在模拟目录写一份假交付并回 PASS；
- 程序自带的基础核验：真的运行脚本，核对那份假交付（验证交接链条通不通）；
- 包内专用脚本（Blender 机械校验等）需要真实成品，按通过处理并在报告里注明「未实测」；
- 人工签收：按通过处理，并统计每项要找人几次。

报告分四类：
- blocked     模拟中走不下去的工作项和原因（缺验收标准、没有工人能接、依赖永远等不到、返修打转……）；
- decisions   真实数据里已经在等你处理的事项；
- environment 工人冷却、额度、登录失效、暂停中的任务组等运行条件（模拟时先放开，只报告）；
- flows       每个任务组流程的逻辑核验结果与每项成本。"""
import json
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
from collections import Counter,defaultdict
from contextlib import closing
from pathlib import Path

from . import flow_check,flows,item_control,store
from .delivery_access import preview_deliveries
from .workflow import stages

STEP_LIMIT = 6000
BUILTIN_CHECK = Path(__file__).with_name("flow_parts")/"deliverables_check.py"


def copy_database(home, target):
    target.mkdir(parents=True,exist_ok=True)
    with closing(sqlite3.connect(Path(home)/"studio.db")) as src,closing(sqlite3.connect(target/"studio.db")) as dst:
        src.backup(dst)
    return target


def environment(db):
    """Run conditions that hold work back in reality but are not flow logic."""
    notes = []
    now = time.time()
    for w in db.execute("SELECT * FROM workers WHERE role!='DISABLED' ORDER BY id"):
        if w["auth_error"]:
            notes.append(f"{w['name']} 登录失效，需要重新登录")
        if w["cooldown"] and w["cooldown"]>now:
            notes.append(f"{w['name']} 冷却至 {time.strftime('%m-%d %H:%M',time.localtime(w['cooldown']))}")
        if w["daily_cap"] and w["usage_day"]==time.strftime("%Y-%m-%d") and w["used"]>=w["daily_cap"]:
            notes.append(f"{w['name']} 今日调用已到上限 {w['daily_cap']}")
    for g in db.execute("SELECT id,name FROM projects WHERE paused=1 ORDER BY id"):
        left = db.execute("SELECT count(*) FROM work_items WHERE project=? AND status NOT IN ('DONE','FROZEN')",(g["id"],)).fetchone()[0]
        if left:
            notes.append(f"任务组「{store.group_label(g['name'])}」已暂停，{left} 项不会派单")
    return notes


def open_decisions(db):
    return [dict(r) for r in db.execute("""SELECT d.id,d.reason,d.question,i.id item,i.external_id,i.project,i.stage
        FROM decisions d JOIN work_items i ON i.id=d.item WHERE d.resolved IS NULL ORDER BY i.project,i.id""")]


def resolve(db, decision, note):
    """Move a waiting item on the way a person most likely would, so the rest of the flow can be simulated."""
    reason = decision["reason"]
    if reason=="STAGE_NEED_HUMAN":
        action = "approve"
    elif reason in item_control.QUESTION_REASONS:
        action = "answer"
    elif reason in item_control.REPAIR_REASONS:
        action = "repair"
    elif reason==item_control.GROUP_REASON:
        action = "resume_group"
    else:
        action = None
    if action:
        try:
            item_control.control(db,decision["item"],action,notes=note,decision_id=decision["id"])
            return action
        except ValueError:
            pass
    return None


def required_fields(script):
    """metadata keys a pack script reads without a default (item["metadata"]["delivery"]): a missing one crashes it."""
    import re
    try:
        text = Path(script).read_text("utf-8",errors="replace")
    except OSError:
        return set()
    return set(re.findall(r"""\[["']metadata["']\]\s*\[\s*["'](\w+)["']\s*\]""",text))


def missing_fields(db, pid, flow, base):
    """[(external id, stage name, [missing keys])] for unfinished items whose scripts would crash on them."""
    scripts = [(s,required_fields(Path(base)/path)) for s in flow["stages"]
               for path in (s.get("script"),s.get("prepare_script")) if path]
    found = []
    for r in db.execute("SELECT external_id,metadata FROM work_items WHERE project=? AND status NOT IN ('DONE','FROZEN')",(pid,)):
        metadata = json.loads(r["metadata"] or "{}")
        for stage,need in scripts:
            gone = sorted(k for k in need if metadata.get(k) in (None,""))
            if gone:
                found.append((r["external_id"],stage.get("name",stage["id"]),gone))
    return found


def fake_delivery(folder, job):
    i,stage = job["item"],job["stage"]
    folder.mkdir(parents=True,exist_ok=True)
    path = folder/f"delivery-{i['id']}-{stage['id']}.md"
    path.write_text(f"# {i['title']}\n\n模拟交付：{stage.get('name',stage['id'])}，第 {job['attempt']} 次。\n","utf-8")
    return path


def is_builtin_check(script):
    if script.name!=BUILTIN_CHECK.name:
        return False
    try:
        return script.read_text("utf-8-sig")==BUILTIN_CHECK.read_text("utf-8-sig")
    except (OSError,UnicodeError):
        return False


def run_builtin_check(job, folder, script):
    i = job["item"]
    folder.mkdir(parents=True,exist_ok=True)
    data = {k:i.get(k) for k in ("id","external_id","title","metadata","stage","reworks","previous_result","stage_results")}
    data["run_dir"] = str(folder)
    (folder/"input.json").write_text(json.dumps(data,ensure_ascii=False,default=str),"utf-8")
    checker = folder/BUILTIN_CHECK.name
    shutil.copyfile(BUILTIN_CHECK,checker)
    sources = script.with_name("check_sources.json")
    if sources.is_file():
        shutil.copyfile(sources,folder/sources.name)
    subprocess.run([sys.executable,"-I",str(checker),"--input",str(folder/"input.json"),"--result-out",str(folder/"result.json")],
                   check=True,capture_output=True,timeout=120)
    return json.loads((folder/"result.json").read_text("utf-8"))


@preview_deliveries()
def simulate(home, groups=None, keep=False, progress=lambda text:None):
    """Run every (or the given) task group to the end in a copy of the data. Returns a report dict."""
    from .scheduler import claim,finish,project_queue,recover
    home = Path(home).resolve()
    with closing(store.connect(home)) as real:
        env = environment(real)
        waiting = open_decisions(real)
    scratch = Path(tempfile.mkdtemp(prefix="gls-sim-"))
    try:
        copy_database(home,scratch)
        db = store.connect(scratch)
        try:
            recover(db)                                    # runs that were in flight come back as queued
            with store.transaction(db):
                chosen = [r[0] for r in db.execute("SELECT id FROM projects ORDER BY id")] if groups is None else list(groups)
                marks = ",".join("?"*len(chosen))
                db.execute(f"UPDATE projects SET paused=CASE WHEN id IN ({marks}) THEN 0 ELSE 1 END",chosen)
                db.execute("UPDATE workers SET cooldown=0,auth_error=0,used=0")
            for d in open_decisions(db):
                if d["project"] in chosen:
                    resolve(db,d,"模拟：按已处理继续")
            # Pack scripts are not run here, but what they read without a default can be checked before they crash.
            fields = {pid:missing_fields(db,pid,flows.project_flow(db,pid),Path(db.execute(
                "SELECT path FROM projects WHERE id=?",(pid,)).fetchone()[0]).parent) for pid in chosen}
            report = {"groups":{},"decisions":[d for d in waiting if d["project"] in chosen],"environment":env,
                      "unverified":set(),"steps":0}
            runs,humans,untested = Counter(),Counter(),defaultdict(set)
            now = time.time()
            steps = 0
            while steps<STEP_LIMIT:
                moved = False
                while steps<STEP_LIMIT and (job:=claim(db,now)):
                    steps += 1
                    moved = True
                    i,stage = job["item"],job["stage"]
                    runs[i["id"]] += 1
                    folder = scratch/"runs"/str(job["run"])
                    if stage["kind"]=="script":
                        script = Path(i["path"]).parent/stage["script"]
                        if is_builtin_check(script):
                            try:
                                result = run_builtin_check(job,folder,script)
                            except (OSError,subprocess.SubprocessError,ValueError) as exc:
                                result = {"verdict":"BLOCKED","summary":f"基础核验脚本无法运行：{exc}"}
                        else:
                            untested[i["project"]].add(stage.get("name",stage["id"]))
                            result = {"verdict":"PASS","summary":"模拟：包内脚本按通过处理"}
                    else:
                        path = fake_delivery(folder,job)
                        result = {"verdict":"PASS","summary":"模拟交付","attachments":[str(path)]}
                    result = {"feedback":"","attachments":[],"metrics":{},"notes_for_context":"",**result}
                    finish(db,job,"COMPLETED",result,"simulation",now)
                    now += 1
                for d in open_decisions(db):
                    if d["project"] not in chosen:
                        continue
                    if d["reason"]=="STAGE_NEED_HUMAN":
                        humans[d["item"]] += 1
                    elif d["reason"] not in ("STAGE_NEED_HUMAN",):
                        report.setdefault("raised",[]).append(d)
                    if resolve(db,d,"模拟：按通过处理"):
                        moved = True
                        steps += 1
                if not moved:
                    break
            report["steps"] = steps
            report["looped"] = steps>=STEP_LIMIT
            for pid in chosen:
                row = db.execute("SELECT name FROM projects WHERE id=?",(pid,)).fetchone()
                flow = flows.project_flow(db,pid)
                path = Path(db.execute("SELECT path FROM projects WHERE id=?",(pid,)).fetchone()[0]).parent
                items = db.execute("SELECT * FROM work_items WHERE project=? ORDER BY priority,id",(pid,)).fetchall()
                left = [r for r in items if r["status"] not in ("DONE","FROZEN")]
                queue = project_queue(db,pid,flow,left) if left else {}
                names = {sid:s.get("name",sid) for sid,s in stages(flow).items()}
                blocked = []
                for r in left:
                    decision = db.execute("SELECT reason,question FROM decisions WHERE item=? AND resolved IS NULL",(r["id"],)).fetchone()
                    why = (decision["question"] if decision else (queue.get(r["id"]) or (None,None,None,""))[3]) or r["status"]
                    blocked.append({"item":r["external_id"],"title":r["title"],"stage":names.get(r["stage"],r["stage"]),
                                    "status":r["status"],"why":why})
                found = flow_check.check(flow,path,db)
                report["groups"][pid] = {
                    "name":row["name"],"total":len(items),"done":sum(r["status"]=="DONE" for r in items),
                    "blocked":blocked,"flow":flow_check.report(found),"flow_errors":len(flow_check.errors(found)),
                    "cost":flow_check.describe(flow_check.summary(flow)),
                    "human_stops":sum(humans[r["id"]] for r in items),
                    "max_runs":max([runs[r["id"]] for r in items] or [0]),
                    "untested":sorted(untested[pid]),"missing_fields":fields[pid]}
            report["unverified"] = sorted(report["unverified"])
            return report
        finally:
            db.close()
    finally:
        if not keep:
            shutil.rmtree(scratch,ignore_errors=True)


def preflight(home, progress=lambda text:None):
    """One real tool-using call per enabled model worker, launched like a production stage. Costs one tiny call each.
    Returns [(worker name, ok, detail)]; ok is None when the worker could not be tested now (cooling, busy, cap)."""
    from . import adapters
    from .probe import probe_worker
    with closing(store.connect(home)) as db:
        workers = db.execute("""SELECT id,name,backend FROM workers WHERE role!='DISABLED' AND backend NOT IN ('script','gemini')
                                AND auth_error=0 ORDER BY id""").fetchall()
    found = []
    for w in workers:
        adapter = adapters.get(w["backend"],home)
        tools = not (adapter and adapter["text_only"])
        progress(f"自检 {w['name']}："+("能否运行命令、写文件…" if tools else "能否返回模型回件…"))
        try:
            state,result,_ = probe_worker(home,w["id"],tools=tools)
        except ValueError as exc:
            found.append((w["name"],None,str(exc)))
            continue
        found.append((w["name"],state=="COMPLETED",str(result.get("summary",""))[:300]))
    return found


def text(report):
    """The report as plain text for the console and for Loop 助手."""
    out = []
    for pid,g in report["groups"].items():
        state = "全部走通" if not g["blocked"] else f"{len(g['blocked'])} 项走不下去"
        out.append(f"## {store.group_label(g['name'])}（#{pid}）：{g['done']}/{g['total']} 完成 · {state}")
        out.append(f"- 流程：{g['cost']}；模拟中共找人签收 {g['human_stops']} 次")
        if g["flow_errors"] or g["flow"]!="流程逻辑核验通过":
            out.append("- 流程核验：\n  "+g["flow"].replace("\n","\n  "))
        for item,stage,keys in g.get("missing_fields",[])[:20]:
            out.append(f"  ✗ {item} 到「{stage}」会出错：脚本要读的 metadata.{'、metadata.'.join(keys)} 没有填写")
        if g["untested"]:
            out.append("- 未实测（需要真实交付）："+"、".join(g["untested"]))
        for b in g["blocked"][:30]:
            out.append(f"  ✗ {b['item']} {b['title']} · 停在「{b['stage']}」：{b['why'][:160]}")
    if report.get("looped"):
        out.append("\n⚠ 模拟步数超过上限，可能有返修回路在打转")
    if report["decisions"]:
        out.append(f"\n## 真实数据里正在等你处理的事项（{len(report['decisions'])} 项）")
        for d in report["decisions"]:
            out.append(f"- {d['external_id']}（#{d['project']}）{d['reason']}：{(d['question'] or '')[:120]}")
    if report["environment"]:
        out.append("\n## 运行条件")
        out.extend("- "+n for n in report["environment"])
    if report.get("preflight"):
        out.append("\n## 工人环境自检（真实调用）")
        for name,ok,detail in report["preflight"]:
            out.append(f"- {name}：{'正常' if ok else '跳过' if ok is None else '有问题'}　{detail}")
    return "\n".join(out)

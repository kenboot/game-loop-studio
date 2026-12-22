"""任务组的定期工作汇报：需要处理的事项、本期统计、成本与效率、本期回件。"""
import time
from datetime import datetime
from pathlib import Path

from .flows import project_flow
from .store import atomic_text, event, next_due, transaction
from .workflow import stages


def period_stats(db, pid, start, end):
    runs = db.execute("""SELECT coalesce(r.verdict,r.status) outcome,coalesce(w.name,'人工') worker,r.started,r.finished
        FROM stage_runs r JOIN work_items i ON i.id=r.item LEFT JOIN workers w ON w.id=r.worker
        WHERE i.project=? AND r.finished>? AND r.finished<=?""",(pid,start,end)).fetchall()
    labels = {"PASS":"通过","REWORK":"返修","NEED_HUMAN":"需人工","BLOCKED":"阻塞","RATE_LIMITED":"限流","LAUNCH_ERROR":"启动失败","TOOL_DENIED":"工具权限受限",
              "AUTH_ERROR":"需登录","TIMEOUT":"超时","FAILED":"失败","CANCELLED":"中断"}
    def tally(rows):
        counts = {}
        for r in rows:
            counts[r["outcome"]] = counts.get(r["outcome"],0)+1
        return "、".join(f"{labels.get(k,k)} {v}" for k,v in sorted(counts.items(),key=lambda kv:-kv[1]))
    busy = sum(r["finished"]-r["started"] for r in runs)
    done = db.execute("SELECT count(*) FROM work_items WHERE project=? AND status='DONE' AND updated>? AND updated<=?",
                      (pid,start,end)).fetchone()[0]
    decisions = db.execute("""SELECT count(*) FROM decisions d JOIN work_items i ON i.id=d.item
        WHERE i.project=? AND d.resolved>? AND d.resolved<=? AND d.action!='superseded'
        AND d.action NOT LIKE 'auto%'""",(pid,start,end)).fetchone()[0]
    automatic = db.execute("""SELECT count(*) FROM decisions d JOIN work_items i ON i.id=d.item
        WHERE i.project=? AND d.resolved>? AND d.resolved<=? AND d.action LIKE 'auto%'""",(pid,start,end)).fetchone()[0]
    automatic += db.execute("""SELECT count(*) FROM events WHERE project=? AND kind='AUTO' AND ts>? AND ts<=?
        AND message LIKE '调度进程曾中断%'""",(pid,start,end)).fetchone()[0]
    lines = [f"- 回件 {len(runs)} 次"+("："+tally(runs) if runs else ""),
             f"- 本期完成工作项 {done} 件 · 人工处理 {decisions} 次 · 自动化自行处理 {automatic} 次 · 累计执行 {busy/60:.1f} 分钟"]
    by_worker = {}
    for r in runs:
        by_worker.setdefault(r["worker"],[]).append(r)
    lines += [f"- {name}：{len(rows)} 次 · {tally(rows)}" for name,rows in by_worker.items()]
    return lines


def efficiency(db, pid, since):
    from .insights import money,pending_surveys,suggestions,summarize
    data = summarize(db,pid,since=since)
    if not data["rows"]:
        return ["本期没有执行记录。"]
    lines = [f"- 本期消耗 {data['tokens']:,} tokens"+("（含估算）" if data["estimated"] else "")
             +f"，估算成本 {money(data['cost'])}；返修占 {data['rework'][1]:.0%}，失败占 {data['failure'][1]:.0%}"]
    for w in sorted(data["workers"].values(),key=lambda w:-w["tokens"])[:5]:
        judged = w["accepted"]+w["rejected"]
        lines.append(f"- {w['name']}：{w['runs']} 次 · {w['tokens']:,} tokens · {w['minutes']:.0f} 分钟"
                     +(f" · 交付通过 {w['accepted']/judged:.0%}" if judged else ""))
    tips,_ = suggestions(db,pid,data)
    lines += ["- 建议："+t for t in tips[:3]]
    pending = len(pending_surveys(db,pid))
    if pending:
        lines.append(f"- {pending} 份追踪调查待填写，已加入集中处理")
    return lines


def attention(db, pid, flow):
    from .diagnosis import human_call,project_actions
    from .scheduler import project_queue
    items = db.execute("SELECT * FROM work_items WHERE project=?",(pid,)).fetchall()
    queue = project_queue(db,pid,flow,items)
    actions = project_actions(db,pid,stages(flow),items,queue)
    call = human_call(db,pid,queue)
    lines = []
    if call:
        lines += [("**建议现在集中处理**" if call["ready"] else "**暂不需要你**")
                  +f"：{call['count']} 项，约 {call['minutes']} 分钟。{call['why']}。",""]
    for action in actions:
        detail = " ".join(action.detail.splitlines())
        lines.extend([f"### {action.title}",detail,
                      f"[{action.button}](gls://project/{pid}/{action.kind}/{action.target})",""])
    return lines or ["当前没有待处理的决定、任务书或工人配置问题。"]


def make_digest(db, home, pid):
    now = time.time()
    with transaction(db):
        p = db.execute("SELECT * FROM projects WHERE id=?",(pid,)).fetchone()
        prev = db.execute("SELECT max(created) FROM digests WHERE project=?",(pid,)).fetchone()[0] or p["created"]
        line = lambda stamp: datetime.fromtimestamp(stamp).strftime("%Y-%m-%d %H:%M")
        flow = project_flow(db,pid)
        lines = [f"# {p['name']} · 工作汇报","",f"{line(prev)} — {line(now)}","","## 需要处理",""]
        lines += attention(db,pid,flow)
        lines += ["","## 本期统计",""]+period_stats(db,pid,prev,now)
        from .metrics import report_lines
        lines += ["","## 介入与质量",""]+report_lines(db,pid,prev,now)
        lines += ["","## 成本与效率",""]+efficiency(db,pid,prev)
        lines += ["","## 当前任务",""]
        for r in db.execute("SELECT status,count(*) FROM work_items WHERE project=? GROUP BY status",(pid,)):
            lines.append(f"- {r[0]} · {r[1]} 件")
        lines += ["","## 本期回件",""]
        names=stages(flow)
        results = db.execute("""SELECT i.external_id,i.title,r.stage,coalesce(r.verdict,r.status),r.summary,w.name
            FROM stage_runs r JOIN work_items i ON i.id=r.item LEFT JOIN workers w ON w.id=r.worker
            WHERE i.project=? AND r.finished>? AND r.finished<=? ORDER BY r.id""",(pid,prev,now))
        lines.extend([f"### {r[0]} · {r[1]}\n\n{names.get(r[2],{}).get('name',r[2])} · {r[5] or '人工'} · {r[3]}\n\n{r[4]}\n"
                      for r in results] or ["本期尚无回件。"])
        body = "\n".join(lines) + "\n"
        folder = Path(home)/"reports"
        folder.mkdir(exist_ok=True)
        path = folder / f"{pid}-{time.time_ns()}.md"
        atomic_text(path,body)
        db.execute("INSERT INTO digests(project,created,markdown,path) VALUES(?,?,?,?)",(pid,now,body,str(path)))
        db.execute("UPDATE projects SET next_digest=? WHERE id=?",(next_due(db,p["digest_minutes"],now),pid))
        event(db,"REPORT","已生成工作汇报",pid)
    return path

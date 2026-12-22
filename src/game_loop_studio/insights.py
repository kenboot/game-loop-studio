"""复盘与自我迭代：成本、耗时、工人画像、改进建议、追踪调查与绩效评定。

Everything is derived from what actually happened (stage_runs, executions, decisions) plus the operator's
survey answers. The results are advice and lessons; nothing here changes routing unless the operator opts in."""
import json
import time
from collections import Counter,defaultdict
from statistics import median

from .flows import project_flow
from .store import event, transaction
from .workflow import encode,stages

FAIL_STATES = ("FAILED","TIMEOUT","RATE_LIMITED","AUTH_ERROR","CANCELLED")
MIN_RUNS = 2          # evidence needed before calling something a strength or a boundary
BYTES_PER_TOKEN = 3   # rough fallback when a CLI does not report tokens


# ---------- raw facts ----------

def run_rows(db, pid=None, items=None):
    rows = db.execute("""SELECT r.id,r.item,r.stage,r.worker,r.attempt,r.status,r.verdict,r.summary,r.result,
            r.started,r.finished,r.dispatch_mode,i.project,i.external_id,i.title,i.group_name,i.status item_status,
            i.updated item_updated,w.name worker_name,w.backend,w.price_in,w.price_out,w.price_cached,
            e.input_tokens,e.output_tokens,e.cached_tokens,e.total_tokens,e.prompt_bytes,e.response_bytes,e.called,
            d.action human_action,d.notes human_feedback
        FROM stage_runs r JOIN work_items i ON i.id=r.item LEFT JOIN workers w ON w.id=r.worker
        LEFT JOIN executions e ON e.run=r.id LEFT JOIN decisions d ON d.id=(
            SELECT outcome.id FROM decisions outcome WHERE outcome.reviewed_run=r.id ORDER BY outcome.id DESC LIMIT 1)
        WHERE (? IS NULL OR i.project=?)"""
        +(f" AND r.item IN ({','.join('?'*len(items))})" if items else " AND 0" if items is not None else "")
        +" ORDER BY r.id",(pid,pid,*(items or ()))).fetchall()
    return [dict(r) for r in rows]


def usage(row):
    """(tokens, cost, estimated) for one run. Cached input is billed at its own price."""
    if row.get("backend") in (None,"script"):
        return 0,0.0,False
    inp,out,cached = row.get("input_tokens"),row.get("output_tokens"),row.get("cached_tokens") or 0
    price_in,price_out,price_cached = (row.get("price_in") or 0),(row.get("price_out") or 0),(row.get("price_cached") or 0)
    if inp is not None or out is not None or row.get("total_tokens") is not None:
        inp,out = inp or 0,out or 0
        tokens = row.get("total_tokens") or inp+out
        cost = (max(0,inp-cached)*price_in+cached*price_cached+out*price_out)/1e6
        return tokens,cost,False
    sent,received = row.get("prompt_bytes") or 0,row.get("response_bytes") or 0
    if not (sent or received):
        return 0,0.0,False
    inp,out = sent//BYTES_PER_TOKEN,received//BYTES_PER_TOKEN
    return inp+out,(inp*price_in+out*price_out)/1e6,True


def flows(db):
    cache = {}
    def get(pid):
        if pid not in cache:
            try:
                cache[pid] = stages(project_flow(db,pid))
            except ValueError:
                cache[pid] = {}
        return cache[pid]
    return get


def judge(rows, flow_of):
    """Mark each PASS run accepted/rejected by what happened next to the same item."""
    by_item = defaultdict(list)
    for r in rows:
        by_item[r["item"]].append(r)
    for runs in by_item.values():
        for n,r in enumerate(runs):
            r["outcome"] = None
            r["rejected_for"] = ""
            if r.get("human_action")=="return":
                r["outcome"] = "rejected"
                r["rejected_for"] = r["human_feedback"] or ""
                continue
            signed_off = r.get("human_action") in ("approve","accept")
            if r["status"]!="COMPLETED" or (r["verdict"]!="PASS" and not signed_off):
                continue
            by_id = flow_of(r["project"])
            later = next((x for x in runs[n+1:] if x["status"]=="COMPLETED" and x["stage"]!=r["stage"]),None)
            if later and later["verdict"]=="REWORK" and by_id.get(later["stage"],{}).get("transitions",{}).get("REWORK")==r["stage"]:
                r["outcome"] = "rejected"
                data = json.loads(later["result"] or "{}")
                r["rejected_for"] = (data.get("feedback") or later["summary"] or "").strip()
            elif signed_off or later or r["item_status"]=="DONE":
                r["outcome"] = "accepted"
    return rows


def enrich(rows, flow_of):
    for r in rows:
        r["tokens"],r["cost"],r["estimated"] = usage(r)
        r["minutes"] = ((r["finished"] or time.time())-r["started"])/60
        r["stage_name"] = flow_of(r["project"]).get(r["stage"],{}).get("name",r["stage"])
        r["kind"] = flow_of(r["project"]).get(r["stage"],{}).get("kind","")
    return judge(rows,flow_of)


# ---------- worker profiles ----------

def snippet(text, limit=60):
    text = " ".join(str(text).split())
    return text[:limit]+("…" if len(text)>limit else "")


def worker_ratings(db):
    """Average human rating per worker from answered surveys (1-5)."""
    scores = defaultdict(list)
    for row in db.execute("SELECT workers FROM surveys WHERE status='DONE'"):
        for wid,value in json.loads(row["workers"] or "{}").items():
            if isinstance(value,(int,float)) and value>0:
                scores[int(wid)].append(value)
    return {w:sum(v)/len(v) for w,v in scores.items()}


def profiles(db, pid=None, items=None, since=None):
    """Per worker: stats per stage, strengths, boundaries with evidence, and stages it is the best pick for."""
    flow_of = flows(db)
    rows = [r for r in enrich(run_rows(db,pid,items),flow_of) if r["worker"] is not None
            and (since is None or (r["finished"] or 0)>since)]
    ratings = worker_ratings(db)
    cells = defaultdict(lambda:{"runs":0,"passed":0,"accepted":0,"rejected":0,"failed":0,"asked":0,
                                "minutes":0.0,"tokens":0,"cost":0.0,"reasons":Counter(),"groups":Counter()})
    names = {}
    for r in rows:
        key = (r["worker"],r["project"],r["stage"])
        names[r["worker"]] = r["worker_name"]
        c = cells[key]
        c["stage_name"],c["kind"] = r["stage_name"],r["kind"]
        c["runs"] += 1
        c["minutes"] += r["minutes"] if r["finished"] else 0
        c["tokens"] += r["tokens"]
        c["cost"] += r["cost"]
        if r["status"] in FAIL_STATES:
            c["failed"] += 1
        elif r["verdict"]=="NEED_HUMAN":
            c["asked"] += 1
        if r["outcome"]=="accepted":
            c["accepted"] += 1
            c["groups"][r["group_name"] or "未分组"] += 1
        elif r["outcome"]=="rejected":
            c["rejected"] += 1
            c["reasons"][snippet(r["rejected_for"])] += 1
    for c in cells.values():
        judged = c["accepted"]+c["rejected"]
        c["acceptance"] = c["accepted"]/judged if judged else None
        c["failure_rate"] = c["failed"]/c["runs"]
        c["ask_rate"] = c["asked"]/c["runs"]
        c["avg_minutes"] = c["minutes"]/max(1,c["runs"]-c["failed"])
        c["avg_tokens"] = c["tokens"]/c["runs"]
        c["avg_cost"] = c["cost"]/c["runs"]
    # Score each worker per stage so we can recommend the best candidate for that stage.
    by_stage = defaultdict(list)
    for (wid,project,sid),c in cells.items():
        if c["runs"]>=MIN_RUNS:
            by_stage[(project,sid)].append((wid,c))
    result = {}
    for wid,name in names.items():
        mine = {k:c for k,c in cells.items() if k[0]==wid}
        strengths,limits,recommended = [],[],[]
        for (_,project,sid),c in mine.items():
            if c["runs"]<MIN_RUNS:
                continue
            peers = [x for _,x in by_stage[(project,sid)] if x is not c and x["acceptance"] is not None]
            if c["acceptance"] is not None and c["acceptance"]>=0.8 and c["failure_rate"]<0.2:
                better = " · 高于同阶段其他工人" if peers and c["acceptance"]>max(p["acceptance"] for p in peers) else ""
                strengths.append(f"「{c['stage_name']}」交付一次通过率 {c['acceptance']:.0%}（{c['accepted']}/{c['accepted']+c['rejected']}）{better}")
            if c["acceptance"] is not None and c["acceptance"]<=0.5:
                why = "；".join(f"{t}（{n} 次）" for t,n in c["reasons"].most_common(2) if t)
                limits.append(f"「{c['stage_name']}」交付常被打回，通过率 {c['acceptance']:.0%}"+(f"：{why}" if why else ""))
            if c["failure_rate"]>=0.3:
                limits.append(f"「{c['stage_name']}」执行失败率 {c['failure_rate']:.0%}，可能超出工具或环境能力")
            if c["ask_rate"]>=0.3:
                limits.append(f"「{c['stage_name']}」经常请人工判断（{c['ask_rate']:.0%}），这类判断可能超出它的把握")
            ranked = sorted(by_stage[(project,sid)],key=lambda pair:-score(pair[1],ratings.get(pair[0])))
            if len(ranked)>=1 and ranked[0][0]==wid and score(c,ratings.get(wid))>0.6:
                rivals = len(ranked)-1
                recommended.append(f"「{c['stage_name']}」"+(f"（优于 {rivals} 名同阶段工人）" if rivals else ""))
        groups = Counter()
        for c in mine.values():
            groups.update(c["groups"])
        result[wid] = {"name":name,"cells":mine,"strengths":strengths,"limits":limits,"recommended":recommended,
                       "groups":groups.most_common(3),"rating":ratings.get(wid),
                       "runs":sum(c["runs"] for c in mine.values()),"tokens":sum(c["tokens"] for c in mine.values()),
                       "cost":sum(c["cost"] for c in mine.values()),
                       "grade":worker_grade(mine.values(),ratings.get(wid))}
    return result


def score(cell, rating=None):
    """0..1: delivery acceptance first, then reliability, then the operator's rating; cheaper wins ties."""
    acceptance = cell["acceptance"] if cell["acceptance"] is not None else 1-cell["failure_rate"]
    human = rating/5 if rating else acceptance
    return 0.5*acceptance+0.2*(1-cell["failure_rate"])+0.1*(1-cell["ask_rate"])+0.2*human


def worker_grade(cells, rating=None):
    cells = [c for c in cells if c["runs"]]
    if not cells:
        return None
    total = sum(c["runs"] for c in cells)
    value = sum(score(c,rating)*c["runs"] for c in cells)/total*100
    return grade(value)


def grade(value):
    return "A" if value>=85 else "B" if value>=70 else "C" if value>=55 else "D"


_SCORES = {}


def reset_cache():
    """Forget cached routing scores so the next claim and report use the latest history."""
    _SCORES.clear()


def stage_scores(db, recent=300, ttl=60):
    """{(project, stage, worker): score} from recent history, for opt-in learned routing. Cached briefly
    because the daemon claims in a tight loop."""
    key = db.execute("PRAGMA database_list").fetchone()[2]
    cached = _SCORES.get(key)
    if cached and time.monotonic()-cached[0]<ttl:
        return cached[1]
    _SCORES[key] = (time.monotonic(),_stage_scores(db,recent))
    return _SCORES[key][1]


def _stage_scores(db, recent):
    flow_of = flows(db)
    rows = [r for r in enrich(run_rows(db),flow_of)[-recent:] if r["worker"] is not None]
    grouped = defaultdict(list)
    for r in rows:
        grouped[(r["project"],r["stage"],r["worker"])].append(r)
    result = {}
    for key,runs in grouped.items():
        if len(runs)<MIN_RUNS:
            continue
        judged = [r for r in runs if r["outcome"]]
        failed = sum(r["status"] in FAIL_STATES for r in runs)
        cell = {"acceptance":(sum(r["outcome"]=="accepted" for r in judged)/len(judged)) if judged else None,
                "failure_rate":failed/len(runs),"ask_rate":sum(r["verdict"]=="NEED_HUMAN" for r in runs)/len(runs)}
        result[key] = score(cell)
    return result


# ---------- cost, time and improvement suggestions ----------

def item_times(db, item_ids):
    """Active (workers running), human (waiting on a decision) and queue (everything else) minutes per item."""
    result = {}
    for iid in item_ids:
        runs = db.execute("SELECT started,finished FROM stage_runs WHERE item=? ORDER BY id",(iid,)).fetchall()
        if not runs:
            continue
        item = db.execute("SELECT status,updated FROM work_items WHERE id=?",(iid,)).fetchone()
        start = runs[0]["started"]
        end = item["updated"] if item["status"]=="DONE" else time.time()
        active = sum((r["finished"] or time.time())-r["started"] for r in runs)
        human = sum((d["resolved"] or time.time())-d["created"] for d in db.execute("""SELECT created,resolved FROM decisions
            WHERE item=? AND reason!='HUMAN_NOTE' AND (action IS NULL OR (action!='superseded' AND action NOT LIKE 'auto%'))""",(iid,)))
        wall = max(end-start,active)
        result[iid] = {"wall":wall/60,"active":active/60,"human":min(human,wall)/60,
                       "queue":max(0,wall-active-human)/60}
    return result


def planning_usage(db, pid, since=None):
    """(calls, tokens) of AI brief planning for this task group. Planning runs live in <data>/planning/<brief id>;
    worker probes belong to no task group and are left out."""
    from pathlib import Path
    briefs = {r[0] for r in db.execute("SELECT id FROM briefs WHERE project=?",(pid,))}
    calls = tokens = 0
    for row in db.execute("""SELECT source_dir,total_tokens,input_tokens,output_tokens FROM executions
                             WHERE run IS NULL AND called>0 AND (? IS NULL OR started>?)""",(since,since)):
        folder = Path(row["source_dir"])
        if folder.parent.name=="planning" and folder.name.isdigit() and int(folder.name) in briefs:
            calls += 1
            tokens += row["total_tokens"] or (row["input_tokens"] or 0)+(row["output_tokens"] or 0)
    return calls,tokens


SCOPES = {"all":"全部运行记录","done":"仅已完成的工作项","7d":"最近 7 天","24h":"最近 24 小时"}


def scope_filter(db, pid, scope="all", now=None):
    """(item ids or None, since or None) for a report scope."""
    now = now or time.time()
    if scope=="done":
        return [r[0] for r in db.execute("SELECT id FROM work_items WHERE project=? AND status='DONE'",(pid,))],None
    if scope=="7d":
        return None,now-7*86400
    if scope=="24h":
        return None,now-86400
    return None,None


def stamp(value):
    return time.strftime("%Y-%m-%d %H:%M",time.localtime(value)) if value else "—"


def scope_lines(db, pid, data, scope, since=None, now=None):
    """What this report measured: which task group, which work items, which period, and how."""
    now = now or time.time()
    project = db.execute("SELECT name FROM projects WHERE id=?",(pid,)).fetchone()
    counts = Counter(r[0] for r in db.execute("SELECT status FROM work_items WHERE project=?",(pid,)))
    total = sum(counts.values())
    started = {r[0] for r in db.execute("SELECT DISTINCT r.item FROM stage_runs r JOIN work_items i ON i.id=r.item WHERE i.project=?",(pid,))}
    done = counts.get("DONE",0)
    open_items = total-done
    untouched = total-len(started)
    rows = data["rows"]
    running = sum(r["status"]=="RUNNING" for r in rows)
    failed = sum(r["status"] in FAIL_STATES for r in rows)
    first = min((r["started"] for r in rows),default=None)
    last = max((r["finished"] or r["started"] for r in rows),default=None)
    waiting = ", ".join(f"{label} {counts[k]}" for k,label in (("RUNNING","运行中"),("QUEUED","排队"),("WAITING_DEPS","等前置"),
                        ("NEED_HUMAN","等你决定"),("BLOCKED","阻塞"),("FROZEN","冻结")) if counts.get(k))
    lines = ["## 统计范围",""]
    lines.append(f"- 任务组：{project[0] if project else pid}（任务组编号 {pid}）· 范围：{SCOPES.get(scope,scope)}"
                 +(f"（{stamp(since)} 之后回件的运行）" if since else ""))
    lines.append(f"- 工作项：共 {total} 项，已完成 {done} 项，未完成 {open_items} 项"+(f"（{waiting}）" if waiting else "")
                 +(f"，其中 {untouched} 项还没有运行记录" if untouched else ""))
    lines.append(f"- 本报告统计 {data['items']} 项工作项的 {len(rows)} 次阶段运行"
                 +(f"，含 {failed} 次失败或中断" if failed else "")+(f"，{running} 次仍在运行" if running else "")
                 +f"；运行时间 {stamp(first)} 至 {stamp(last)}，统计于 {stamp(now)}")
    if open_items and scope!="done":
        lines.append(f"- 本任务组尚未全部完成，以下是阶段性结果：未完成工作项的耗时计到统计时刻，成本只含已发生的运行；"
                     "全部完成后数字还会变化。可在「范围」选「仅已完成的工作项」看已收尾部分")
    lines.append("- 口径：tokens 以服务商回报为准，未回报时按提示与输出字节估算；耗时按工作项全程（首次运行到完成或现在），"
                 "分为执行、排队、等待人工；工人画像与绩效只看本范围内的运行，人工评分来自全部已填写的追踪调查")
    return lines


def summarize(db, pid, items=None, since=None):
    """Cost, time and waste for a project (or a set of its items, or a period)."""
    flow_of = flows(db)
    rows = enrich(run_rows(db,pid,items),flow_of)
    if since is not None:
        rows = [r for r in rows if (r["finished"] or 0)>since]
    total_tokens = sum(r["tokens"] for r in rows)
    total_cost = sum(r["cost"] for r in rows)
    def share(selector):
        tokens = sum(r["tokens"] for r in rows if selector(r))
        return tokens,(tokens/total_tokens if total_tokens else 0)
    rework = share(lambda r:r["outcome"]=="rejected" or r["verdict"]=="REWORK")
    failure = share(lambda r:r["status"] in FAIL_STATES)
    asked = share(lambda r:r["verdict"] in ("NEED_HUMAN","BLOCKED"))
    planning = planning_usage(db,pid,since)
    ids = {r["item"] for r in rows} if items is None else set(items)
    times = item_times(db,ids)
    by_stage = defaultdict(lambda:{"runs":0,"minutes":0.0,"tokens":0,"cost":0.0,"name":""})
    by_worker = defaultdict(lambda:{"runs":0,"minutes":0.0,"tokens":0,"cost":0.0,"accepted":0,"rejected":0,"failed":0})
    for r in rows:
        s = by_stage[r["stage"]]
        s["name"] = r["stage_name"]
        s["runs"] += 1
        s["minutes"] += r["minutes"]
        s["tokens"] += r["tokens"]
        s["cost"] += r["cost"]
        if r["worker"] is not None:
            w = by_worker[r["worker"]]
            w["name"] = r["worker_name"]
            w["runs"] += 1
            w["minutes"] += r["minutes"]
            w["tokens"] += r["tokens"]
            w["cost"] += r["cost"]
            w["accepted"] += r["outcome"]=="accepted"
            w["rejected"] += r["outcome"]=="rejected"
            w["failed"] += r["status"] in FAIL_STATES
    decision_counts = Counter()
    returns = set()
    decision_rows = db.execute(f"""SELECT d.item,d.action,d.reason FROM decisions d JOIN work_items i ON i.id=d.item
        WHERE i.project=? AND d.reason!='HUMAN_NOTE' AND (d.action IS NULL OR (d.action!='superseded' AND d.action NOT LIKE 'auto%'))
        {'AND d.created>?' if since else ''}""",(pid,since) if since else (pid,))
    for d in decision_rows:
        if items is not None and d["item"] not in ids:
            continue
        decision_counts[d["reason"]] += 1
        if d["action"]=="return" and d["reason"]!="WORKFLOW_MIGRATION":
            returns.add(d["item"])
    return {"rows":rows,"tokens":total_tokens,"cost":total_cost,"estimated":any(r["estimated"] for r in rows),
            "rework":rework,"failure":failure,"asked":asked,"planning":planning,
            "times":times,"stages":dict(by_stage),"workers":dict(by_worker),
            "decisions":dict(decision_counts),"returned_items":sorted(returns),"items":len(ids)}


def suggestions(db, pid, data=None):
    """Concrete ways to spend fewer tokens, less time and fewer human interruptions, with lesson candidates."""
    data = data or summarize(db,pid)
    rows = data["rows"]
    tips, lessons = [],[]
    if data["rework"][1]>=0.2:
        reasons = defaultdict(Counter)
        for r in rows:
            if r["outcome"]=="rejected" and r["rejected_for"]:
                reasons[(r["stage"],r["stage_name"])][snippet(r["rejected_for"],80)] += 1
        for (sid,name),counter in sorted(reasons.items(),key=lambda kv:-sum(kv[1].values()))[:2]:
            top = [t for t,n in counter.most_common(3) if n>=1]
            tips.append(f"返修消耗了 {data['rework'][1]:.0%} 的 tokens。「{name}」最常被打回的原因："
                        +"；".join(top)+"。写进该阶段提示词或任务的验收标准，可减少返修轮次。")
            lessons += [(sid,name,"上一批常见返修问题，交付前自查："+t) for t in top]
    if data["failure"][1]>=0.1:
        worst = Counter()
        for r in rows:
            if r["status"] in FAIL_STATES:
                worst[(r["worker_name"] or "人工",r["stage_name"])] += r["tokens"] or 1
        (who,where),_ = worst.most_common(1)[0]
        tips.append(f"失败与中断消耗了 {data['failure'][1]:.0%} 的 tokens，集中在 {who} 的「{where}」。"
                    "检查该工人的环境与额度，或在工人页调低它在这一阶段的优先级。")
    # A cheaper worker with comparable quality on the same stage.
    per = defaultdict(lambda:defaultdict(list))
    for r in rows:
        if r["worker"] is not None and r["status"]=="COMPLETED":
            per[r["stage"]][r["worker"]].append(r)
    for sid,workers in per.items():
        stats = []
        for wid,runs in workers.items():
            judged = [r for r in runs if r["outcome"]]
            if len(runs)<MIN_RUNS:
                continue
            acceptance = sum(r["outcome"]=="accepted" for r in judged)/len(judged) if judged else None
            stats.append((runs[0]["worker_name"],acceptance,sum(r["tokens"] for r in runs)/len(runs),runs[0]["stage_name"]))
        for a in stats:
            for b in stats:
                if (a is not b and a[1] is not None and b[1] is not None and b[1]>=a[1]-0.1
                        and a[2]>0 and b[2]<0.7*a[2]):
                    tips.append(f"「{a[3]}」中 {b[0]} 的交付通过率与 {a[0]} 相当，但每次少用约 "
                                f"{(1-b[2]/a[2]):.0%} tokens（{b[2]:,.0f} 对 {a[2]:,.0f}），可优先派给 {b[0]}。")
    prompt = defaultdict(list)
    cache = defaultdict(lambda:[0,0])
    for r in rows:
        if r.get("prompt_bytes"):
            prompt[r["stage_name"]].append(r["prompt_bytes"])
        if r.get("input_tokens"):
            cache[r["stage_name"]][0] += r["input_tokens"]
            cache[r["stage_name"]][1] += r.get("cached_tokens") or 0
    for name,sizes in prompt.items():
        if median(sizes)>60_000:
            tips.append(f"「{name}」的提示词中位数约 {median(sizes)/1024:.0f} KiB。精简上下文（只传最近一轮回件和必要文件路径）可直接降低输入 tokens。")
    for name,(inp,cached) in cache.items():
        if inp>200_000 and cached/inp<0.2:
            tips.append(f"「{name}」输入缓存命中率只有 {cached/inp:.0%}。把稳定不变的说明放在提示词前部、变化内容放后部，有助于命中缓存。")
    interventions = sum(data["decisions"].values())
    if data["items"] and interventions/data["items"]>1:
        common = max(data["decisions"].items(),key=lambda kv:kv[1])[0]
        from .diagnosis import DECISION_REASONS
        tips.append(f"平均每件需要人工 {interventions/data['items']:.1f} 次，最多的是「{DECISION_REASONS.get(common,common)}」。"
                    "在任务书里写清验收标准、开工前把问题答完，能减少中途找你。")
    times = data["times"].values()
    wall = sum(t["wall"] for t in times)
    if wall:
        queue = sum(t["queue"] for t in times)/wall
        human = sum(t["human"] for t in times)/wall
        if queue>=0.5:
            tips.append(f"排队等待占总耗时 {queue:.0%}。增加相应阶段工人的并发或启用备用工人，可缩短交付周期。")
        if human>=0.4:
            tips.append(f"等待人工占总耗时 {human:.0%}。可调小「集中处理」的等待时长，或让工人在提问前先给出推荐结论。")
    return tips,lessons


# ---------- surveys and performance ----------

def performance(db, pid, items):
    """The sheet shown in a survey: what the batch cost, how long it took, how each worker did, and a grade."""
    data = summarize(db,pid,items)
    rows = data["rows"]
    returned = set(data["returned_items"])
    returned.update(r["item"] for r in rows if r["outcome"]=="rejected" or r["verdict"]=="REWORK")
    first_pass = len({r["item"] for r in rows}-returned)
    interventions = sum(data["decisions"].values())
    failures = sum(r["status"] in FAIL_STATES for r in rows)
    auto = 100*(0.5*(first_pass/len(items) if items else 0)
                +0.3*(1-min(1,interventions/max(1,len(items))))
                +0.2*(1-min(1,failures/max(1,len(rows)))))
    times = data["times"].values()
    tips,lessons = suggestions(db,pid,data)
    workers = {}
    for wid,w in data["workers"].items():
        judged = w["accepted"]+w["rejected"]
        workers[str(wid)] = {"name":w["name"],"runs":w["runs"],"tokens":w["tokens"],"cost":round(w["cost"],4),
                             "minutes":round(w["minutes"],1),"acceptance":(w["accepted"]/judged) if judged else None,
                             "failed":w["failed"]}
    return {"items":len(items),"first_pass":first_pass,"interventions":interventions,"failures":failures,
            "tokens":data["tokens"],"cost":round(data["cost"],4),"estimated":data["estimated"],
            "rework_share":data["rework"][1],"failure_share":data["failure"][1],
            "wall":sum(t["wall"] for t in times),"active":sum(t["active"] for t in times),
            "human":sum(t["human"] for t in times),"queue":sum(t["queue"] for t in times),
            "auto_score":round(auto),"auto_grade":grade(auto),"workers":workers,"tips":tips,
            "lessons":[{"stage":s,"stage_name":n,"text":t} for s,n,t in lessons]}


def brief_items(db, bid):
    ids = [r[0] for r in db.execute("SELECT item FROM brief_items WHERE brief=?",(bid,))]
    if ids:
        return ids
    row = db.execute("SELECT project,plan FROM briefs WHERE id=?",(bid,)).fetchone()
    keys = [r["id"] for r in json.loads(row["plan"] or "[]")]
    if not keys:
        return []
    return [r[0] for r in db.execute(f"""SELECT id FROM work_items WHERE project=?
        AND external_id IN ({','.join('?'*len(keys))})""",(row["project"],*keys))]


def create_due(db):
    """Open a follow-up survey for each confirmed brief whose tasks are all done and that actually ran."""
    created = []
    for b in db.execute("""SELECT b.id,b.project,b.title FROM briefs b LEFT JOIN surveys s ON s.brief=b.id
                           WHERE b.status='CONFIRMED' AND s.id IS NULL""").fetchall():
        items = brief_items(db,b["id"])
        if not items:
            continue
        marks = ",".join("?"*len(items))
        open_items = db.execute(f"SELECT count(*) FROM work_items WHERE id IN ({marks}) AND status!='DONE'",items).fetchone()[0]
        ran = db.execute(f"SELECT count(*) FROM stage_runs WHERE item IN ({marks})",items).fetchone()[0]
        if open_items or not ran:
            continue
        sheet = performance(db,b["project"],items)
        sheet["title"] = b["title"]
        with transaction(db):
            sid = db.execute("INSERT OR IGNORE INTO surveys(project,brief,created,snapshot) VALUES(?,?,?,?)",
                             (b["project"],b["id"],time.time(),encode(sheet))).lastrowid
            event(db,"SURVEY",f"任务书「{b['title']}」已全部完成，追踪调查已加入下一批集中处理",b["project"])
        created.append(sid)
    return created


def pending_surveys(db, pid):
    return db.execute("SELECT * FROM surveys WHERE project=? AND status='PENDING' ORDER BY id",(pid,)).fetchall()


def submit_survey(db, sid, *, overall, quality, met, timeliness, comment="", workers=None, adopt=()):
    """Record the operator's evaluation, compute the final grade, and turn adopted suggestions into lessons."""
    for name,value in (("整体效果",overall),("质量",quality),("时效",timeliness)):
        if type(value) is not int or not 1<=value<=5:
            raise ValueError(f"{name}请打 1 到 5 分")
    if met not in ("yes","partly","no"):
        raise ValueError("请选择是否达到验收标准")
    workers = {str(k):int(v) for k,v in (workers or {}).items() if v}
    if any(not 1<=v<=5 for v in workers.values()):
        raise ValueError("工人评分请填 1 到 5 分，不评可留 0")
    with transaction(db):
        row = db.execute("SELECT * FROM surveys WHERE id=?",(sid,)).fetchone()
        if not row or row["status"]!="PENDING":
            raise ValueError("这份调查已处理")
        sheet = json.loads(row["snapshot"])
        human = (overall*0.5+quality*0.3+timeliness*0.2)/5*100*{"yes":1,"partly":0.85,"no":0.6}[met]
        final = round(0.6*human+0.4*sheet.get("auto_score",0))
        db.execute("""UPDATE surveys SET status='DONE',answered=?,overall=?,quality=?,met=?,timeliness=?,comment=?,
            workers=?,score=?,grade=? WHERE id=?""",(time.time(),overall,quality,met,timeliness,comment.strip(),
            encode(workers),final,grade(final),sid))
        adopted = 0
        for lesson in adopt:
            text = str(lesson.get("text","")).strip()
            if text and lesson.get("stage"):
                adopted += db.execute("""INSERT OR IGNORE INTO lessons(project,stage,text,source,created)
                    VALUES(?,?,?,?,?)""",(row["project"],lesson["stage"],text[:400],f"survey:{sid}",time.time())).rowcount
        event(db,"SURVEY",f"「{sheet.get('title','任务')}」追踪调查完成：绩效 {grade(final)}（{final} 分）"
                          +(f"，采纳经验 {adopted} 条" if adopted else ""),row["project"])
    return f"已记录评价：绩效 {grade(final)}（{final} 分）"+(f"，{adopted} 条经验将写入后续提示词" if adopted else "")


def skip_survey(db, sid):
    with transaction(db):
        row = db.execute("SELECT project,status FROM surveys WHERE id=?",(sid,)).fetchone()
        if not row or row["status"]!="PENDING":
            raise ValueError("这份调查已处理")
        db.execute("UPDATE surveys SET status='SKIPPED',answered=? WHERE id=?",(time.time(),sid))
        event(db,"SURVEY","已跳过一份追踪调查",row["project"])
    return "已跳过本次追踪调查"


def stage_lessons(db, pid, stage):
    return [r[0] for r in db.execute("""SELECT text FROM lessons WHERE project=? AND stage=? AND active=1
                                        ORDER BY id DESC LIMIT 8""",(pid,stage))]


# ---------- presentation ----------

def money(value):
    return f"{value:,.2f}" if value else "0"


def report_markdown(db, pid, scope="all", now=None):
    items,since = scope_filter(db,pid,scope,now)
    data = summarize(db,pid,items,since)
    tips,_ = suggestions(db,pid,data)
    prof = profiles(db,pid,items,since)
    times = data["times"].values()
    wall = sum(t["wall"] for t in times) or 0
    lines = scope_lines(db,pid,data,scope,since,now)+["","## 成本",""]
    lines.append(f"- 累计 {data['tokens']:,} tokens"+("（含按字节估算）" if data["estimated"] else "")
                 +f"，按工人单价估算 {money(data['cost'])}")
    lines.append(f"- 返修占 {data['rework'][1]:.0%}，失败与中断占 {data['failure'][1]:.0%}，请人工判断占 {data['asked'][1]:.0%}")
    if data["planning"][0]:
        lines.append(f"- 任务书 AI 规划 {data['planning'][0]} 次，{data['planning'][1]:,} tokens（工人试调用不属于任务组，不计入）")
    lines += ["","## 耗时",""]
    if not data["rows"]:
        lines.append("- 本范围内没有运行记录")
    if wall:
        lines.append(f"- {len(data['times'])} 件合计 {wall/60:.1f} 小时：执行 {sum(t['active'] for t in times)/wall:.0%}，"
                     f"排队 {sum(t['queue'] for t in times)/wall:.0%}，等待人工 {sum(t['human'] for t in times)/wall:.0%}")
    for s in sorted(data["stages"].values(),key=lambda s:-s["minutes"])[:6]:
        lines.append(f"- 「{s['name']}」{s['runs']} 次，平均 {s['minutes']/s['runs']:.1f} 分钟，平均 {s['tokens']/s['runs']:,.0f} tokens")
    lines += ["","## 工人画像",""]
    for p in sorted(prof.values(),key=lambda p:-p["runs"]):
        lines.append(f"### {p['name']} · 绩效 {p['grade'] or '—'}"+(f" · 人工评分 {p['rating']:.1f}" if p["rating"] else ""))
        lines.append(f"{p['runs']} 次运行，{p['tokens']:,} tokens，估算 {money(p['cost'])}")
        lines += ["擅长："+s for s in p["strengths"]] or ["擅长：样本不足，继续观察"]
        lines += ["能力边界："+s for s in p["limits"]]
        if p["recommended"]:
            lines.append("建议指派："+"、".join(p["recommended"]))
        if p["groups"]:
            lines.append("交付较多的任务类型："+"、".join(f"{g}（{n}）" for g,n in p["groups"]))
        lines.append("")
    lines += ["## 改进建议",""]+(["- "+t for t in tips] or ["暂无明显的浪费或瓶颈。"])
    surveys = db.execute("SELECT snapshot,score,grade,overall,comment FROM surveys WHERE project=? AND status='DONE' ORDER BY id DESC LIMIT 5",(pid,)).fetchall()
    lines += ["","## 追踪调查",""]
    pending = len(pending_surveys(db,pid))
    if pending:
        lines.append(f"- {pending} 份待填写，已加入集中处理")
    for s in surveys:
        sheet = json.loads(s["snapshot"])
        lines.append(f"- 「{sheet.get('title','任务')}」绩效 {s['grade']}（{s['score']} 分），整体 {s['overall']}/5"
                     +(f"：{snippet(s['comment'],50)}" if s["comment"] else ""))
    if not surveys and not pending:
        lines.append("- 任务书全部完成后会生成追踪调查。")
    active = db.execute("SELECT stage,text FROM lessons WHERE project=? AND active=1 ORDER BY id DESC",(pid,)).fetchall()
    if active:
        names = flows(db)(pid)
        lines += ["","## 已采纳的经验（会写入对应阶段的提示词）",""]
        lines += [f"- 「{names.get(r['stage'],{}).get('name',r['stage'])}」{r['text']}" for r in active[:12]]
    return "\n".join(lines)+"\n"


def report_json(db, pid, scope="all", now=None):
    now = now or time.time()
    items,since = scope_filter(db,pid,scope,now)
    data = summarize(db,pid,items,since)
    tips,lessons = suggestions(db,pid,data)
    prof = profiles(db,pid,items,since)
    counts = Counter(r[0] for r in db.execute("SELECT status FROM work_items WHERE project=?",(pid,)))
    return {"scope":{"key":scope,"label":SCOPES.get(scope,scope),"since":since,"measured_at":now,
                     "items_total":sum(counts.values()),"items_done":counts.get("DONE",0),
                     "items_measured":data["items"],"runs":len(data["rows"]),
                     "planning_calls":data["planning"][0],"planning_tokens":data["planning"][1]},
            "tokens":data["tokens"],"cost":round(data["cost"],4),"estimated":data["estimated"],
            "shares":{"rework":data["rework"][1],"failure":data["failure"][1],"asked":data["asked"][1]},
            "times":{str(k):v for k,v in data["times"].items()},
            "workers":{str(w):{k:p[k] for k in ("name","grade","rating","runs","tokens","cost","strengths","limits","recommended")}
                       for w,p in prof.items()},
            "suggestions":tips,"lesson_candidates":[{"stage":s,"stage_name":n,"text":t} for s,n,t in lessons]}

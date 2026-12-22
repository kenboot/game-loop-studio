import platform
import shutil
import sqlite3
import time
import urllib.error
import urllib.request
from pathlib import Path
from datetime import date

from .assignments import cooldown_reason
from .runner import CODEX_CORE_ERROR, CODEX_CORE_HINT, executable
from .store import event, transaction
from .workflow import validate
from .usage import daily_usage


def light(state):
    if state in ("异常","认证失效","未找到","调用失败","上次启动失败","上次命令启动失败","上次工具受限",
                 "上次调用失败","上次认证失败","上次调用超时"):
        return "red"
    if state in ("冷却中","达每日上限","注意","上次调用限流"):
        return "amber"
    if state in ("正常","可达","已设置","直连","调用正常"):
        return "green"
    return "gray"


def group_light(states):
    lamps = {light(s) for s in states}
    for color in ("red","amber","gray","green"):
        if color in lamps:
            return color
    return "gray"


def preflight(db,home,pid):
    row = db.execute("""SELECT p.path,v.source FROM projects p JOIN workflow_versions v ON p.active_version=v.id
                        WHERE p.id=?""",(pid,)).fetchone()
    flow = validate(row[1],Path(row[0]).parent)
    if shutil.disk_usage(home).free < 1024**3:
        raise ValueError("数据磁盘可用空间低于 1 GB，请先释放空间")
    for key,space in flow.get("workspaces",{}).items():
        if not Path(space["path"]).is_dir():
            raise ValueError(f"缺少工作区 {key}：{space['path']}")
    enabled = [w for w in db.execute("SELECT * FROM workers WHERE role!='DISABLED'")]
    agents = [w for w in enabled if w["backend"]!="script"]
    if agents and all(w["auth_error"] for w in agents) and any(s["kind"]=="agent" for s in flow["stages"]):
        raise ValueError("所有已启用的模型工人都需要重新登录，请在工人页恢复后再开始")
    if enabled and all(not executable(w["backend"],w["executable"]) for w in enabled):
        raise ValueError("找不到任何已启用工人的可执行文件，请在工人页检查路径")


def save_checks(db,rows):
    with transaction(db):
        for _,(category,target,state,detail) in rows:
            if state=="未检测" and db.execute("SELECT 1 FROM health_checks WHERE category=? AND target=?",
                                            (category,target)).fetchone():
                continue
            db.execute("INSERT OR REPLACE INTO health_checks VALUES(?,?,?,?,?)",(category,target,state,detail,time.time()))
        event(db,"HEALTH","环境检测已刷新")


def read_checks(db):
    rows = db.execute("""SELECT category,target,state,detail FROM health_checks ORDER BY
                         CASE category WHEN '本地' THEN 0 WHEN '网络' THEN 1 ELSE 2 END,target""").fetchall()
    live = subscription_states(db,db.execute("SELECT * FROM workers")) if rows else {}
    result = []
    for group,name,state,detail in rows:
        if group=="订阅":
            state,detail = live.get(name,(state,detail))
        result.append((len(result),(group,name,state,detail)))
    return result


def subscription_states(db,workers):
    from .capabilities import describe
    now = time.time()
    totals = daily_usage(db)
    last = {r["worker"]:r for r in db.execute("""SELECT id,worker,run,state,finished,activity,source_dir
        FROM executions WHERE id IN (
            SELECT (SELECT e.id FROM executions e WHERE e.worker=w.id AND e.finished IS NOT NULL
                    AND (e.called>0 OR e.state='LAUNCH_ERROR') ORDER BY e.finished DESC,e.id DESC LIMIT 1)
            FROM workers w WHERE w.backend NOT IN ('script','gemini'))""")}
    rows = {}
    for w in workers:
        if w["backend"] in ("gemini","script"):
            continue
        cooldown = cooldown_reason(w,now)
        state = "认证失效" if w["auth_error"] else "冷却中" if cooldown else "未启用" if w["role"]=="DISABLED" else "待验证"
        detail = ""
        if state=="冷却中":
            detail = "工作台"+cooldown+"，到时自动恢复派单资格。"+(w["error"] or "")[:220]+" · "
        recent = last.get(w["id"])
        if recent is not None:
            status = recent["state"]
            reason = " ".join((recent["activity"] or "").split())[:300]
            label = {"COMPLETED":"调用正常","AUTH_ERROR":"上次认证失败","RATE_LIMITED":"上次调用限流",
                     "LAUNCH_ERROR":"上次启动失败","TOOL_DENIED":"上次工具受限","TIMEOUT":"上次调用超时",
                     "CANCELLED":"上次已中断"}.get(status,"上次调用失败")
            if status=="LAUNCH_ERROR" and CODEX_CORE_ERROR in reason:
                label = "上次命令启动失败"
                reason = CODEX_CORE_HINT
            if state=="待验证":
                state = label
            folder = Path(recent["source_dir"] or "")
            origin = f"第 #{recent['run']} 轮" if recent["run"] is not None else f"调用 #{recent['id']}"
            if recent["run"] is None and folder.parent.parent.name=="planning" and folder.parent.name.isdecimal():
                origin = f"任务书 #{folder.parent.name} 规划"
            when = time.strftime("%m-%d %H:%M",time.localtime(recent["finished"]))
            detail += f"{when} · {origin}"+(f" · {reason}" if reason and status!="COMPLETED" else "")+" · "
        used = w["used"] if w["usage_day"]==date.today().isoformat() else 0
        if w["daily_cap"] and used>=w["daily_cap"] and state not in ("认证失效","冷却中","未启用"):
            state = "达每日上限"
        tokens = totals.get(w["id"],{}).get("tokens")
        rows[w["name"]] = (state,detail+f"额度组 {w['quota_group'] or w['name']} · 今日派单及试调用 {used} / {w['daily_cap'] or '不限'} 次 · "
            + (f"已报告 {tokens:,} tokens" if tokens is not None else "暂无 token 回报")
            + (" · 自动派单停用" if w["role"]=="DISABLED" else "")
            + "".join(" · "+line for line in describe(db,w["id"],now)))
    return rows


def checks(home, workers, network=False, quotas=False):
    rows = []
    def add(group,name,state,detail):
        rows.append((len(rows),(group,name,state,detail)))
    add("本地","Python","正常",platform.python_version())
    from contextlib import closing
    from .store import connect
    with closing(connect(home)) as db:
        mode = db.execute("PRAGMA journal_mode").fetchone()[0]
        add("本地","SQLite","正常" if mode=="wal" else "注意",f"{sqlite3.sqlite_version} · {mode.upper()}")
        subscriptions = subscription_states(db,workers)
    free = shutil.disk_usage(home).free/1024**3
    add("本地","数据磁盘","异常" if free<1 else "注意" if free<5 else "正常",f"{free:.1f} GB 可用 · {home}")
    for w in workers:
        if w["backend"]=="gemini":
            continue
        path = executable(w["backend"],w["executable"])
        add("本地",w["name"],"正常" if path else "未找到",path or "可在工人设置中指定路径")
        if w["backend"]=="script":
            continue
        add("订阅",w["name"],*subscriptions[w["name"]])
        if quotas and w["backend"] in ("codex","agy","kimi"):
            from .quotas import agy_quota,codex_quota,kimi_quota
            try:
                from .accounts import environment
                from .runner import worker_environment
                env = worker_environment(w["backend"],environment(home,dict(w).get("account")))
                detail = agy_quota(w,home,env) if w["backend"]=="agy" else {"codex":codex_quota,"kimi":kimi_quota}[w["backend"]](w,env)
                add("服务商额度",w["name"],"正常",detail+" · "+time.strftime("%m-%d %H:%M")+" 查询")
            except (ValueError,OSError,RuntimeError,ImportError) as exc:
                add("服务商额度",w["name"],"待确认",str(exc) or "服务商查询超时")
        elif w["backend"]=="agy":
            add("服务商额度",w["name"],"未检测","点击「刷新服务商额度」，也可打开 Antigravity 官方额度面板")
        elif w["backend"]=="kimi":
            add("服务商额度",w["name"],"未检测","点击「刷新服务商额度」查询 Kimi 订阅")
    proxies = urllib.request.getproxies()
    add("网络","代理","已设置" if proxies else "直连","、".join(k for k in proxies if k!="no") or "系统默认")
    for name,url in (("OpenAI","https://api.openai.com"),("Antigravity","https://antigravity.google")):
        if not network:
            add("网络",name,"未检测","点击「检测网络」测试 HTTPS 连接")
            continue
        start = time.monotonic()
        try:
            with urllib.request.urlopen(urllib.request.Request(url,method="HEAD"),timeout=4) as response:
                code = response.status
        except urllib.error.HTTPError as exc:
            code = exc.code
        except OSError as exc:
            import re
            reason = re.sub(r"(://)[^/\s@]+@",r"\1***@",str(getattr(exc,"reason",exc)))
            add("网络",name,"异常",reason)
            continue
        add("网络",name,"可达",f"HTTPS {code} · {int((time.monotonic()-start)*1000)} ms")
    return rows

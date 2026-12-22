import json
import time
from datetime import date,datetime

from .workflow import is_review

BACKENDS={"codex":"Codex","agy":"Antigravity","kimi":"Kimi Code","script":"本地脚本"}
CHATGPT_API = "chatgptapi"
CODEX_CORE_ERROR = "registered Core launch requires an installed app"
CODEX_LOCAL_START_ERROR = "Codex 工作进程无法初始化本机运行服务："
MISSING_PROGRAM = "本机缺少工人程序："
# Backends whose workers, by default, only take stages the task group's stage assignment names them for.
OPT_IN_BACKENDS={"kimi"}
RERUN_LABELS = {"rerun":"人工 · 本次指定重跑","auto_failover":"执行异常后自动换人",
                "auto_switch":"返修超限后自动换人","auto_write_retry":"交付目录拒写后自动换人",
                "auto_capability":"工人能力不足后自动换人",
                "unknown":"历史重跑，来源未记录"}


def worker_engine(backend):
    """The installed CLI needed by a worker. ChatGPT API uses Codex only as a local sandbox."""
    return "codex" if backend==CHATGPT_API else backend


def routed_only(worker):
    """True when this worker only takes stages its task group's stage assignment names it for."""
    keys = worker.keys() if hasattr(worker,"keys") else ()
    value = worker["routed_only"] if "routed_only" in keys else None
    if value is not None:
        return bool(value)
    from .adapters import get
    adapter = get(worker["backend"])
    return adapter["opt_in"] if adapter else worker["backend"] in OPT_IN_BACKENDS


DEFAULT_TIMEOUT = 1800
PRODUCE_TIMEOUT = 3600   # a maker stage may build a whole batch in one round (Example: 21 sounds, 3 × 1800 s)


def stage_timeout(stage, flow):
    """Seconds a run of this stage may take. A stage's own timeout_sec wins; otherwise producing agent stages get at
    least defaults.produce_timeout_sec (one hour), reviews and scripts defaults.timeout_sec."""
    if "timeout_sec" in stage:
        return stage["timeout_sec"]
    defaults = flow.get("defaults",{}) or {}
    timeout = defaults.get("timeout_sec",DEFAULT_TIMEOUT)
    if stage.get("kind")=="agent" and not is_review(stage):
        timeout = max(timeout,defaults.get("produce_timeout_sec",PRODUCE_TIMEOUT))
    return timeout


def effective_flow(db,project,flow):
    """The flow plus the task group's own choices of who works each stage (see stage_assignment)."""
    from .stage_assignment import preferences,runtime
    saved={sid:json.loads(workers) for sid,workers in db.execute(
        "SELECT stage,workers FROM review_assignments WHERE project=?",(project,))}
    reviews={sid:order for sid,order in saved.items() if any(s["id"]==sid and is_review(s) for s in flow["stages"])}
    return runtime(flow,preferences(db,project),reviews)


def review_order(stage):
    return stage.get("review_order",[])


def review_rank(stage,worker):
    for index,choice in enumerate(review_order(stage)):
        if choice in (worker["backend"],worker["id"]):
            return index
    return None


def ordered_review_workers(stage,workers):
    return sorted((w for w in workers if review_rank(stage,w) is not None),
                  key=lambda w:(review_rank(stage,w),w["role"]!="PRIMARY",w["priority"],w["id"]))


def choice_name(choice,workers):
    if isinstance(choice,str):
        return BACKENDS.get(choice,choice)
    return next((w["name"] for w in workers if w["id"]==choice),"工人已移除")


def assignment_text(stage,workers):
    order=review_order(stage)
    return " · ".join(("首选 " if i==0 else "备选 ")+choice_name(c,workers) for i,c in enumerate(order)) if order else "按能力与优先级分配"


RETRY_FLOOR = 1200            # seconds a rate-limited worker rests when the service gives no reset time
RETRY_CEILING = 14*86400
UNITS = {"d":86400,"day":86400,"天":86400,"h":3600,"hr":3600,"hour":3600,"小时":3600,
         "m":60,"min":60,"minute":60,"分":60,"分钟":60,"s":1,"sec":1,"second":1,"秒":1}
DURATION = r"((?:\d+(?:\.\d+)?\s*(?:days?|d|hours?|hrs?|h|minutes?|mins?|m(?!s)|seconds?|secs?|s|天|小时|分钟|分|秒)\s*)+)"


def reset_delay(text):
    """Seconds until a provider says the quota resets ('Resets in 121h14m48s', 'try again in 5 minutes',
    'Retry-After: 3600', '请 2 小时后重试'); None when the message gives no time."""
    import re
    text = text or ""
    found = None
    for pattern in (r"reset[s]?\s+(?:in|after)\s+"+DURATION,r"(?:try again|retry)\s+(?:in|after)\s+"+DURATION,
                    DURATION+r"\s*(?:后|之后)(?:重试|恢复|重置)"):
        match = re.search(pattern,text,re.I)
        if match:
            found = match[1]
            break
    if found is None:
        header = re.search(r"retry[-_ ]after[\"'\s:=]+(\d+)",text,re.I)
        return float(header[1]) if header else None
    total = 0.0
    for amount,unit in re.findall(r"(\d+(?:\.\d+)?)\s*([a-z]+|天|小时|分钟|分|秒)",found,re.I):
        unit = unit.lower()
        key = next((k for k in (unit,unit.rstrip("s")) if k in UNITS),None)
        if key:
            total += float(amount)*UNITS[key]
    return total or None


def cooldown_until(text,now):
    """When a rate-limited worker may be tried again: the provider's own reset time if it gave one."""
    delay = reset_delay(text)
    return now+min(max(delay or RETRY_FLOOR,RETRY_FLOOR),RETRY_CEILING)


def capacity_text(worker):
    text = f"全工作台 {worker['busy']}/{worker['capacity']}"
    if "busy_sources" in worker.keys() and worker["busy_sources"]:
        text += " · "+worker["busy_sources"]
    return text


def cooldown_reason(worker,now):
    if worker["cooldown"]>now:
        until = datetime.fromtimestamp(worker["cooldown"])
        same_day = until.date()==datetime.fromtimestamp(now).date()
        detail = (worker["error"] or "").lower() if "error" in worker.keys() else ""
        cause = "暂缓派单"
        if detail.startswith(("启动失败：","工具权限受限：")):
            cause = detail.split("：",1)[0]
        elif "工具调用被无界面运行环境拒绝" in detail:
            cause = "工具权限受限"
        elif "命令进程未启动" in detail or "无法初始化本机运行服务" in detail:
            cause = "启动失败"
        elif any(term in detail for term in ("quota","额度","usage limit","usage_limit")):
            cause = "额度用完"
        elif any(term in detail for term in ("限流","too many requests","rate limit","retry-after","429","resource_exhausted")):
            cause = "服务商限流"
        return cause+"，冷却至 "+until.strftime("%H:%M" if same_day else "%m-%d %H:%M")
    return ""


def availability(worker,now=None,*,planning=False):
    now=time.time() if now is None else now
    if worker["role"]=="DISABLED":
        return "已停用"
    from .accounts import needs_account
    if needs_account(worker):
        return "需要绑定账号"
    if worker["auth_error"]:
        return "需要登录"
    cooldown = cooldown_reason(worker,now)
    if "error" in worker.keys() and (worker["error"] or "").startswith("启动失败："+MISSING_PROGRAM):
        from .runner import executable
        if not (planning and worker["backend"]==CHATGPT_API) and not executable(worker["backend"],worker["executable"]):
            return "等待本机工人程序，安装或修正路径后自动恢复"
        cooldown = ""
    if cooldown:
        # The model answered, but its Windows command helper failed. Text-only planning needs no helper.
        shell_only = (planning and "backend" in worker.keys() and worker_engine(worker["backend"])=="codex" and
                      worker["error"].startswith(("启动失败：Codex 命令进程未启动："+CODEX_CORE_ERROR,CODEX_LOCAL_START_ERROR,
                                                "启动失败："+CODEX_LOCAL_START_ERROR)))
        if not shell_only:
            return cooldown
    if worker["daily_cap"] and worker["usage_day"]==date.fromtimestamp(now).isoformat() and worker["used"]>=worker["daily_cap"]:
        return "达到每日上限"
    if worker["busy"]>=worker["capacity"]:
        return "并发已满 · "+capacity_text(worker)
    return ""

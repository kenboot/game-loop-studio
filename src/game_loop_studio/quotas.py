import asyncio
import json
import re
import subprocess
import os
import queue
import socket
import threading
import time
import urllib.request
from datetime import datetime
from pathlib import Path

from .runner import executable,worker_environment


def kimi_quota_text(payload):
    result = payload.get("data") or {}
    rows = (result.get("quota") or {}).get("usages") or {}
    details = []
    for key,row in rows.items():
        ratio = row.get("usedRatio") if isinstance(row,dict) else None
        if type(ratio) not in (float,int) or not 0<=ratio<=1:
            continue
        label = {"limit5h":"5 小时","limit7d":"7 天","limit30d":"30 天"}.get(key,key)
        reset = ""
        try:
            reset = datetime.fromisoformat(row.get("resetAt","")).astimezone().strftime("（%m-%d %H:%M 重置）")
        except (TypeError,ValueError):
            pass
        details.append(f"{label}剩余 {(1-ratio)*100:.2f}%{reset}")
    if result.get("kind")!="ok" or not details:
        raise ValueError("Kimi 账户没有返回可用额度，请检查订阅登录")
    return " · ".join(details)


def kimi_quota(worker, env=None):
    """Read the subscription from a private, short-lived official loopback server."""
    from .runner import stop_tree
    exe = executable("kimi",worker["executable"])
    if not exe:
        raise ValueError("找不到 Kimi Code CLI")
    with socket.socket() as sock:
        sock.bind(("127.0.0.1",0))
        port = sock.getsockname()[1]
    proc = subprocess.Popen([exe,"web","--host","127.0.0.1","--port",str(port),"--no-open"],env=env,
        stdin=subprocess.DEVNULL,stdout=subprocess.PIPE,stderr=subprocess.STDOUT,start_new_session=os.name!="nt",
        creationflags=getattr(subprocess,"CREATE_NO_WINDOW",0))
    lines = queue.Queue()
    def read_startup():
        for line in proc.stdout:
            lines.put(line.decode("utf-8","replace"))
        lines.put(None)
    reader = threading.Thread(target=read_startup,daemon=True)
    reader.start()
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())
    token = ""
    try:
        deadline = time.monotonic()+15
        port_seen = False
        while not (token and port_seen):
            line = lines.get(timeout=max(.01,deadline-time.monotonic()))
            if line is None or time.monotonic()>deadline:
                raise ValueError("Kimi 本地额度服务没有就绪")
            port_seen |= bool(re.search(rf"127\.0\.0\.1:{port}\b",line))
            match = re.search(r"(?:[?#&]token=|Bearer\s+|(?:bearer\s+)?token\s*:\s*)([A-Za-z0-9_./+=-]{12,})",line,re.I)
            if match:
                token = match[1]
        req = urllib.request.Request(f"http://127.0.0.1:{port}/api/v1/oauth/usage",headers={"Authorization":"Bearer "+token})
        with opener.open(req,timeout=15) as response:
            return kimi_quota_text(json.load(response))
    except (queue.Empty,OSError) as exc:
        raise ValueError("Kimi 官方额度查询失败，请检查登录后刷新") from exc
    finally:
        if proc.poll() is None:
            stop_tree(proc)
        reader.join(timeout=2)
        proc.stdout.close()


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self,*args):
        return None


async def _codex_limits(exe, env=None):
    proc = await asyncio.create_subprocess_exec(exe,"app-server","--listen","stdio://",env=env,
        stdin=subprocess.PIPE,stdout=subprocess.PIPE,stderr=subprocess.DEVNULL,limit=2**20,
        creationflags=getattr(subprocess,"CREATE_NO_WINDOW",0))

    async def send(body):
        proc.stdin.write((json.dumps(body)+"\n").encode())
        await proc.stdin.drain()

    async def response(request_id):
        while line := await proc.stdout.readline():
            msg = json.loads(line)
            if msg.get("id")==request_id:
                if msg.get("error"):
                    raise ValueError(msg["error"].get("message","额度查询失败"))
                return msg["result"]
        raise ValueError("Codex 在返回额度前已退出")

    try:
        async with asyncio.timeout(20):
            await send({"id":1,"method":"initialize","params":{"clientInfo":{"name":"game_loop_studio","version":"0.1"},"capabilities":None}})
            await response(1)
            await send({"method":"initialized"})
            await send({"id":2,"method":"account/rateLimits/read","params":None})
            return await response(2)
    finally:
        proc.stdin.close()
        if proc.returncode is None:
            proc.kill()
        await proc.wait()


def codex_quota(worker, env=None):
    exe = executable("codex",worker["executable"])
    if not exe:
        raise ValueError("找不到 Codex CLI")
    snapshot = asyncio.run(_codex_limits(exe,env)).get("rateLimits") or {}
    details = []
    for key in ("primary","secondary"):
        window = snapshot.get(key)
        if not window or window.get("usedPercent") is None:
            continue
        minutes = window.get("windowDurationMins")
        label = f"{minutes//60} 小时" if minutes and minutes%60==0 else f"{minutes} 分钟" if minutes else "额度窗口"
        remaining = max(0,100-window["usedPercent"])
        reset = datetime.fromtimestamp(window["resetsAt"]).strftime("%m-%d %H:%M") if window.get("resetsAt") else "未知"
        details.append(f"{label}剩余 {remaining:g}%（{reset} 重置）")
    credits = snapshot.get("credits") or {}
    if credits.get("balance") is not None:
        details.append("点数 "+str(credits["balance"]))
    if not details:
        raise ValueError("当前账号未提供数字额度")
    return " · ".join(details)


def agy_quota_text(report):
    details = []
    for line in report.splitlines():
        cells = line.strip().split("\t")
        if len(cells)!=4:
            continue
        group,period,remaining,when = cells
        if not re.fullmatch(r"\d+(?:\.\d+)?%",remaining):
            continue
        reset = ""
        try:
            reset = datetime.fromisoformat(when).astimezone().strftime("（%m-%d %H:%M 重置）")
        except ValueError:
            pass
        label = "周额度" if "weekly" in period.lower() else "5 小时" if "five hour" in period.lower() else period
        model = {"Gemini Models":"Gemini 模型","Claude and GPT models":"Claude / GPT"}.get(group,group)
        details.append(f"{model} {label}剩余 {remaining}{reset}")
    if not details:
        raise ValueError("官方额度面板暂无可读取的剩余百分比")
    return " · ".join(details)


def agy_quota(worker,home,env=None):
    exe = executable("agy",worker["executable"])
    if not exe:
        raise ValueError("找不到 Antigravity CLI")
    parent = Path(home).resolve()/"tools"/"account"
    parent.mkdir(parents=True,exist_ok=True)
    try:
        result = subprocess.run([exe,"-p","/usage"],env=env or worker_environment("agy"),cwd=parent,
            capture_output=True,stdin=subprocess.DEVNULL,encoding="utf-8",errors="replace",timeout=25,
            creationflags=getattr(subprocess,"CREATE_NO_WINDOW",0))
    except subprocess.TimeoutExpired as exc:
        raise ValueError("Antigravity 额度查询超时，可稍后刷新") from exc
    if result.returncode:
        raise ValueError("Antigravity 额度查询失败，可打开官方额度面板检查登录")
    return agy_quota_text(result.stdout)

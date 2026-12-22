"""Capture provider-reported usage without inferring tokens from text length."""
import json
import sqlite3
import time
from contextlib import closing
from itertools import chain

from .assignments import CHATGPT_API
from .store import connect,database_busy


def agy_result(path):
    """Read the terminal result event or a single response from older runs."""
    with path.open(encoding="utf-8-sig") as stream:
        try:
            first = json.loads(stream.readline())
        except ValueError:
            stream.seek(0)
            first = json.load(stream)
        if not isinstance(first,dict):
            raise ValueError("Antigravity 回件格式无效")
        if "event" not in first:
            return first
        for message in chain((first,),(json.loads(line) for line in stream if line.strip())):
            if not isinstance(message,dict):
                raise ValueError("Antigravity 回件格式无效")
            if message.get("event")=="result":
                if not isinstance(message.get("result"),dict):
                    raise ValueError("Antigravity 的结果事件缺少有效回件")
                return message["result"]
    raise ValueError("Antigravity 的回件尚未完整")


def usage_fields(backend, path):
    if backend=="script" or not path.is_file():
        return {}
    if backend==CHATGPT_API:
        # Task-book planning and earlier runs use a single Responses API receipt. Agent runs use Codex JSONL.
        try:
            with path.open(encoding="utf-8-sig") as log:
                if json.loads(log.readline()).get("type")=="thread.started":
                    backend = "codex"
        except (OSError,ValueError,AttributeError):
            pass
    if backend not in ("codex","agy","kimi"):
        from . import adapters
        adapter = adapters.get(backend)
        return adapters.usage(adapter,path) if adapter else {}
    if backend=="kimi":
        from .kimi import session_usage
        return session_usage(path.parent)[0]
    try:
        if backend=="codex":
            # Each completed turn supplies its own usage, including cached input.
            counters = []
            with path.open(encoding="utf-8-sig",errors="replace") as stream:
                for line in stream:
                    try:
                        obj = json.loads(line)
                    except ValueError:
                        continue
                    if isinstance(obj,dict) and obj.get("type")=="turn.completed" and obj.get("usage"):
                        counters.append(obj["usage"])
            if not counters:
                return {}
            usage = {key:sum(c[key] for c in counters if type(c.get(key)) is int)
                     for key in ("input_tokens","output_tokens","cached_input_tokens") if any(key in c for c in counters)}
            if "input_tokens" in usage and "output_tokens" in usage:
                usage["total_tokens"] = usage["input_tokens"]+usage["output_tokens"]
            return {("cached_tokens" if k=="cached_input_tokens" else k):v for k,v in usage.items()}
        if backend=="agy":
            raw = agy_result(path).get("usage") or {}
            names = {"input_tokens":"input_tokens","output_tokens":"output_tokens","total_tokens":"total_tokens",
                     "cache_read_tokens":"cached_tokens"}
            return {new:raw[k] for k,new in names.items() if type(raw.get(k)) is int}
        return {}
    except (ValueError,AttributeError,TypeError,OSError):
        return {}


class Execution:
    def __init__(self,home,job,folder):
        self.home = home
        self.run = job["run"]
        self.pending = {}
        if job.get("probe_execution") is not None:
            self.id = job["probe_execution"]
            return
        worker = job["worker"]
        now = time.time()
        with closing(connect(home)) as db:
            self.id = db.execute("""INSERT INTO executions(run,worker,backend,model,started,updated,activity,source_dir)
                VALUES(?,?,?,?,?,?,?,?)""",(job["run"],worker["id"],worker["backend"],worker["model"],now,now,
                "准备工作区",str(folder))).lastrowid

    def update(self,activity,**fields):
        self.pending.update(fields,activity=activity,updated=time.time())
        with closing(connect(self.home)) as db:
            if self.run is not None:
                db.execute("PRAGMA busy_timeout=150")
            try:
                self.flush(db)
            except sqlite3.OperationalError as exc:
                if self.run is None or not database_busy(exc):
                    raise

    def flush(self,db):
        fields = self.pending
        db.execute("UPDATE executions SET "+", ".join(k+"=?" for k in fields)+" WHERE id=?",
                   (*fields.values(),self.id))
        self.pending = {}


def daily_usage(db):
    midnight = time.mktime(time.localtime()[:3]+(0,0,0,0,0,-1))
    rows = db.execute("""SELECT worker,sum(called) calls,count(total_tokens) measured,sum(total_tokens) tokens,
        sum(input_tokens) inputs,sum(output_tokens) outputs,sum(cached_tokens) cached,sum(prompt_bytes) uploaded,sum(response_bytes) received
        FROM executions WHERE called>0 AND started>=? AND backend!='script' GROUP BY worker""",(midnight,))
    return {r["worker"]:dict(r) for r in rows}


def elapsed(seconds):
    s=max(0,int(seconds))
    hours,rest=divmod(s,3600)
    minutes,secs=divmod(rest,60)
    return f"{hours}:{minutes:02}:{secs:02}" if hours else f"{minutes:02}:{secs:02}"


def byte_size(n):
    if n is None:
        return "—"
    for unit in ("B","KiB","MiB","GiB"):
        if n<1024 or unit=="GiB":
            return f"{n:.0f} {unit}" if unit=="B" else f"{n:.1f} {unit}"
        n/=1024

"""Provider model choices and local, session-correlated model receipts."""
import json
import os
import re
from datetime import datetime,timedelta
from functools import lru_cache
from pathlib import Path

from .assignments import CHATGPT_API,worker_engine
from .openai_worker import DEFAULT_MODEL

LEVELS={"low":"低","medium":"中","high":"高","xhigh":"特高","max":"最高","ultra":"超高"}
AGY_LEVELS={
    "gemini-4-neon":("low","medium","high","xhigh"),
    "gemini-4-argon":("low","medium","high"),
    "gemini-4-hydrogen":("low","medium","high","xhigh"),
    "gemini-pro-orchestrator-neon":(), "gemini-pro-orchestrator-g1-pro":(),
    "gemini-3.8-flash":("low","medium","high"),
    "claude-opus-5-5":("low","medium","high"),"claude-sonnet-5-5":("low","medium","high"),
    "gpt-oss-120b":("medium",),
}


def codex_home():
    return Path(os.environ.get("CODEX_HOME",Path.home()/".codex"))


def api_codex_home(home):
    return Path(home).resolve()/"worker-profiles"/CHATGPT_API


def default_model_label(backend):
    return f"默认（{DEFAULT_MODEL}）" if backend==CHATGPT_API else "跟随客户端"


def catalog(backend):
    if backend not in ("codex","agy","kimi","script"):
        from .adapters import get
        adapter = get(backend)
        run = adapter["run"] if adapter else {"models":[],"efforts":[]}
        return {name:tuple(run["efforts"]) for name in run["models"]}
    if backend=="kimi":
        from .kimi import config
        return {name:() for name in config().get("models",{})}
    if backend=="agy":
        return AGY_LEVELS
    try:
        data=json.loads((codex_home()/"models_cache.json").read_text("utf-8"))
        return {m["slug"]:tuple(v["effort"] for v in m["supported_reasoning_levels"])
                for m in data["models"] if m.get("visibility")=="list"}
    except (OSError,KeyError,ValueError,TypeError):
        return {}


def agy_variant(model):
    base,_,level=model.rpartition("-")
    return (base,level) if level in LEVELS else (model,"")


def model_args(worker):
    backend,model=worker["backend"],worker["model"]
    if backend==CHATGPT_API:
        model = model or DEFAULT_MODEL
        backend = worker_engine(backend)
    if backend not in ("codex","agy","kimi","script"):
        return []  # adapter tools build their own model and effort flags
    effort=worker.get("effort","")
    if backend=="kimi":
        if effort:
            raise ValueError("Kimi 的思考模式跟随客户端设置")
        return ["--model",model] if model else []
    if effort and effort not in (tuple(LEVELS) if backend=="codex" else tuple(LEVELS)[:-1]):
        raise ValueError("此客户端不支持思考强度 "+effort)
    if backend=="agy" and model and effort:
        base,variant=agy_variant(model)
        if base in AGY_LEVELS and AGY_LEVELS[base]:
            if effort not in AGY_LEVELS[base]:
                raise ValueError(f"{base} 不提供 {effort} 档位")
            model=base+"-"+effort
        elif variant:
            model=base+"-"+effort
    args=["--model",model] if model else []
    if effort:
        args+=["-c",f'model_reasoning_effort="{effort}"'] if backend=="codex" else ["--effort",effort]
    return args


def read_receipt(backend,directory,started):
    """Read only the provider session identified in this execution's first event."""
    folder=Path(directory)
    if backend=="kimi":
        from .kimi import session_usage
        fields,effort = session_usage(folder)
        return fields.get("model",""),effort
    try:
        with (folder/"output.log").open(encoding="utf-8-sig") as log:
            event=json.loads(log.readline(131072))
            if backend==CHATGPT_API and event.get("type")!="thread.started":
                for line in log:
                    event = json.loads(line)
                return (event["model"],"") if isinstance(event.get("model"),str) else ("","")
        engine = worker_engine(backend)
        if engine not in ("codex","agy"):
            from .adapters import get
            adapter = get(backend)
            if adapter and adapter["text_only"] and isinstance(event.get("model"),str):
                return event["model"],""
            return "",""
        identity=event.get("thread_id" if engine=="codex" else "conversation_id","")
        if not re.fullmatch(r"[a-fA-F0-9-]{36}",identity):
            return "",""
        if engine=="codex":
            profile = api_codex_home(folder.parent.parent) if backend==CHATGPT_API else codex_home()
            for delta in (0,-1,1):
                date=(datetime.fromtimestamp(started)+timedelta(days=delta)).strftime("%Y/%m/%d")
                for path in (profile/"sessions"/date).glob("*"+identity+".jsonl"):
                    with path.open(encoding="utf-8") as stream:
                        for line in stream:
                            if '"turn_context"' in line[:120]:
                                ctx=json.loads(line).get("payload",{})
                                return ctx.get("model",""),ctx.get("effort","")
        elif backend=="agy":
            candidates=[folder/"provider.log"]
            parent=Path.home()/".gemini/antigravity-cli/log"
            day=datetime.fromtimestamp(started).strftime("%Y%m%d")
            for path in sorted(parent.glob(f"cli-{day}_*.log"),reverse=True):
                when=datetime.strptime(path.stem,"cli-%Y%m%d_%H%M%S").timestamp()
                if abs(when-started)<300:
                    candidates.append(path)
            for path in candidates:
                if not path.is_file():
                    continue
                with path.open(encoding="utf-8",errors="replace") as stream:
                    text=stream.read(512000)
                if path!=folder/"provider.log" and identity not in text:
                    continue
                labels=re.findall(r'Propagating selected model override to backend: label="([^"]+)"',text)
                if labels:
                    match=re.fullmatch(r"(.+?) \((Low|Medium|High|XHigh|Max)\)",labels[-1],re.I)
                    return (match[1],match[2].lower()) if match else (labels[-1],"")
    except (OSError,ValueError,TypeError,AttributeError):
        pass
    return "",""


@lru_cache(maxsize=128)
def finished_receipt(backend,directory,started):
    return read_receipt(backend,directory,started)


def latest_receipt(db,worker):
    rows=db.execute("""SELECT backend,source_dir,started,finished FROM executions WHERE worker=? AND called>0
        ORDER BY id DESC LIMIT 4""",(worker,))
    for row in rows:
        read=finished_receipt if row["finished"] else read_receipt
        model,effort=read(row["backend"],row["source_dir"],row["started"])
        if model:
            return model,effort
    return "",""

"""工人适配器：把任何一款 AI 智能体命令行接成工人，不用改程序。

一个适配器是一份 YAML 文件，说明四件事：去哪找程序、怎么启动并交代任务、怎么读回结论与用量、怎么登录和换账号。
- 随程序提供的适配器在 game_loop_studio/worker_adapters/；
- 本机导入或自己写的放在 <数据目录>/adapters/，同 id 时覆盖随程序的版本。
Codex、Antigravity、Kimi Code 和本地脚本是内置后端（有专门处理：会话续接、看图、额度面板等），也出现在同一份清单里。

启动参数里可以使用的占位符：
  {prompt}        完整提示词（只在 prompt: arg 时使用；Windows 命令行有长度上限，长提示词请用 stdin 或 file）
  {prompt_file}   写好提示词的文件路径          {prompt_ref}  一句「请阅读 <prompt_file> 并完成」的短指令
  {schema_file}   回件 JSON Schema 文件路径     {schema_text} 回件 JSON Schema 文本
  {result_file}   请工人写回件 JSON 的文件路径   {run_dir}     本次运行目录     {cwd}  工作区目录
  {model} {effort} 工人设置里的模型与思考强度（为空时整段参数不加）     {dir}  需要额外开放的目录"""
import json
import os
import re
import shutil
import subprocess
import time
from glob import glob
from pathlib import Path

import yaml

BUILTIN = ("script","codex","agy","kimi")
PACKAGED = Path(__file__).with_name("worker_adapters")
ID = re.compile(r"^[a-z][a-z0-9_-]{1,31}$")
PROMPT_MODES = ("stdin","arg","file")
FORMATS = ("json","stream-json","text","file")
STATUS_NAMES = {"verified":"已在本机验证","documented":"按官方文档编写，首次使用请测试连接",
                "community":"社区工具，参数可能随版本变化，首次使用请测试连接"}
_cache = {}


class AdapterError(ValueError):
    pass


def user_dir(home):
    return Path(home)/"adapters"


def _list(value):
    if value in (None,""):
        return []
    return [str(v) for v in value] if isinstance(value,list) else [str(value)]


def validate(data, source="适配器"):
    """Check an adapter definition and fill defaults. Raises AdapterError with every problem in plain words."""
    problems = []
    if not isinstance(data,dict):
        raise AdapterError(f"{source}：内容应是一个对象（id、name、run、output …）")
    aid = str(data.get("id","")).strip()
    if not ID.fullmatch(aid):
        problems.append("id 必须是 2–32 位小写字母、数字、- 或 _，并以字母开头")
    elif aid in BUILTIN:
        problems.append(f"id「{aid}」是内置后端，请换一个")
    if not str(data.get("name","")).strip():
        problems.append("缺少 name（界面上显示的名称）")
    detect = data.get("detect") or {}
    if not isinstance(detect,dict):
        detect = {}
    script = str(detect.get("bundled_script") or "")
    if script and not re.fullmatch(r"[a-z][a-z0-9_]*\.py",script):
        problems.append("detect.bundled_script 必须是随程序提供的 Python 文件名")
    if not (script or _list(detect.get("commands")) or _list(detect.get("paths"))):
        problems.append("detect 至少写一项 commands、paths 或 bundled_script")
    run = data.get("run") or {}
    if not isinstance(run,dict):
        problems.append("run 应是对象")
        run = {}
    if run.get("prompt","stdin") not in PROMPT_MODES:
        problems.append("run.prompt 只能是 stdin、arg 或 file")
    if not isinstance(run.get("args",[]),list):
        problems.append("run.args 应是参数列表，例如 [\"-p\", \"--output-format\", \"json\"]")
    output = data.get("output") or {}
    if not isinstance(output,dict) or output.get("format","text") not in FORMATS:
        problems.append("output.format 只能是 json、stream-json、text 或 file")
    accounts = data.get("accounts") or {}
    if not isinstance(accounts,dict):
        problems.append("accounts 应是对象")
        accounts = {}
    for kind in _list(accounts.get("kinds")):
        if kind not in ("oauth","api_key"):
            problems.append("accounts.kinds 只能包含 oauth 和 api_key")
    if "api_key" in _list(accounts.get("kinds")) and not accounts.get("api_key_env"):
        problems.append("支持 api_key 时需要写 accounts.api_key_env（例如 ANTHROPIC_API_KEY）")
    if accounts.get("required") and not _list(accounts.get("kinds")):
        problems.append("要求绑定账号时需要写 accounts.kinds")
    if "oauth" in _list(accounts.get("kinds")) and not accounts.get("home_var") and not accounts.get("login"):
        problems.append("支持 oauth 时至少写 accounts.home_var（账号文件夹的环境变量）或 accounts.login（登录命令）")
    for key in ("auth","quota"):
        for pattern in _list((data.get("errors") or {}).get(key)):
            try:
                re.compile(pattern)
            except re.error as exc:
                problems.append(f"errors.{key} 里的正则「{pattern}」无效：{exc}")
    if problems:
        raise AdapterError(f"{source} 有 {len(problems)} 处需要修改：\n· "+"\n· ".join(problems))
    status = data.get("status","documented")
    return {
        "id":aid,"name":str(data["name"]).strip(),"vendor":str(data.get("vendor","")),
        "about":str(data.get("about","")).strip(),"homepage":str(data.get("homepage","")),
        "install":str(data.get("install","")).strip(),"status":status if status in STATUS_NAMES else "documented",
        "checked":str(data.get("checked","")),"default_tags":_list(data.get("default_tags")) or ["produce"],
        "opt_in":bool(data.get("opt_in",False)),"text_only":bool(data.get("text_only",False)),
        "detect":{"commands":_list(detect.get("commands")),"paths":_list(detect.get("paths")),"bundled_script":script,
                  "exclude":[e.lower() for e in _list(detect.get("exclude"))]},
        "run":{"args":_list(run.get("args")),"prompt":run.get("prompt","stdin"),
               "model":_list(run.get("model")),"effort":_list(run.get("effort")),"efforts":_list(run.get("efforts")),
               "models":_list(run.get("models")),"read_only":_list(run.get("read_only")),
               "writable":_list(run.get("writable")),"unattended":_list(run.get("unattended")),
               "add_dir":_list(run.get("add_dir")),"env":{str(k):str(v) for k,v in (run.get("env") or {}).items()}},
        "output":{"format":output.get("format","text"),"verdict":_list(output.get("verdict")) or ["result","response"],
                  "usage":{k:str(v) for k,v in (output.get("usage") or {}).items()},
                  "error":_list(output.get("error")),"error_text":_list(output.get("error_text"))},
        "accounts":{"kinds":_list(accounts.get("kinds")),"required":bool(accounts.get("required",False)),
                    "home_var":str(accounts.get("home_var","")),
                    "api_key_env":str(accounts.get("api_key_env","")),"login":_list(accounts.get("login")),
                    "login_steps":_list(accounts.get("login_steps")),"status":_list(accounts.get("status")),
                    "status_ok":str(accounts.get("status_ok","")),"system":str(accounts.get("system","")).strip(),
                    "oauth":str(accounts.get("oauth","")).strip(),"api_key":str(accounts.get("api_key","")).strip()},
        "errors":{"auth":_list((data.get("errors") or {}).get("auth")),"quota":_list((data.get("errors") or {}).get("quota"))},
    }


def _read(path):
    return yaml.safe_load(Path(path).read_text("utf-8-sig"))


def load(home=None, *, refresh=False):
    """{id: adapter} from the packaged folder, then the data folder (which wins). Broken files are reported, not fatal."""
    key = str(Path(home).resolve()) if home else ""
    if not refresh and key in _cache:
        return _cache[key][0]
    found,broken = {},[]
    folders = [(PACKAGED,"随程序提供")]+([(user_dir(home),"本机导入")] if home else [])
    for folder,origin in folders:
        for path in sorted(Path(folder).glob("*.y*ml")) if Path(folder).is_dir() else []:
            try:
                adapter = validate(_read(path),path.name)
            except (AdapterError,OSError,yaml.YAMLError) as exc:
                broken.append((path,str(exc)))
                continue
            adapter.update(source=str(path),origin=origin)
            found[adapter["id"]] = adapter
    _cache[key] = (found,broken)
    from .assignments import BACKENDS,OPT_IN_BACKENDS
    for aid,adapter in found.items():
        BACKENDS[aid] = adapter["name"]
        if adapter["opt_in"]:
            OPT_IN_BACKENDS.add(aid)
    return found


def problems(home=None):
    load(home)
    return _cache.get(str(Path(home).resolve()) if home else "",({},[]))[1]


def current_home():
    """The data folder of the running workbench or daemon, for code paths that only know a backend id."""
    return os.environ.get("GLS_ACTIVE_HOME") or None


def get(backend, home=None):
    if backend in BUILTIN:
        return None
    adapters = load(home or current_home())
    if backend not in adapters and (home or current_home()):
        adapters = load(None)
    return adapters.get(backend)


def is_adapter(backend, home=None):
    return get(backend,home) is not None


# ---------- finding the program ----------

def npm_target(shim):
    """The real program behind an npm .cmd shim: a native exe, or node + a script."""
    try:
        text = Path(shim).read_text("utf-8",errors="replace")
    except OSError:
        return None
    base = Path(shim).parent
    for match in re.finditer(r'"%dp0%\\([^"]+?\.(?:exe|js|cjs|mjs))"',text,re.I):
        target = (base/match.group(1)).resolve()
        if not target.is_file():
            continue
        if target.suffix.lower()==".exe":
            return [str(target)]
        node = base/"node.exe"
        node = str(node) if node.is_file() else shutil.which("node.exe") or shutil.which("node")
        if node:
            return [node,str(target)]
    return None


def prefix(adapter, override=""):
    """argv prefix that starts the program, or None when it is not installed."""
    found = _prefix(adapter,override)
    if found and not override and any(e in found[-1].lower() for e in adapter["detect"]["exclude"]):
        return None
    return found


def _prefix(adapter, override=""):
    if script := adapter["detect"].get("bundled_script"):
        from .launcher import console_python
        path = Path(__file__).with_name(script)
        return [console_python(),"-I","-X","utf8",str(path)] if path.is_file() else None
    if override:
        path = Path(override)
        if path.suffix.lower() in (".cmd",".bat"):
            return npm_target(path)
        return [str(path.resolve())] if path.is_file() else None
    for pattern in adapter["detect"]["paths"]:
        for path in sorted(glob(os.path.expandvars(os.path.expanduser(pattern)))):
            if Path(path).is_file():
                return npm_target(path) if Path(path).suffix.lower() in (".cmd",".bat") else [str(Path(path).resolve())]
    for name in adapter["detect"]["commands"]:
        native = shutil.which(name+".exe") if os.name=="nt" else shutil.which(name)
        if native and not any(e in native.lower() for e in adapter["detect"]["exclude"]):
            return [native]
        if os.name=="nt":
            shim = shutil.which(name+".cmd")
            if shim and (target:=npm_target(shim)):
                return target
    return None


def executable(adapter, override=""):
    found = prefix(adapter,override)
    return found[-1] if found else None


# ---------- running ----------

def stage_problem(adapter, stage, *, response_only=False):
    """Whether a response-only tool can take this stage."""
    if adapter and adapter["text_only"]:
        from .workflow import is_review
        if (stage.get("sandbox_mode")!="read-only" or "produce" in stage.get("required_capabilities",[])
                or stage.get("prepare_script")
                or stage.get("changed_outputs") or stage.get("unattended_tools")
                or (not response_only and not is_review(stage))):
            return "只支持任务书规划和基于工单文字的只读复核"
    return ""

def _fill(parts, values):
    out = []
    for part in parts:
        try:
            out.append(part.format(**values))
        except (KeyError,IndexError,ValueError) as exc:
            raise AdapterError(f"启动参数「{part}」里有未知的占位符：{exc}") from exc
    return out


def build(adapter, worker, stage, prompt, folder, cwd, context, schema, *, program=None, write_result=True):
    """(argv, stdin text) for one stage run."""
    run = adapter["run"]
    folder = Path(folder)
    found = program or prefix(adapter,worker["executable"])
    if not found:
        raise ValueError(f"找不到 {adapter['name']} 的程序。{adapter['install'] or '请先安装，或在工人设置中填写可执行文件路径'}")
    result_file = folder/"result.json"
    if write_result and not adapter["text_only"]:
        prompt += f"\n\n完成后，把回件 JSON 原样写入文件 {result_file}，并在最后的回复里只输出同一份 JSON。"
    prompt_file = folder/"prompt.md"
    prompt_file.write_text(prompt,"utf-8")
    values = {"prompt":prompt,"prompt_file":str(prompt_file),
              "prompt_ref":f"请完整阅读 {prompt_file} 中的任务说明并照做，最后只输出要求的 JSON 回件。",
              "schema_file":str(schema),"schema_text":json.dumps(json.loads(Path(schema).read_text("utf-8")),ensure_ascii=False),
              "result_file":str(result_file),"run_dir":str(folder),"cwd":str(cwd),
              "model":worker["model"] or "","effort":worker["effort"] or ""}
    args = _fill(run["args"],values)
    if worker["model"] and run["model"]:
        args += _fill(run["model"],values)
    if worker["effort"]:
        if not run["effort"]:
            raise ValueError(f"{adapter['name']} 的适配器没有声明思考强度参数，请在工人设置里把思考强度设为「跟随客户端」")
        if run["efforts"] and worker["effort"] not in run["efforts"]:
            raise ValueError(f"{adapter['name']} 支持的思考强度：{'、'.join(run['efforts'])}")
        args += _fill(run["effort"],values)
    if stage.get("sandbox_mode")=="read-only":
        args += _fill(run["read_only"],values)
    elif stage.get("unattended_tools") and run["unattended"]:
        args += _fill(run["unattended"],values)
    else:
        args += _fill(run["writable"],values)
    if run["add_dir"]:
        delivery = (context.get("metadata") or {}).get("delivery") if isinstance(context.get("metadata"),dict) else None
        for directory in dict.fromkeys(filter(None,[str(folder),delivery])):
            if directory!=str(cwd):
                args += _fill(run["add_dir"],{**values,"dir":directory})
    stdin = None
    if run["prompt"]=="stdin":
        stdin = prompt
    elif run["prompt"]=="arg" and "{prompt}" not in " ".join(run["args"]):
        args.append(prompt)
    elif run["prompt"]=="file" and not any("{prompt_file}" in a or "{prompt_ref}" in a for a in run["args"]):
        args.append(values["prompt_ref"])
    return found+args,stdin


def environment(adapter):
    return dict(adapter["run"]["env"])


def _dig(obj, path):
    for part in path.split("."):
        if isinstance(obj,dict) and part in obj:
            obj = obj[part]
        else:
            return None
    return obj


def _events(text):
    for line in text.splitlines():
        line = line.strip()
        if line.startswith("{"):
            try:
                yield json.loads(line)
            except ValueError:
                continue


def find_verdict(text):
    """The last JSON object in free text that carries a verdict (handles ``` fences and chatter around it)."""
    if isinstance(text,dict):
        return text if "verdict" in text else None
    if not isinstance(text,str):
        return None
    decoder = json.JSONDecoder()
    best = None
    for match in re.finditer(r"\{",text):
        try:
            obj,_ = decoder.raw_decode(text[match.start():])
        except ValueError:
            continue
        if isinstance(obj,dict) and "verdict" in obj:
            best = obj
    return best


def final_message(adapter, text):
    """The program's final answer object: the json document, or the last stream-json event that has an answer."""
    fmt = adapter["output"]["format"]
    if fmt=="json":
        stripped = text.strip()
        try:
            return json.loads(stripped)
        except ValueError:
            events = list(_events(stripped))
            return events[-1] if events else stripped
    if fmt=="stream-json":
        events = list(_events(text))
        for event in reversed(events):
            if any(_dig(event,p) is not None for p in adapter["output"]["verdict"]):
                return event
        return events[-1] if events else text
    return text


def parse(adapter, log, result_file, *, accept_file=True):
    """Read the verdict. Prefers the result file the worker was asked to write, then the program's output."""
    result_file = Path(result_file)
    if accept_file and result_file.is_file():
        try:
            data = json.loads(result_file.read_text("utf-8-sig"))
            if isinstance(data,dict) and "verdict" in data:
                return data
        except ValueError:
            pass
    text = Path(log).read_text("utf-8-sig",errors="replace") if Path(log).is_file() else ""
    message = final_message(adapter,text)
    if isinstance(message,dict):
        for path in adapter["output"]["error"]:
            if _dig(message,path) is True:
                detail = next((str(_dig(message,p)) for p in adapter["output"]["error_text"]+adapter["output"]["verdict"]
                               if _dig(message,p)),"程序报告了错误")
                raise RuntimeError(detail)
        for path in adapter["output"]["verdict"]:
            found = find_verdict(_dig(message,path))
            if found:
                return found
    found = find_verdict(message if isinstance(message,(dict,str)) else text) or find_verdict(text)
    if found:
        return found
    tail = text.strip()[-400:]
    raise ValueError(f"{adapter['name']} 已结束，但没有返回带 verdict 的 JSON 回件。"
                     +(f"最后的输出：{tail}" if tail else "它没有任何输出，请检查登录与权限设置。"))


def usage(adapter, log):
    paths = adapter["output"]["usage"]
    if not paths or not Path(log).is_file():
        return {}
    message = final_message(adapter,Path(log).read_text("utf-8-sig",errors="replace"))
    out = {}
    for key in ("input_tokens","output_tokens","cached_tokens","total_tokens"):
        value = _dig(message,paths[key]) if key in paths and isinstance(message,dict) else None
        if isinstance(value,int):
            out[key] = value
    if "total_tokens" not in out and "input_tokens" in out and "output_tokens" in out:
        out["total_tokens"] = out["input_tokens"]+out["output_tokens"]
    return out


def classify_failure(adapter, detail):
    for pattern in adapter["errors"]["quota"]:
        if re.search(pattern,detail,re.I|re.M):
            return "RATE_LIMITED"
    for pattern in adapter["errors"]["auth"]:
        if re.search(pattern,detail,re.I|re.M):
            return "AUTH_ERROR"
    return None


# ---------- importing ----------

def import_files(home, paths):
    """Copy adapter files (.yaml/.yml, or .zip holding them) into the data folder after checking each one."""
    import zipfile
    target = user_dir(home)
    target.mkdir(parents=True,exist_ok=True)
    added,errors = [],[]
    def take(name, text):
        try:
            adapter = validate(yaml.safe_load(text),name)
        except (AdapterError,yaml.YAMLError) as exc:
            errors.append(str(exc))
            return
        (target/f"{adapter['id']}.yaml").write_text(text,"utf-8")
        added.append(adapter["name"])
    for path in map(Path,paths):
        if path.suffix.lower()==".zip":
            with zipfile.ZipFile(path) as archive:
                for entry in archive.namelist():
                    if entry.lower().endswith((".yaml",".yml")) and not entry.startswith("__MACOSX"):
                        take(f"{path.name}/{entry}",archive.read(entry).decode("utf-8-sig"))
        else:
            take(path.name,path.read_text("utf-8-sig"))
    load(home,refresh=True)
    return added,errors


def probe_version(adapter, override="", timeout=20):
    found = prefix(adapter,override)
    if not found:
        return None
    try:
        result = subprocess.run(found+["--version"],capture_output=True,text=True,encoding="utf-8",errors="replace",
                                timeout=timeout,stdin=subprocess.DEVNULL,creationflags=getattr(subprocess,"CREATE_NO_WINDOW",0))
    except (OSError,subprocess.SubprocessError):
        return None
    text = (result.stdout or result.stderr).strip().splitlines()
    return text[0][:80] if text else None


def describe(adapter):
    return STATUS_NAMES[adapter["status"]]+(f"（核对版本 {adapter['checked']}）" if adapter["checked"] else "")


def stamp():
    return time.strftime("%Y-%m-%d")

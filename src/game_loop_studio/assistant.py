"""全局助手：工作台的兜底 AI。

模型工人只在流程里干活；全局助手站在工作台之外，能读整个工作台——数据目录、数据库、流程包、运行记录、日志，
以及程序本身的源码，核实卡点、工作台的自动恢复进度，以及真正需要用户裁定的事项。

接入方式（设置 → 应用 → 全局助手）：
- 命令行：Codex、Claude Code 等已登录的工具，自己读文件，以只读模式运行；
- API：任意 OpenAI 兼容服务（DeepSeek、Kimi、通义千问、OpenAI、OpenRouter……）或 Anthropic，工作台提供只读工具：
  列目录、读文件、搜索、查询数据库、读使用指南。"""
import fnmatch
import json
import re
import sqlite3
import subprocess
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path

from .store import daemon_online as online, get_setting as setting, set_setting, transaction

PROGRAM = Path(__file__).resolve().parent
NAME = "Loop 助手"
PROVIDERS = {
    "auto":"自动（用已登录的命令行工具）",
    "codex":"Codex 命令行",
    "claude":"Claude Code 命令行",
    "openai":"API · OpenAI 兼容（DeepSeek、Kimi、通义千问、OpenAI、OpenRouter…）",
    "anthropic":"API · Anthropic（Claude）",
}
DEFAULT_MODELS = {"openai":"gpt-4.1-mini","anthropic":"claude-sonnet-5-5"}
DEFAULT_BASE = {"openai":"https://api.openai.com/v1","anthropic":"https://api.anthropic.com"}
MAX_TOOL_ROUNDS = 14
READ_LIMIT = 60_000
HISTORY_TURNS = 8
NO_WINDOW = getattr(subprocess,"CREATE_NO_WINDOW",0)

SYSTEM = f"""你是 {NAME}，Game Loop Studio（游戏开发 AI 工作台）的全局助手。

工作台里有两层 AI：
- 模型工人：Codex、Kimi、Antigravity 等，只在任务组的流程里干活（制作、复核、返修），按阶段提示词交付；
- 你：站在工作台之外的全局助手，能审阅整个工作台——数据目录、数据库 studio.db、流程包（packs/<流程 id>/workflow.yaml 与 prompts）、
  运行记录（runs/<编号>/）、日志（daemon.log、gui.log），以及程序源码——帮用户弄清楚出了什么问题、怎么解决。

做法：
1. 先看「工作台现状」快照，再按需读文件、查数据库、读使用指南核实，不要凭空猜。
2. 用中文报告当前状态和原因。遇到批量待决定，先查共同前置的实物、当前阶段交付回执，以及 events 中的 PACK、ENVIRONMENT、LAUNCH、AUTO、DISPATCH 事件。已排队、换人或返修的事项要给出实际进度。
3. 你的诊断工具是只读的。内置包的已知升级由调度启动时自动应用。遇到内置脚本、阶段选件或工人运行环境故障，给出受影响的流程、运行编号和证据，注明修复是否已经生效。禁止把改内置脚本、手工写库或按人工判断通过列为排障步骤。用户确需裁定范围、取舍或授权时，说明这一项决定及其影响；用户主动询问操作方式时再给界面路径。
4. 引用证据时写出文件路径或数据库表名。不知道就说不知道，并说明还需要什么信息。
5. 不要读取或修改玩家真实存档；不要输出 API Key 等密钥。
"""


# ---------------- settings ----------------

def config(db):
    from .accounts import unprotect
    stored = setting(db,"assistant_key")
    try:
        key = unprotect(stored) if stored else ""
    except ValueError:
        key = ""
    provider = setting(db,"assistant_provider","auto")
    return {"provider":provider if provider in PROVIDERS else "auto","model":setting(db,"assistant_model"),
            "base_url":setting(db,"assistant_base_url"),"api_key":key}


def save_config(db, provider, model="", base_url="", api_key=None):
    from .accounts import protect
    if provider not in PROVIDERS:
        raise ValueError("请选择接入方式")
    with transaction(db):
        set_setting(db,"assistant_provider",provider)
        set_setting(db,"assistant_model",(model or "").strip())
        set_setting(db,"assistant_base_url",(base_url or "").strip().rstrip("/"))
        if api_key is not None:
            set_setting(db,"assistant_key",protect(api_key.strip()) if api_key.strip() else "")


def cli_prefix(backend):
    if backend=="codex":
        from .runner import launch_prefix
        try:
            prefix = launch_prefix("codex")
        except (OSError,ValueError):
            return None
        return prefix or None
    from . import adapters
    adapter = adapters.get(backend)
    return adapters.prefix(adapter) if adapter else None


def resolve(cfg, db=None):
    """The provider that will actually answer, or (None, reason). Auto prefers a tool an enabled worker already uses."""
    provider = cfg["provider"]
    if provider in ("openai","anthropic"):
        if not cfg["api_key"]:
            return None,"还没有填写 API Key：设置 → 应用 → 全局助手"
        return provider,""
    candidates = [provider] if provider in ("codex","claude") else ["codex","claude"]
    if provider=="auto" and db is not None:
        used = {r[0] for r in db.execute("SELECT backend FROM workers WHERE role!='DISABLED' AND auth_error=0")}
        candidates.sort(key=lambda name:name not in used)
    for name in candidates:
        if cli_prefix(name):
            return name,""
    return None,("没有找到可用的命令行工具（Codex 或 Claude Code）。请安装并登录其中一个，"
                 "或在 设置 → 应用 → 全局助手 改用 API 接入")


def describe(db):
    cfg = config(db)
    provider,problem = resolve(cfg,db)
    if not provider:
        return problem
    model = cfg["model"] or DEFAULT_MODELS.get(provider,"默认模型")
    return f"{PROVIDERS[provider].split('（')[0]} · {model}"


# ---------------- what the assistant sees ----------------

def tail(path, lines=40):
    try:
        text = Path(path).read_text("utf-8",errors="replace")
    except OSError:
        return ""
    return "\n".join(text.splitlines()[-lines:])


def snapshot(db, home, pid=None, focus=""):
    """A plain-text picture of the workbench right now, so the first answer starts from facts."""
    from . import flows,group_policy,projects,store
    from .assignments import availability,routed_only
    from .diagnosis import DECISION_REASONS,open_decisions
    from .scheduler import project_queue,worker_roster
    home = Path(home)
    out = [f"# 工作台现状（{time.strftime('%Y-%m-%d %H:%M')}）",
           f"- 数据目录：{home.resolve()}",f"- 程序源码：{PROGRAM}",
           f"- 后台调度：{'在线' if online(db) else '未运行'}"]
    groups = db.execute("SELECT id,name,paused,delivery_mode FROM projects ORDER BY id").fetchall()
    out.append("\n## 任务组")
    for g in groups:
        counts = dict(db.execute("SELECT status,count(*) FROM work_items WHERE project=? GROUP BY status",(g["id"],)).fetchall())
        out.append(f"- #{g['id']} {g['name']}　{projects.group_state(db,g['id'])['label']}　{'已暂停' if g['paused'] else '派单中'}　交付方式 {g['delivery_mode'] or '未设定'}　"
                   + "，".join(f"{k} {v}" for k,v in counts.items()))
    if pid:
        flow = flows.project_flow(db,pid)
        policy = group_policy.settings(db,pid)
        out.append(f"\n## 当前任务组 #{pid}")
        out.append(f"- 流程文件：{db.execute('SELECT path FROM projects WHERE id=?',(pid,)).fetchone()[0]}")
        if policy["standard"]:
            out.append("- 完成标准："+policy["standard"])
        out += ["- 本组规则："+r["text"] for r in policy["rules"]]
        if flow.get("workspaces"):
            out.append("- 工作区："+json.dumps(flow["workspaces"],ensure_ascii=False))
        out.append("- 阶段：")
        for s in flow["stages"]:
            out.append(f"  - {s['id']}「{s.get('name')}」{s['kind']} 能力{s.get('required_capabilities',[])} → {s.get('transitions',{})}")
        items = db.execute("SELECT * FROM work_items WHERE project=? ORDER BY priority,id",(pid,)).fetchall()
        queue = project_queue(db,pid,flow,items)
        reasons = {}
        for position,stage,worker,reason in queue.values():
            if not worker and reason:
                reasons[reason] = reasons.get(reason,0)+1
        if reasons:
            out.append("- 排队原因（项数）：")
            out += [f"  - {n} 项：{r}" for r,n in sorted(reasons.items(),key=lambda kv:-kv[1])[:8]]
        decisions = open_decisions(db,pid)
        if decisions:
            out.append("- 待你决定：")
            out += [f"  - {d['external_id']} {d['title']}｜{DECISION_REASONS.get(d['reason'],d['reason'])}｜"
                    f"{' '.join(str(d['latest_summary'] or d['question']).split())[:200]}" for d in decisions[:12]]
    out.append("\n## 工人")
    now = time.time()
    for w in worker_roster(db):
        state = availability(w,now) or "可派单"
        out.append(f"- {w['name']}（{w['backend']}）角色 {w['role']}，能力 {w['tags']}，{state}"
                   + ("，只接流程指定的阶段" if routed_only(w) else "") + (f"，最近错误：{w['error'][-160:]}" if w["error"] else ""))
    events = db.execute("SELECT ts,project,kind,message FROM events ORDER BY id DESC LIMIT 30").fetchall()
    out.append("\n## 最近事件（新→旧）")
    out += [f"- {time.strftime('%m-%d %H:%M',time.localtime(e['ts']))} #{e['project'] or '-'} {e['kind']} {e['message'][:200]}" for e in events]
    for name in ("daemon.log","gui.log"):
        text = tail(home/name,25)
        if text.strip():
            out += [f"\n## {name} 末尾","```",text,"```"]
    if focus:
        out += ["\n## 用户正在看的内容",focus[:6000]]
    return "\n".join(out)


# ---------------- read-only tools (API mode) ----------------

def roots(db, home):
    from .flows import project_flow
    found = [Path(home).resolve(),PROGRAM]
    for row in db.execute("SELECT id FROM projects"):
        try:
            for spec in (project_flow(db,row["id"]).get("workspaces") or {}).values():
                if spec.get("path"):
                    found.append(Path(spec["path"]).resolve())
        except (OSError,ValueError,KeyError):
            continue
    return list(dict.fromkeys(found))


def inside(path, allowed):
    target = Path(path).resolve()
    if not any(target==r or target.is_relative_to(r) for r in allowed):
        raise ValueError("只能读取数据目录、程序目录和流程声明的工作区："+"、".join(str(r) for r in allowed))
    if re.search(r"(?i)(save|存档)[^\\/]*\.(sav|dat|json)$",target.name) and "runs" not in target.parts:
        raise ValueError("不读取玩家存档")
    return target


TOOLS = [
    {"name":"list_dir","description":"列出目录内容（文件大小、修改时间）。",
     "parameters":{"type":"object","properties":{"path":{"type":"string"}},"required":["path"]}},
    {"name":"read_file","description":"读取文本文件的一段（按行）。大文件请分段读取。",
     "parameters":{"type":"object","properties":{"path":{"type":"string"},"start_line":{"type":"integer"},
                                                 "max_lines":{"type":"integer"}},"required":["path"]}},
    {"name":"search","description":"在目录下搜索包含正则表达式的文本行，返回文件:行号:内容。",
     "parameters":{"type":"object","properties":{"pattern":{"type":"string"},"path":{"type":"string"},
                                                 "glob":{"type":"string","description":"例如 *.py 或 *.yaml"}},
                   "required":["pattern","path"]}},
    {"name":"query_db","description":"在 studio.db 上执行只读 SQL（SELECT/WITH/PRAGMA），最多返回 200 行。"
     "主要表：projects 任务组、work_items 工作项、stage_runs 运行、decisions 决定、workers 工人、events 事件、briefs 任务书、group_rules 本组规则。",
     "parameters":{"type":"object","properties":{"sql":{"type":"string"}},"required":["sql"]}},
    {"name":"read_guide","description":"读取使用指南的一个主题；不带 topic 时列出全部主题。",
     "parameters":{"type":"object","properties":{"topic":{"type":"string"}}}},
]


def run_tool(name, args, db_path, allowed):
    try:
        if name=="list_dir":
            target = inside(args.get("path") or allowed[0],allowed)
            entries = sorted(target.iterdir(),key=lambda p:(p.is_file(),p.name.lower()))[:300]
            return "\n".join(f"{'文件' if p.is_file() else '目录'}\t{p.name}\t"
                             f"{p.stat().st_size if p.is_file() else ''}\t{time.strftime('%m-%d %H:%M',time.localtime(p.stat().st_mtime))}"
                             for p in entries) or "（空目录）"
        if name=="read_file":
            target = inside(args["path"],allowed)
            start = max(1,int(args.get("start_line") or 1))
            count = min(800,max(1,int(args.get("max_lines") or 300)))
            lines = target.read_text("utf-8",errors="replace").splitlines()
            chunk = lines[start-1:start-1+count]
            text = "\n".join(f"{start+n}\t{line}" for n,line in enumerate(chunk))
            more = f"\n……共 {len(lines)} 行，继续读请从第 {start+count} 行开始" if start-1+count<len(lines) else ""
            return text[:READ_LIMIT]+more
        if name=="search":
            target = inside(args["path"],allowed)
            pattern = re.compile(args["pattern"],re.I)
            glob = args.get("glob") or "*"
            hits,scanned = [],0
            files = [target] if target.is_file() else (p for p in target.rglob("*") if p.is_file())
            for path in files:
                if scanned>3000 or len(hits)>=120:
                    break
                if not fnmatch.fnmatch(path.name,glob) or path.stat().st_size>2_000_000 or "__pycache__" in path.parts:
                    continue
                scanned += 1
                try:
                    for n,line in enumerate(path.read_text("utf-8",errors="ignore").splitlines(),1):
                        if pattern.search(line):
                            hits.append(f"{path}:{n}:{line.strip()[:240]}")
                            if len(hits)>=120:
                                break
                except OSError:
                    continue
            return "\n".join(hits) or "没有找到"
        if name=="query_db":
            sql = args["sql"].strip().rstrip(";")
            if not re.match(r"(?is)^(select|with|pragma\s+table_info)\b",sql) or ";" in sql:
                raise ValueError("只能执行单条 SELECT / WITH / PRAGMA table_info 查询")
            con = sqlite3.connect(f"file:{db_path}?mode=ro",uri=True)
            try:
                cur = con.execute(sql)
                head = [d[0] for d in cur.description or []]
                rows = cur.fetchmany(200)
            finally:
                con.close()
            return json.dumps({"columns":head,"rows":rows},ensure_ascii=False,default=str)[:READ_LIMIT]
        if name=="read_guide":
            guide = PROGRAM/"guide"
            topic = (args.get("topic") or "").strip()
            if not topic:
                return "\n".join(p.name for p in sorted(guide.glob("*.md")))
            match = next((p for p in sorted(guide.glob("*.md")) if topic in p.name or topic in p.read_text("utf-8")[:200]),None)
            return match.read_text("utf-8")[:READ_LIMIT] if match else "没有这个主题"
        return f"未知工具 {name}"
    except (OSError,ValueError,KeyError,re.error,sqlite3.Error) as exc:
        return f"工具出错：{exc}"


# ---------------- providers ----------------

class AssistantError(Exception):
    pass


def http_json(url, payload, headers, timeout=180):
    request = urllib.request.Request(url,data=json.dumps(payload).encode(),method="POST",
                                     headers={"Content-Type":"application/json",**headers})
    try:
        with urllib.request.urlopen(request,timeout=timeout) as response:
            return json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8","replace")[:600]
        hint = {401:"API Key 不对或已失效",403:"这个 Key 没有权限使用该模型",404:"接口地址或模型名不对",
                429:"额度用完或请求太频繁"}.get(exc.code,"服务返回错误")
        raise AssistantError(f"{hint}（HTTP {exc.code}）：{body}") from exc
    except (urllib.error.URLError,TimeoutError,OSError) as exc:
        raise AssistantError(f"连不上接口：{exc}。检查网络、代理和接口地址") from exc


def ask_openai(cfg, messages, call_tool, progress):
    base = (cfg["base_url"] or DEFAULT_BASE["openai"]).rstrip("/")
    tools = [{"type":"function","function":t} for t in TOOLS]
    convo = [{"role":"system","content":SYSTEM}]+messages
    for _ in range(MAX_TOOL_ROUNDS):
        data = http_json(base+"/chat/completions",{"model":cfg["model"] or DEFAULT_MODELS["openai"],"messages":convo,
                                                    "tools":tools},{"Authorization":"Bearer "+cfg["api_key"]})
        message = data["choices"][0]["message"]
        calls = message.get("tool_calls") or []
        if not calls:
            return message.get("content") or ""
        convo.append({"role":"assistant","content":message.get("content") or "","tool_calls":calls})
        for call in calls:
            fn = call["function"]
            args = json.loads(fn.get("arguments") or "{}")
            progress(f"{fn['name']} {json.dumps(args,ensure_ascii=False)[:120]}")
            convo.append({"role":"tool","tool_call_id":call["id"],"content":call_tool(fn["name"],args)})
    return "查了太多步还没有结论，请把问题说得更具体一些。"


def ask_anthropic(cfg, messages, call_tool, progress):
    base = (cfg["base_url"] or DEFAULT_BASE["anthropic"]).rstrip("/")
    tools = [{"name":t["name"],"description":t["description"],"input_schema":t["parameters"]} for t in TOOLS]
    convo = [m for m in messages]
    for _ in range(MAX_TOOL_ROUNDS):
        data = http_json(base+"/v1/messages",{"model":cfg["model"] or DEFAULT_MODELS["anthropic"],"max_tokens":4096,
                                               "system":SYSTEM,"messages":convo,"tools":tools},
                         {"x-api-key":cfg["api_key"],"anthropic-version":"2023-06-01"})
        blocks = data.get("content",[])
        uses = [b for b in blocks if b.get("type")=="tool_use"]
        if not uses:
            return "".join(b.get("text","") for b in blocks if b.get("type")=="text")
        convo.append({"role":"assistant","content":blocks})
        results = []
        for use in uses:
            progress(f"{use['name']} {json.dumps(use.get('input',{}),ensure_ascii=False)[:120]}")
            results.append({"type":"tool_result","tool_use_id":use["id"],"content":call_tool(use["name"],use.get("input",{}))})
        convo.append({"role":"user","content":results})
    return "查了太多步还没有结论，请把问题说得更具体一些。"


def cli_environment(db, backend):
    from .accounts import worker_env
    from .runner import worker_environment
    worker = db.execute("SELECT * FROM workers WHERE backend=? AND role!='DISABLED' ORDER BY id LIMIT 1",(backend,)).fetchone()
    try:
        return worker_env(db,worker) if worker else worker_environment(backend)   # same login as that worker
    except (ValueError,OSError):
        return worker_environment(backend)


def ask_cli(backend, cfg, prompt, home, env, cancel):
    home = Path(home).resolve()
    folder = home/"assistant"
    folder.mkdir(parents=True,exist_ok=True)
    prefix = cli_prefix(backend)
    if not prefix:
        raise AssistantError(f"没有找到 {PROVIDERS[backend]}")
    model = ["--model",cfg["model"]] if cfg["model"] else []
    out = folder/f"answer-{uuid.uuid4().hex}.txt"
    if backend=="codex":
        command = prefix+["exec","--skip-git-repo-check","-C",str(home),"-s","read-only","-o",str(out)]+model+["-"]
    else:
        command = prefix+["-p","--output-format","text","--permission-mode","plan","--add-dir",str(PROGRAM)]+model
    try:
        if cancel.get("stopped"):
            raise AssistantError("已停止")
        process = subprocess.Popen(command,cwd=str(home),stdin=subprocess.PIPE,stdout=subprocess.PIPE,stderr=subprocess.PIPE,
                                   env=env,creationflags=NO_WINDOW)
        cancel["process"] = process
        if cancel.get("stopped"):
            process.kill()
        try:
            stdout,stderr = process.communicate(prompt.encode("utf-8"),timeout=900)
        except subprocess.TimeoutExpired:
            process.kill()
            process.communicate()
            raise AssistantError("15 分钟还没有回答，已停止。可以把问题拆小一点再问")
        if cancel.get("stopped"):
            raise AssistantError("已停止")
        text = out.read_text("utf-8",errors="replace") if backend=="codex" and out.is_file() else stdout.decode("utf-8","replace")
    finally:
        out.unlink(missing_ok=True)
    if process.returncode and not text.strip():
        from .runner import failure
        status,result = failure(stderr.decode("utf-8","replace")[-2000:],backend)
        hint = {"RATE_LIMITED":"额度用完或限流","AUTH_ERROR":"需要重新登录"}.get(status,"运行失败")
        raise AssistantError(f"{PROVIDERS[backend]}{hint}：{result['summary'][-600:]}")
    return text.strip()


def transcript(history):
    return "\n\n".join(f"{'用户' if m['role']=='user' else NAME}：{m['content']}" for m in history[-HISTORY_TURNS*2:])


def ask(home, question, history=(), pid=None, focus="", progress=lambda text:None, cancel=None):
    """Answer one question. Runs in a worker thread with its own database connection."""
    from . import flows, store
    cancel = cancel if cancel is not None else {}
    db = store.connect(home)
    try:
        cfg = config(db)
        provider,problem = resolve(cfg,db)
        if not provider:
            raise AssistantError(problem)
        progress("整理工作台现状…")
        facts = snapshot(db,home,pid,focus)
        allowed = roots(db,home)
        env = cli_environment(db,provider) if provider in ("codex","claude") else None
    finally:
        db.close()
    db_path = (Path(home)/"studio.db").resolve()
    if provider in ("codex","claude"):
        progress(f"交给 {PROVIDERS[provider]} 查看…")
        prompt = (SYSTEM+"\n\n"+facts+"\n\n## 之前的对话\n"+(transcript(list(history)) or "（无）")
                  +f"\n\n## 用户现在的问题\n{question}\n\n可以读取：{', '.join(str(r) for r in allowed)}。"
                  "数据库 studio.db 可用 sqlite3 只读查询。只读不写。")
        return ask_cli(provider,cfg,prompt,home,env,cancel)
    messages = [{"role":m["role"],"content":m["content"]} for m in list(history)[-HISTORY_TURNS*2:]]
    messages.append({"role":"user","content":facts+"\n\n---\n\n"+question})
    def call_tool(name,args):
        if cancel.get("stopped"):
            raise AssistantError("已停止")
        return run_tool(name,args,db_path,allowed)
    asker = ask_openai if provider=="openai" else ask_anthropic
    if cancel.get("stopped"):
        raise AssistantError("已停止")
    answer = asker(cfg,messages,call_tool,progress)
    if cancel.get("stopped"):
        raise AssistantError("已停止")
    return answer


def remember(home, role, content, **scope):
    folder = Path(home)/"assistant"
    folder.mkdir(parents=True,exist_ok=True)
    with open(folder/"history.jsonl","a",encoding="utf-8") as stream:
        stream.write(json.dumps({"role":role,"content":content,"ts":time.time(),**scope},ensure_ascii=False)+"\n")


def recall(home, limit=40):
    path = Path(home)/"assistant"/"history.jsonl"
    try:
        lines = path.read_text("utf-8").splitlines()[-limit:]
    except OSError:
        return []
    found = []
    for line in lines:
        try:
            found.append(json.loads(line))
        except ValueError:
            continue
    return found


def forget(home):
    path = Path(home)/"assistant"/"history.jsonl"
    if path.exists():
        path.unlink()


def test_connection(home):
    """One tiny real call with the configured provider. Returns a sentence for the settings page."""
    from . import flows, store
    db = store.connect(home)
    try:
        cfg = config(db)
        provider,problem = resolve(cfg,db)
        env = cli_environment(db,provider) if provider in ("codex","claude") else None
    finally:
        db.close()
    if not provider:
        raise AssistantError(problem)
    started = time.monotonic()
    prompt = "这是连接测试，只回复两个字：正常"
    if provider in ("codex","claude"):
        answer = ask_cli(provider,cfg,prompt,home,env,{})
    elif provider=="openai":
        data = http_json((cfg["base_url"] or DEFAULT_BASE["openai"]).rstrip("/")+"/chat/completions",
                         {"model":cfg["model"] or DEFAULT_MODELS["openai"],"messages":[{"role":"user","content":prompt}]},
                         {"Authorization":"Bearer "+cfg["api_key"]},timeout=60)
        answer = data["choices"][0]["message"].get("content") or ""
    else:
        data = http_json((cfg["base_url"] or DEFAULT_BASE["anthropic"]).rstrip("/")+"/v1/messages",
                         {"model":cfg["model"] or DEFAULT_MODELS["anthropic"],"max_tokens":20,
                          "messages":[{"role":"user","content":prompt}]},
                         {"x-api-key":cfg["api_key"],"anthropic-version":"2023-06-01"},timeout=60)
        answer = "".join(b.get("text","") for b in data.get("content",[]))
    return f"连接正常：{PROVIDERS[provider].split('（')[0]} 用 {time.monotonic()-started:.1f} 秒回复「{answer.strip()[:20]}」"

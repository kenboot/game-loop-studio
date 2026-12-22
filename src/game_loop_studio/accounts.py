"""工人账号：每个模型工人可以使用本机默认登录，或者绑定一个单独的账号（另一个额度池）。

各后端能做到的不一样，界面会照实说明：
- Codex：每个账号有自己的登录文件夹（CODEX_HOME），可以 ChatGPT 登录（浏览器或设备码）或 API Key；多个账号可并存。
- Kimi Code：每个账号有自己的文件夹（KIMI_CODE_HOME），设备码登录，区分国内（kimi.com）与海外（kimi.ai）；多个账号可并存。
- Antigravity：Google 登录保存在 Windows 凭据管理器里，整台电脑同一时间只有一个 Google 账号，换号需要在 agy 里
  先 /logout 再 /login；另外可以给工人配一个 Gemini API Key，按 API 计费，作为单独的额度池。

API Key 用 Windows 数据保护（DPAPI）加密后存进数据库，只有当前 Windows 用户能解开；界面只显示末四位。"""
import base64
import ctypes
import re
import subprocess
import sys
import time
import tempfile
from contextlib import closing
from pathlib import Path

from .assignments import CHATGPT_API

NO_WINDOW = getattr(subprocess,"CREATE_NO_WINDOW",0)
NEW_CONSOLE = getattr(subprocess,"CREATE_NEW_CONSOLE",0)

BACKEND_NAMES = {"codex":"Codex","kimi":"Kimi Code","agy":"Antigravity"}
KIND_NAMES = {"oauth":"账号登录","api_key":"API Key","system":"本机默认登录"}

# What each backend supports, and how to explain it.
SUPPORT = {
    "codex":{"kinds":("oauth","api_key"),"home_var":"CODEX_HOME",
             "system":"与在终端直接运行 codex 相同，使用 %USERPROFILE%\\.codex 里的登录。",
             "oauth":"新账号有自己的登录文件夹，用 ChatGPT 账号登录（打开浏览器，或用设备码）。多个账号可以并存，互不影响。",
             "api_key":"使用 OpenAI API Key，按 API 用量计费。Key 交给 codex 保存在这个账号自己的文件夹里。"},
    "kimi":{"kinds":("oauth",),"home_var":"KIMI_CODE_HOME",
            "system":"与在终端直接运行 kimi 相同，使用 %USERPROFILE%\\.kimi-code 里的登录。",
            "oauth":"新账号有自己的文件夹，用设备码登录 Kimi 会员账号。国内账号选 kimi.com，海外账号选 kimi.ai。多个账号可以并存。"},
    "agy":{"kinds":("api_key",),"home_var":None,
           "system":"Antigravity 的 Google 登录保存在 Windows 凭据管理器里，整台电脑同一时间只有一个 Google 账号，"
                    "Antigravity 桌面端也共用它。换号：点「切换 Google 账号」，在打开的 agy 窗口里输入 /logout，再输入 /login 用另一个账号登录。",
           "api_key":"使用 Gemini API Key（Google AI Studio 创建），按 API 用量计费，作为单独的额度池；不影响本机的 Google 登录。"},
}
REGIONS = {"mainland-cn":"国内 · kimi.com","global":"海外 · kimi.ai"}


def support(backend):
    """What accounts a backend supports: the built-in table, or what an adapter file declares. {} when none."""
    if backend in SUPPORT:
        return SUPPORT[backend]
    from .adapters import get
    adapter = get(backend)
    if not adapter:
        return {}
    a = adapter["accounts"]
    return {"kinds":tuple(a["kinds"]),"required":a["required"],"home_var":a["home_var"] or None,"api_key_env":a["api_key_env"],
            "system":a["system"] or f"与在终端直接运行 {adapter['name']} 相同，使用它自己保存的登录。",
            "oauth":a["oauth"] or "新账号有自己的配置文件夹，在打开的窗口里登录。",
            "api_key":a["api_key"] or f"使用 API Key（环境变量 {a['api_key_env']}）。",
            "login":a["login"],"login_steps":a["login_steps"],"status":a["status"],"status_ok":a["status_ok"],
            "adapter":adapter}


def backend_name(backend):
    from .assignments import BACKENDS
    return BACKEND_NAMES.get(backend) or BACKENDS.get(backend) or backend


def needs_account(worker):
    keys = worker.keys()
    return ("backend" in keys and ("account" not in keys or not worker["account"])
            and support(worker["backend"]).get("required",False))


# ---------- secrets ----------

if sys.platform=="win32":
    from ctypes import wintypes

    class _Blob(ctypes.Structure):
        _fields_ = [("cbData",wintypes.DWORD),("pbData",ctypes.POINTER(ctypes.c_char))]

    def _crypt(fn, data):
        source = _Blob(len(data),ctypes.cast(ctypes.create_string_buffer(data,len(data)),ctypes.POINTER(ctypes.c_char)))
        target = _Blob()
        if not fn(ctypes.byref(source),None,None,None,None,0x1,ctypes.byref(target)):
            raise ValueError("Windows 数据保护不可用，无法安全保存 API Key")
        try:
            return ctypes.string_at(target.pbData,target.cbData)
        finally:
            ctypes.windll.kernel32.LocalFree(target.pbData)

    def protect(text):
        return "dpapi:"+base64.b64encode(_crypt(ctypes.windll.crypt32.CryptProtectData,text.encode())).decode()

    def unprotect(value):
        if not value:
            return ""
        if value.startswith("dpapi:"):
            return _crypt(ctypes.windll.crypt32.CryptUnprotectData,base64.b64decode(value[6:])).decode()
        raise ValueError("无法读取已保存的 API Key，请重新填写")
else:
    def protect(text):
        return "plain:"+base64.b64encode(text.encode()).decode()

    def unprotect(value):
        return base64.b64decode(value[6:]).decode() if value else ""


def masked(key):
    key = (key or "").strip()
    return ("…"+key[-4:]) if len(key)>=8 else "（已保存）"


# ---------- records ----------

def table(db):
    db.execute("""CREATE TABLE IF NOT EXISTS accounts (
        id INTEGER PRIMARY KEY, backend TEXT NOT NULL, label TEXT NOT NULL, kind TEXT NOT NULL,
        home TEXT NOT NULL DEFAULT '', secret TEXT NOT NULL DEFAULT '', hint TEXT NOT NULL DEFAULT '',
        region TEXT NOT NULL DEFAULT '', created REAL NOT NULL, checked REAL, state TEXT NOT NULL DEFAULT '',
        detail TEXT NOT NULL DEFAULT '')""")
    if "account" not in {r[1] for r in db.execute("PRAGMA table_info(workers)")}:
        db.execute("ALTER TABLE workers ADD COLUMN account INTEGER")
    run_columns = {r[1] for r in db.execute("PRAGMA table_info(stage_runs)")}
    for name,definition in (("claimed_account","INTEGER"),("claimed_label","TEXT"),("claimed_pool","TEXT")):
        if name not in run_columns:
            db.execute(f"ALTER TABLE stage_runs ADD COLUMN {name} {definition}")
    db.execute("""CREATE TABLE IF NOT EXISTS account_blocks (
        pool TEXT NOT NULL, account INTEGER NOT NULL, kind TEXT NOT NULL, until REAL NOT NULL,
        detail TEXT NOT NULL, PRIMARY KEY(pool,account,kind))""")
    if not db.execute("SELECT 1 FROM settings WHERE key='account_blocks_v1'").fetchone():
        # The old database only knows which individual workers were blocked at migration time.
        for w in db.execute("SELECT * FROM workers WHERE auth_error OR cooldown>?",(time.time(),)).fetchall():
            pool = binding_pools(w)[0]
            for kind,value in (("AUTH_ERROR",w["auth_error"]),("RATE_LIMITED",w["cooldown"])):
                if value:
                    db.execute("INSERT INTO account_blocks VALUES(?,?,?,?,?)",(pool,w["account"] or 0,kind,value,w["error"]))
        db.execute("INSERT INTO settings VALUES('account_blocks_v1','1')")


def binding_pools(worker):
    local = f"worker:{worker['backend']}:{worker['id']}"
    shared = f"group:{worker['quota_group']}" if worker["quota_group"] else local
    return local,shared


def claimed_pool(worker):
    local,shared = binding_pools(worker)
    return shared if worker["cooldown_scope"]=="GROUP" else local


def auth_pool(worker, pool):
    # A deliberately shared provider quota can span different tools. Logins belong to the actual backend.
    return f"login:{worker['backend']}:{pool}" if pool.startswith("group:") else pool


def active_blocks(db, worker, account, now=None):
    now = time.time() if now is None else now
    local,shared = binding_pools(worker)
    return db.execute("""SELECT * FROM account_blocks WHERE account=? AND (
        (pool IN (?,?) AND kind='AUTH_ERROR') OR (pool IN (?,?) AND kind='RATE_LIMITED' AND until>?))
        ORDER BY kind,until DESC""",(account or 0,local,auth_pool(worker,shared),local,shared,now)).fetchall()


def sync_blocks(db, worker, now=None, *, release_local=False):
    now = time.time() if now is None else now
    blocks = active_blocks(db,worker,worker["account"],now)
    cooldown = max((b["until"] for b in blocks if b["kind"]=="RATE_LIMITED"),default=0)
    auth = any(b["kind"]=="AUTH_ERROR" for b in blocks)
    if (not blocks and not release_local and worker["cooldown"]>now
            and worker["error"].startswith(("启动失败：","工具权限受限："))):
        # A text reply or account change cannot verify that this machine's tools recovered.
        db.execute("UPDATE workers SET auth_error=0 WHERE id=?",(worker["id"],))
        return
    db.execute("UPDATE workers SET cooldown=?,auth_error=?,error=? WHERE id=?",
               (cooldown,auth,blocks[0]["detail"] if blocks else "",worker["id"]))


def record_block(db, worker, pool, kind, until, detail, now):
    account = worker["account"]
    if account and not db.execute("SELECT 1 FROM accounts WHERE id=?",(account,)).fetchone():
        return
    source = auth_pool(worker,pool) if kind=="AUTH_ERROR" else pool
    db.execute("""INSERT INTO account_blocks VALUES(?,?,?,?,?) ON CONFLICT(pool,account,kind)
        DO UPDATE SET until=max(until,excluded.until),detail=excluded.detail""",(source,account or 0,kind,until,detail))
    for current in db.execute("SELECT * FROM workers WHERE account IS ?",(account,)).fetchall():
        if pool in binding_pools(current):
            sync_blocks(db,current,now)


def clear_blocks(db, worker, kinds=("RATE_LIMITED","AUTH_ERROR"), *, release_local=False):
    pools = binding_pools(worker)
    for kind in kinds:
        keys = tuple(auth_pool(worker,p) for p in pools) if kind=="AUTH_ERROR" else pools
        db.execute("DELETE FROM account_blocks WHERE pool IN (?,?) AND account=? AND kind=?",
                   (*keys,worker["account"] or 0,kind))
    for current in db.execute("SELECT * FROM workers WHERE account IS ?",(worker["account"],)).fetchall():
        if set(pools).intersection(binding_pools(current)):
            sync_blocks(db,current,release_local=release_local and current["id"]==worker["id"])


def listing(db, backend):
    return db.execute("SELECT * FROM accounts WHERE backend=? ORDER BY id",(backend,)).fetchall()


def load(db, account_id):
    row = db.execute("SELECT * FROM accounts WHERE id=?",(account_id,)).fetchone()
    if not row:
        raise ValueError("账号不存在")
    return row


def label_of(db, worker):
    account = dict(worker).get("account")
    if not account:
        return "未绑定账号" if "backend" in worker.keys() and needs_account(worker) else KIND_NAMES["system"]
    row = db.execute("SELECT label,kind FROM accounts WHERE id=?",(account,)).fetchone()
    return f"{row['label']}（{KIND_NAMES[row['kind']]}）" if row else KIND_NAMES["system"]


def create(db, home, backend, kind, label, *, region="", api_key="", executable_path=""):
    """Register an account. Logging in happens afterwards (a terminal for OAuth); API keys are stored now."""
    from .store import event, transaction
    info = support(backend)
    if not info or kind not in info["kinds"]:
        raise ValueError(f"{backend_name(backend)} 不支持「{KIND_NAMES.get(kind,kind)}」方式")
    label = (label or "").strip()
    if not label:
        raise ValueError("请给账号起个名字，例如「工作室账号」「个人 Plus」")
    if db.execute("SELECT 1 FROM accounts WHERE backend=? AND label=?",(backend,label)).fetchone():
        raise ValueError(f"已有同名的 {backend_name(backend)} 账号「{label}」")
    if backend=="kimi" and region not in REGIONS:
        raise ValueError("请选择 Kimi 账号的地区：国内 kimi.com 或海外 kimi.ai")
    api_key = (api_key or "").strip()
    if kind=="api_key" and not re.fullmatch(r"[A-Za-z0-9_\-.:]{16,512}",api_key):
        raise ValueError("API Key 格式不对：应是一串不含空格的字母、数字和 - _ . 组成的字符，长度至少 16")
    with transaction(db):
        last = db.execute("""SELECT max(coalesce((SELECT max(id) FROM accounts),0),
                            coalesce((SELECT cast(value AS INTEGER) FROM settings WHERE key='last_account_id'),0))""").fetchone()[0]
        aid = last+1
        db.execute("""INSERT INTO accounts(id,backend,label,kind,region,created,secret,hint) VALUES(?,?,?,?,?,?,?,?)""",
                         (aid,backend,label,kind,region,time.time(),
                          protect(api_key) if kind=="api_key" and backend!="codex" else "",
                          masked(api_key) if kind=="api_key" else ""))
        db.execute("INSERT OR REPLACE INTO settings(key,value) VALUES('last_account_id',?)",(str(aid),))
        folder = ""
        if info["home_var"] and (kind!="api_key" or backend=="codex"):
            parent = (Path(home)/"accounts").resolve()
            parent.mkdir(parents=True,exist_ok=True)
            folder = tempfile.mkdtemp(prefix=f"{backend}-",dir=parent)
            db.execute("UPDATE accounts SET home=? WHERE id=?",(folder,aid))
        event(db,"ACCOUNT",f"新增 {backend_name(backend)} 账号「{label}」（{KIND_NAMES[kind]}）")
    if kind=="api_key" and backend=="codex":
        try:
            ok,detail = codex_store_key(db,aid,api_key,executable_path)
        except (OSError,subprocess.SubprocessError) as exc:
            ok,detail = False,str(exc)
        if not ok:
            remove(db,aid,force=True)
            raise ValueError("Codex 没有接受这个 API Key："+detail.replace(api_key,"…"))
    return aid


def remove(db, account_id, *, force=False):
    from .store import event, transaction
    row = load(db,account_id)
    with transaction(db):
        users = db.execute("SELECT * FROM workers WHERE account=?",(account_id,)).fetchall()
        if users and not force:
            raise ValueError("这些工人还在使用这个账号，请先给它们换账号："+"、".join(w["name"] for w in users))
        for worker in users:
            assign(db,worker["id"],None)
        db.execute("DELETE FROM account_blocks WHERE account=?",(account_id,))
        db.execute("DELETE FROM accounts WHERE id=?",(account_id,))
        event(db,"ACCOUNT",f"已删除 {backend_name(row['backend'])} 账号「{row['label']}」")
    return row


def assign(db, worker_id, account_id):
    """Point a worker at an account (None = this computer's default login) and clear stale login/quota blocks."""
    from .store import event, transaction
    with transaction(db):
        worker = db.execute("SELECT * FROM workers WHERE id=?",(worker_id,)).fetchone()
        if not worker:
            raise ValueError("工人不存在")
        if account_id is not None and load(db,account_id)["backend"]!=worker["backend"]:
            raise ValueError("账号和工人的后端不一致")
        db.execute("UPDATE workers SET account=? WHERE id=?",(account_id,worker_id))
        binding = {**dict(worker),"account":account_id}
        sync_blocks(db,binding)
        event(db,"WORKER",f"{worker['name']} 改用账号：{label_of(db,binding)}")
    return label_of(db,{"account":account_id})


def environment(home_or_db, account_id):
    """Environment overrides for a worker's account; {} for the default login."""
    if not account_id:
        return {}
    if isinstance(home_or_db,(str,Path)):
        from .store import connect
        with closing(connect(home_or_db)) as db:
            row = db.execute("SELECT * FROM accounts WHERE id=?",(account_id,)).fetchone()
    else:
        row = home_or_db.execute("SELECT * FROM accounts WHERE id=?",(account_id,)).fetchone()
    if not row:
        raise ValueError("工人原来绑定的账号已移除，请重新选择账号")
    if row["backend"]=="codex" and not row["home"]:
        raise ValueError("这个旧 Codex 账号没有独立登录目录，请重新添加账号后绑定工人")
    info = support(row["backend"])
    var = info.get("home_var")
    if var and row["home"]:
        return {var:row["home"]}
    if row["kind"]=="api_key" and row["secret"]:
        name = "GEMINI_API_KEY" if row["backend"]=="agy" else info.get("api_key_env")
        if name:
            return {name:unprotect(row["secret"])}
    return {}


def worker_env(db, worker):
    from .runner import worker_environment
    return worker_environment(worker["backend"],environment(db,dict(worker).get("account")))


# ---------- logging in ----------

def codex_store_key(db, account_id, key, executable_path=""):
    from .runner import executable
    row = load(db,account_id)
    exe = executable("codex",executable_path)
    if not exe:
        return False,"找不到 Codex CLI"
    from .runner import worker_environment
    result = subprocess.run([exe,"login","--with-api-key"],input=key,capture_output=True,text=True,encoding="utf-8",
                            errors="replace",timeout=60,env=worker_environment("codex",{"CODEX_HOME":row["home"]}),
                            creationflags=NO_WINDOW)
    text = (result.stdout+result.stderr).strip()
    return result.returncode==0,text[-300:] or ("已保存" if result.returncode==0 else "codex 返回错误")


def login_plan(worker, account=None, *, device=False):
    """(command, steps) to log in, for a visible terminal the operator works in."""
    from .runner import executable,launch_prefix
    backend = worker["backend"]
    found = launch_prefix(backend,worker["executable"])
    exe = found[-1] if found else None
    if not exe:
        raise ValueError(f"找不到 {backend_name(backend)} 的程序。先在「身份与能力」里填写可执行文件路径，或安装该 CLI")
    name = backend_name(backend)
    info = support(backend)
    if "adapter" in info:
        if info["required"] and account is None:
            raise ValueError(info["system"])
        if account is not None and account["kind"]=="api_key":
            raise ValueError("API Key 账号不需要登录；要换 Key 请删除后重新添加")
        command = found+info["login"]
        steps = info["login_steps"] or ([f"在打开的 {name} 窗口里按提示登录（通常是输入 /login 或按屏幕说明操作）"]
                                        if not info["login"] else ["按窗口里的提示在浏览器中完成登录"])
        steps = [*steps,"完成后关闭窗口，回到工作台点「测试连接」"] if not any("测试连接" in s for s in steps) else steps
        return command,steps,name
    if backend=="codex":
        if account is not None and account["kind"]=="api_key":
            raise ValueError("API Key 账号不需要登录；要换 Key 请删除后重新添加")
        command = [exe,"login"]+(["--device-auth"] if device else [])
        steps = ["浏览器会打开 ChatGPT 登录页，用要切换到的账号登录" if not device else
                 "窗口里会显示一个网址和设备码，在浏览器打开网址并输入设备码","看到登录成功后关闭这个窗口","回到工作台点「测试连接」"]
    elif backend=="kimi":
        region = account["region"] if account is not None and account["region"] else "mainland-cn"
        command = [exe,"login","--region",region]
        steps = [f"窗口里会显示设备码登录地址（{REGIONS.get(region,region)}），在浏览器打开并确认登录",
                 "看到登录成功后关闭这个窗口","回到工作台点「测试连接」"]
    elif backend=="agy":
        if account is not None and account["kind"]=="api_key":
            raise ValueError("API Key 账号不需要登录；要换 Key 请删除后重新添加")
        command = [exe]
        steps = ["在打开的 agy 窗口里输入 /logout 并回车，退出当前 Google 账号",
                 "再输入 /login，用另一个 Google 账号在浏览器里登录",
                 "登录完成后输入 /quit 或直接关闭窗口，回到工作台点「测试连接」",
                 "注意：这会同时更换本机所有 Antigravity 工人和 Antigravity 桌面端的账号"]
    else:
        raise ValueError("本地脚本工人不需要登录")
    return command,steps,name


def open_login(db, worker, account=None, *, device=False):
    """Open a console window running the CLI's own login with this account's folder. Credentials never pass through
    the workbench: the operator signs in with the provider directly."""
    command,steps,_ = login_plan(worker,account,device=device)
    env = worker_env(db,{**dict(worker),"account":account["id"] if account is not None else None})
    if sys.platform!="win32":
        raise ValueError("登录窗口只在 Windows 上可用")
    subprocess.Popen(command,env=env,creationflags=NEW_CONSOLE)
    return steps


# ---------- checks ----------

RESET = re.compile(r"Resets? in\s+([0-9hms ]+)",re.I)


def classify(state, text):
    """Turn a result into (verdict, what it means, what to do)."""
    from .runner import CODEX_CORE_ERROR,CODEX_CORE_HINT
    text = text or ""
    if state=="COMPLETED":
        return "ok","模型已应答，账号连接正常",""
    if state=="LAUNCH_ERROR" and CODEX_CORE_ERROR in text:
        return "error","Codex 可以应答，但命令进程未启动",CODEX_CORE_HINT
    if state in ("LAUNCH_ERROR","TOOL_DENIED"):
        return "error","本机程序启动失败" if state=="LAUNCH_ERROR" else "本次工具调用受限",text[:300]
    if state=="RATE_LIMITED" or re.search(r"429|quota|RESOURCE_EXHAUSTED|rate.?limit|usage limit|额度",text,re.I):
        reset = RESET.search(text)
        when = f"，服务商提示 {reset.group(1).strip()} 后重置" if reset else ""
        return "quota",f"这个账号的额度已用完或被限流{when}","新增另一个账号（或 API Key）并让工人改用它；或等额度重置后点「解除冷却」"
    if state=="AUTH_ERROR" or re.search(r"401|unauthori[sz]ed|not logged in|login required|invalid_grant|Not logged in|unauthenticated",text,re.I):
        return "auth","没有登录或登录已过期","点「登录 / 重新登录」，在打开的窗口里完成登录后再测试；API Key 账号请检查 Key 是否有效"
    if state=="TIMEOUT" or re.search(r"timed? ?out|超时",text,re.I):
        return "network","服务响应超时","检查网络或代理（「环境检测」页可测试网络），稍后再试"
    if re.search(r"ENOTFOUND|getaddrinfo|ECONNREFUSED|ECONNRESET|proxy|network|SSL|certificate",text,re.I):
        return "network","连不上服务商","检查网络、代理或公司防火墙；「环境检测」页的「检测网络」可以帮助定位"
    if re.search(r"找不到|not found|No such file",text,re.I):
        return "missing","找不到这个工人的程序","安装对应 CLI，或在「身份与能力」里填写可执行文件路径"
    return "error","调用没有成功",(text.strip().splitlines() or ["请查看试调用记录"])[-1][:160]


def login_state(db, worker, home):
    """A quick, free check of the login, without a model call. Returns (ok or None when unknown, text)."""
    from .runner import executable,launch_prefix
    backend = worker["backend"]
    exe = executable(backend,worker["executable"])
    if not exe:
        return False,"找不到程序"
    info = support(backend)
    if needs_account(worker):
        return False,info["system"]
    env = worker_env(db,worker)
    if "adapter" in info:
        if dict(worker).get("account") and load(db,worker["account"])["kind"]=="api_key":
            return True,"使用 API Key（"+load(db,worker["account"])["hint"]+"）"
        if not info["status"]:
            return None,"这个工具没有提供登录状态查询，可做一次真实调用确认"
        try:
            result = subprocess.run(launch_prefix(backend,worker["executable"])+info["status"],capture_output=True,text=True,
                                    encoding="utf-8",errors="replace",timeout=30,env=env,stdin=subprocess.DEVNULL,
                                    creationflags=NO_WINDOW)
        except subprocess.TimeoutExpired:
            return None,"查询登录状态超时"
        text = (result.stdout+result.stderr).strip()
        if info["status_ok"] and re.search(info["status_ok"],text,re.I):
            return True,"已登录"
        if result.returncode or info["status_ok"]:
            return False,"未登录"
        return None,(text.splitlines() or ["状态未知"])[-1][:120]
    if backend=="codex":
        try:
            result = subprocess.run([exe,"login","status"],capture_output=True,text=True,encoding="utf-8",errors="replace",
                                    timeout=30,env=env,stdin=subprocess.DEVNULL,creationflags=NO_WINDOW)
        except subprocess.TimeoutExpired:
            return None,"查询登录状态超时"
        text = (result.stdout+result.stderr).strip().splitlines()
        last = text[-1] if text else ""
        if "Logged in using ChatGPT" in last:
            return True,"已用 ChatGPT 账号登录"
        if "API key" in last:
            return True,"已用 API Key 登录"
        return False,"未登录" if "Not logged in" in last else (last or "未登录")
    if backend=="kimi":
        from .kimi import client_home
        folder = client_home(env)
        credentials = folder/"credentials"
        if not (credentials.is_dir() and any(credentials.iterdir())):
            return False,"这个账号还没有登录"
        try:
            from .quotas import kimi_quota
            return True,"已登录 · "+kimi_quota(worker,env)
        except (ValueError,OSError) as exc:
            return None,str(exc)
    if backend=="agy":
        if dict(worker).get("account"):
            return True,"使用 API Key（"+ (db.execute("SELECT hint FROM accounts WHERE id=?",(worker["account"],)).fetchone() or ["…"])[0]+"）"
        try:
            from .quotas import agy_quota
            return True,agy_quota(worker,home,env)
        except (ValueError,OSError) as exc:
            return None,str(exc)
    return None,"本地脚本不需要登录"


WORKING_TEST = ("codex","agy","kimi",CHATGPT_API)


def test(home, worker_id, *, call=True, tools=None):
    """Connection test: program, login, then (optionally) one tiny real call. Returns steps and a verdict.

    For the built-in command-line workers the real call is the working test (run a command, write a file, launched
    like a production stage): a worker that can only answer is not ready to take work, and a login or account change
    should prove that before it gets any. `tools=False` asks for the plain answer only."""
    from .runner import executable
    from .store import connect, event, transaction
    steps = []
    with closing(connect(home)) as db:
        worker = db.execute("SELECT * FROM workers WHERE id=?",(worker_id,)).fetchone()
        if not worker:
            raise ValueError("工人不存在")
        name = worker["name"]
        if tools is None:
            tools = worker["backend"] in WORKING_TEST
        exe = executable(worker["backend"],worker["executable"])
        steps.append(("程序",bool(exe),exe or "没有找到；安装 CLI 或在「身份与能力」填写路径"))
        if not exe:
            return steps,classify("FAILED","找不到")
        steps.append(("账号",True,label_of(db,worker)))
        ok,text = login_state(db,worker,home)
        steps.append(("登录",ok,text))
    if ok is False:
        return steps,classify("AUTH_ERROR",text)
    if not call:
        return steps,("login" if ok else "unknown","登录检查通过，尚未验证模型调用" if ok else "登录状态未知，可做一次真实调用确认","")
    from .probe import probe_worker
    started = time.monotonic()
    try:
        state,result,_ = probe_worker(home,worker_id,force=True,expected_account=worker["account"],tools=tools)
    except ValueError as exc:
        steps.append(("真实调用",False,str(exc)))
        return steps,classify("FAILED",str(exc))
    seconds = time.monotonic()-started
    text = str(result.get("summary") or result.get("feedback") or "")
    verdict = classify(state,text)
    if tools and state=="COMPLETED":
        verdict = "ok","命令执行和测试文件读写通过",""
    steps.append(("命令执行" if tools else "真实调用",state=="COMPLETED",f"{'已应答' if state=='COMPLETED' else state} · {seconds:.0f} 秒"
                  +("" if state=="COMPLETED" else " · "+text[:200])))
    with closing(connect(home)) as db, transaction(db):
        db.execute("UPDATE accounts SET checked=?,state=?,detail=? WHERE id=?",
                   (time.time(),verdict[0],verdict[1],worker["account"]))
        current = db.execute("SELECT account FROM workers WHERE id=?",(worker_id,)).fetchone()
        if not current or current[0]!=worker["account"]:
            verdict=("unknown","测试期间工人已切换账号","点「测试连接」验证当前账号")
        elif verdict[0]=="ok":
            clear_blocks(db,worker,release_local=tools)
        event(db,"WORKER",f"{name} 测试连接：{verdict[1]}")
    return steps,verdict

"""使用指南：程序内唯一的说明来源。页面是 guide/*.md，渲染时填入本机实际情况（任务组编号、收件箱路径、
可执行命令），并追加实时依赖检查、模板清单和由命令行解析器生成的命令参考，避免文档与程序脱节。"""
import importlib
import os
import platform
import re
import shutil
import sys
import time
from pathlib import Path

GUIDE_DIR = Path(__file__).with_name("guide")
FENCE = re.compile(r"```[^\n]*\n(.*?)```",re.S)


def topics():
    """[(key, title, path)] in reading order; the key is the filename without its number."""
    found = []
    for path in sorted(GUIDE_DIR.glob("*.md")):
        key = path.stem.split("-",1)[-1]
        first = path.read_text("utf-8").lstrip().splitlines()[0]
        found.append((key,first.lstrip("# ").strip(),path))
    return found


def topic_path(key):
    for name,_,path in topics():
        if name==key:
            return path
    raise ValueError("没有这个指南主题。可用主题："+"、".join(k for k,_,_ in topics()))


def command_prefix(home=None):
    """How to call the CLI on this machine, as you would type it in PowerShell."""
    from .launcher import console_python,installed
    python = console_python()
    if installed():
        shim = Path(python).resolve().parent.parent/"game-loop-studio.cmd"
        command = ("& " if " " in str(shim) else "")+(f'"{shim}"' if " " in str(shim) else str(shim))
        if home is not None and Path(home).resolve()!=Path(os.environ.get("GLS_DATA_DIR","data")).resolve():
            command += f' --data-dir "{Path(home).resolve()}"'
        return command
    exe = Path(python).with_name("game-loop-studio.exe")
    if not exe.is_file():
        exe = Path(python).with_name("game-loop-studio")
    quote = lambda p:f'"{p}"' if " " in str(p) else str(p)
    if exe.is_file():
        command = ("& " if " " in str(exe) else "")+quote(exe)
    else:
        command = ("& " if " " in python else "")+quote(python)+" -m game_loop_studio"
    if home is not None and Path(home).resolve()!=Path("data").resolve():
        command += " --data-dir "+quote(Path(home).resolve())
    return command


def tokens(db=None, home=None, pid=None):
    values = {}
    if home is not None:
        values["<数据目录>"] = str(Path(home).resolve())
    if db is not None and pid is not None:
        row = db.execute("SELECT flow_key,name,umbrella FROM projects WHERE id=?",(pid,)).fetchone()
        if row:
            from .store import group_label
            values["<任务组编号>"] = str(pid)
            values["<任务组名>"] = group_label(row["name"])
            values["<项目名>"] = row["umbrella"] or group_label(row["name"])
            values["<流程 id>"] = row["flow_key"]
    return values


def render(key, db=None, home=None, pid=None):
    """The topic as Markdown with this machine's facts filled in."""
    text = topic_path(key).read_text("utf-8")
    command = command_prefix(home)
    # Inside code blocks, the bare program name becomes the exact command for this machine.
    text = FENCE.sub(lambda m:m[0].replace("game-loop-studio ",command+" ") if "game-loop-studio " in m[1] else m[0],text)
    values = tokens(db,home,pid)
    for token,value in values.items():
        if token!="<数据目录>":
            text = text.replace(token,value)
    if "<数据目录>" in values:
        # Paths under the data directory are shown with this system's separators, e.g. E:\...\data\inbox\x\
        root = values["<数据目录>"]
        text = re.sub(r"<数据目录>((?:/[^\s`|)'\"]*)?)",lambda m:root+m[1].replace("/",os.sep),text)
    extra = {"prerequisites":lambda:checks(db,home,pid),"templates":templates_table,"cli":cli_reference}.get(key)
    if extra:
        text = text.rstrip()+"\n\n"+extra()
    return text


def snippets(markdown):
    """Code blocks of a rendered page, so the UI can copy them exactly."""
    return [block.rstrip("\n") for block in FENCE.findall(markdown)]


def search(query, db=None, home=None, pid=None):
    query = query.casefold().strip()
    if not query:
        return [k for k,_,_ in topics()]
    return [k for k,title,path in topics() if query in title.casefold() or query in path.read_text("utf-8").casefold()]


# ---------- generated sections ----------

def mark(ok):
    return "✓" if ok else "✗"


def checks(db=None, home=None, pid=None):
    """A live checklist for this machine and the current project."""
    from .runner import executable
    lines = ["## 本机检查（实时）","",f"检查时间 {time.strftime('%Y-%m-%d %H:%M')}","","| 项目 | 状态 | 详情 |","|---|---|---|"]
    version = sys.version_info
    lines.append(f"| Python | {mark((3,12)<=version<(3,15))} | {platform.python_version()}（需要 3.12 至 3.14） |")
    for module,label in (("PySide6.QtWidgets","PySide6"),("yaml","PyYAML"),("psutil","psutil"),("openpyxl","openpyxl")):
        try:
            importlib.import_module(module)
            lines.append(f"| {label} | ✓ | 已安装 |")
        except ImportError:
            lines.append(f"| {label} | ✗ | 未安装，运行 start.cmd 自动安装 |")
    if home is not None:
        free = shutil.disk_usage(home).free/1024**3
        lines.append(f"| 数据目录 | {mark(free>=1)} | {Path(home).resolve()} · 可用 {free:.1f} GB |")
    if db is None:
        return "\n".join(lines)+"\n"
    from .assignments import availability
    from .scheduler import worker_roster
    lines += ["","### 工人","","| 工人 | 后端 | 角色 | 程序 | 能力 | 当前状态 |","|---|---|---|---|---|---|"]
    for w in worker_roster(db):
        path = executable(w["backend"],w["executable"])
        state = availability(w) or "可派单"
        role = {"PRIMARY":"主力","BACKUP":"备用","DISABLED":"停用"}.get(w["role"],w["role"])
        lines.append(f"| {w['name']} | {w['backend']} | {role} | {mark(bool(path))} {path or '未找到，可在工人设置中填写路径'} "
                     f"| {', '.join(__import__('json').loads(w['tags'])) or '—'} | {state} |")
    if pid is None:
        return "\n".join(lines)+"\n"
    from . import flows, store
    from .diagnosis import coverage
    from .store import daemon_online as online
    project = db.execute("SELECT * FROM projects WHERE id=?",(pid,)).fetchone()
    if not project:
        return "\n".join(lines)+"\n"
    flow = flows.project_flow(db,pid)
    lines += ["",f"### 当前任务组 · {project['name']}","","| 检查项 | 状态 | 详情 |","|---|---|---|"]
    lines.append(f"| 项目 / 任务组 | ✓ | {project['umbrella']} / {store.group_label(project['name'])} |")
    lines.append(f"| 任务组编号 / 流程 id | ✓ | {pid} / {project['flow_key']} |")
    lines.append(f"| 调度 | {mark(online(db))} | {'在线' if online(db) else '离线（点开始派单启动）'} · "
                 f"{'已暂停派单' if project['paused'] else '允许派单'} |")
    if home is not None:
        inbox = Path(home)/"inbox"/project["flow_key"]
        lines.append(f"| 任务书收件箱 | {mark(inbox.is_dir())} | {inbox.resolve()} |")
    for key,space in flow.get("workspaces",{}).items():
        exists = Path(space["path"]).is_dir()
        lines.append(f"| 工作区 {key} | {mark(exists)} | {space['path']}{'' if exists else ' · 目录不存在'} |")
    gaps = coverage(db,flow)
    lines.append(f"| 阶段工人覆盖 | {mark(not gaps)} | {'每个执行阶段都有可用工人' if not gaps else '；'.join(gaps)} |")
    return "\n".join(lines)+"\n"


def templates_table():
    from .projects import templates
    lines = ["## 本机可用模板","","| 模板 key | 名称 | 说明 |","|---|---|---|"]
    lines += [f"| `{t['key']}` | {t['name']} | {t['description']} |" for t in templates()]
    return "\n".join(lines)+"\n"


def cli_reference():
    """Generated from the real parser so it can never drift from the program."""
    from .cli_parser import build_parser
    parser = build_parser()
    action = next(a for a in parser._actions if a.__class__.__name__=="_SubParsersAction")
    helps = {c.dest:c.help for c in action._choices_actions}
    lines = ["## 全部命令（自动生成）",""]
    for name,sub in action.choices.items():
        usage = " ".join(sub.format_usage().split()).removeprefix("usage: ")
        lines += [f"### {name}",""]
        if helps.get(name):
            lines += [helps[name],""]
        lines += ["```text",usage,"```",""]
        options = [a for a in sub._actions if a.help and a.help!="==SUPPRESS==" and a.dest!="help"]
        lines += [f"- `{'/'.join(a.option_strings) or a.dest}`：{a.help}" for a in options]
        if options:
            lines.append("")
    return "\n".join(lines)

import json
from contextlib import contextmanager
import hashlib
import os
import platform
import re
import shutil
import signal
import subprocess
import time
from pathlib import Path
from urllib.request import getproxies

from . import accounts, adapters, delivery_access, faults, publication
from .workflow import absolute_delivery, encode, pack_file, verdict
from .workspaces import WorkspaceBlocked,context_path,finalize,prepare
from .usage import Execution,agy_result,usage_fields
from .model_profiles import model_args
from .assignments import CHATGPT_API,CODEX_CORE_ERROR,CODEX_LOCAL_START_ERROR,MISSING_PROGRAM,is_review,stage_timeout,worker_engine


def executable(backend, override=""):
    api = backend==CHATGPT_API
    backend = worker_engine(backend)
    if backend not in ("script","codex","agy","kimi"):
        from . import adapters
        adapter = adapters.get(backend)
        return adapters.executable(adapter,override) if adapter else None
    if override:
        path = Path(override).resolve()
        if os.name=="nt" and backend!="script" and path.suffix.lower()!=".exe":
            return None
        return str(path) if path.is_file() else None
    if backend == "script":
        from .launcher import console_python
        return console_python()
    from . import toolchain
    managed = toolchain.executable(backend)
    if managed:
        return managed        # the pinned version the workbench installed itself (see toolchain)
    if toolchain.managed_only():
        return None           # never fall back to whatever this computer happens to have
    if backend == "kimi":
        from .kimi import client_home
        native = client_home()/"bin"/("kimi.exe" if os.name=="nt" else "kimi")
        if native.is_file():
            return str(native)
    found = shutil.which(backend+".exe" if os.name=="nt" else backend)
    if found and (backend!="codex" or os.name!="nt"):
        return found
    if backend == "codex":
        parent = Path(os.environ.get("LOCALAPPDATA","."))/"OpenAI"/"Codex"/"bin"
        if found and not Path(found).is_relative_to(parent) and "windowsapps" not in {s.lower() for s in Path(found).parts}:
            return found
        if os.name=="nt":
            wrappers = []
            if wrapper:=shutil.which("codex.cmd"):
                wrappers.append(Path(wrapper))
            if roaming:=os.environ.get("APPDATA"):
                wrappers.append(Path(roaming)/"npm"/"codex.cmd")
            machine = {"amd64":"x86_64","arm64":"aarch64"}.get(platform.machine().lower())
            for shim in dict.fromkeys(wrappers):
                if not machine or not shim.is_file():
                    continue
                modules = shim.parent/"node_modules"/"@openai"
                package = "codex-win32-"+{"x86_64":"x64","aarch64":"arm64"}[machine]
                for candidate in (modules/"codex"/"node_modules"/"@openai"/package,modules/package,modules/"codex"):
                    platform_root = candidate/"vendor"/(machine+"-pc-windows-msvc")
                    for subdir in ("bin","codex"):
                        native = platform_root/subdir/"codex.exe"
                        if native.is_file():
                            return str(native)
        # A headless API worker cannot use the desktop package's registered Windows Core.
        if api:
            return None
        if found:
            return found
        choices = sorted(parent.glob("*/codex.exe"),key=lambda p:p.stat().st_mtime,reverse=True)
        if choices:
            return str(choices[0])
    local = Path(os.environ.get("LOCALAPPDATA","."))/"agy/bin/agy.exe"
    if backend=="agy" and local.is_file():
        return str(local)
    return None


def launch_prefix(backend, override=""):
    """argv that starts a worker program: [exe], or [node, script] for npm-installed adapter tools."""
    if worker_engine(backend) not in ("script","codex","agy","kimi"):
        from . import adapters
        adapter = adapters.get(backend)
        return adapters.prefix(adapter,override) if adapter else None
    exe = executable(backend,override)
    return [exe] if exe else None


def cli_command(w):
    backend = w["backend"]
    found = launch_prefix(backend,w["executable"])
    if not found:
        raise MissingProgram(MISSING_PROGRAM+backend)
    return found


def google_environment():
    env = dict(os.environ)
    if os.name=="nt":
        for protocol,proxy in getproxies().items():
            if protocol in ("http","https","no") and proxy:
                env.setdefault(protocol.upper()+"_PROXY",proxy)
        env.setdefault("NO_PROXY","localhost,127.0.0.1,::1")
    return env


CODEX_DROPPED_PROXY = ("HTTP_PROXY","HTTPS_PROXY","ALL_PROXY","NO_PROXY")


def worker_environment(backend, account=None):
    """Environment for a worker CLI. `account` holds the overrides of the worker's account (its own login folder
    or API key); without one the CLI uses this computer's default login."""
    env = google_environment() if backend=="agy" else dict(os.environ)
    env.pop("GLS_CHATGPTAPI_KEY",None)  # only a bound worker account may supply this variable
    if backend=="codex":
        # Codex's Windows sandbox builds its firewall rules from the proxy variables it sees. When they differ from the
        # last setup (the dispatcher started from a shell that sets them), every command first needs an administrator
        # to approve a new setup, which no one does in the background: all commands fail. Codex reaches the network
        # without them (system proxy), so it always gets none, the same as when the workbench starts the dispatcher.
        for name in [k for k in env if k.upper() in CODEX_DROPPED_PROXY]:
            env.pop(name)
    if backend=="agy":
        for name in ("GEMINI_API_KEY","GOOGLE_API_KEY","GOOGLE_GENAI_USE_VERTEXAI"):
            env.pop(name,None)
    env.update(PYTHONUTF8="1",PYTHONUNBUFFERED="1")
    from .toolchain import NO_SELF_UPDATE
    env.update(NO_SELF_UPDATE.get(backend,{}))      # the version a job starts with is the version it finishes with
    env.update(account or {})
    return env


def api_shell_spec(worker, job, folder, cwd, context):
    from .model_profiles import api_codex_home
    native = cli_command(worker)
    home = api_codex_home(Path(folder).parent.parent)
    home.mkdir(parents=True,exist_ok=True)
    stage = job["stage"]
    profile = ":read-only" if stage.get("sandbox_mode")=="read-only" else ":workspace"
    roots = delivery_access.writable_dirs(job.get("flow") or {},stage,context.get("metadata"),cwd,folder)
    options = codex_machine_settings([home,os.environ.get("CODEX_HOME"),Path.home()/".codex"])
    if os.name=="nt":
        # Honor the isolated worker profile's Windows backend. MXC can deny Blender child initialization.
        has_worker_mode = any(arg.startswith("windows.sandbox=") for arg in codex_machine_settings([home]))
        options += ["-c",f"features.prefer_mxc={str(not has_worker_mode).lower()}"]
    if roots:
        root_table = ", ".join(json.dumps(path,ensure_ascii=False)+"=true" for path in roots)
        options += ["-c",'permissions.studio_api.extends=":workspace"',
                    "-c","permissions.studio_api.workspace_roots={"+root_table+"}"]
        profile = "studio_api"
    argv = native+options+["sandbox","--cd",str(Path(cwd).resolve()),"--include-managed-config","--permission-profile",profile,"--"]
    images = [p for p in context.get("prepared_evidence",[]) if Path(p).suffix.lower() in (".png",".jpg",".jpeg",".webp")]
    spec = Path(folder)/"api-shell.json"
    spec.write_text(encode({"argv":argv,"home":str(home),"cwd":str(Path(cwd).resolve()),"images":images}),"utf-8")
    return spec


def review_contract(context):
    """How a reviewer decides, the same for every flow: against the criteria and the agreed evidence only."""
    evidence = context.get("group_evidence") or "交付文件本身和本阶段生成的预览"
    upcoming = context.get("upcoming_reviews")
    scope = ("本轮是「"+str(context.get("stage_name") or context.get("stage"))+"」。逐条标明当前阶段是否满足。"
             "明确由后续阶段交付的条目注明对应阶段，留给"+"、".join(upcoming)+"核验。本阶段各项满足即可返回 PASS。"
             if upcoming else "逐条写明是否满足，结合已签收的阶段记录核对整项。全部满足才返回 PASS。")
    return ("复核规则（所有复核阶段都按这条执行）：\n"
            f"1. 逐条对照「本任务验收标准」。{scope}\n"
            f"2. 只认这些证据：{evidence}\n"
            "3. 证据范围以外的东西（例如本组不验收的游戏内实测）缺失，不是返回 NEED_HUMAN 的理由，也不是打回的理由。\n"
            "4. 本阶段有制作工人能修复的缺陷时返回 REWORK，review_disposition 填 standard，写清楚怎么改。\n"
            "5. 唯一剩余障碍是项目方持有的原始图纸、实测回件、授权或签认时，返回 NEED_HUMAN，"
            "review_disposition 填 external_evidence。feedback 写清验收条款、尚缺的材料、提供或签认的责任方，以及当前已经核验的内容。"
            "例如符合实测的候选碰撞图仍待项目方签认，就附上候选图并请项目方确认。"
            "已补录的项目侧材料和对该版本的明确签认属于有效证据，优先核对后再判断是否仍缺。"
            "原稿与验收标准冲突需要裁定时也返回 NEED_HUMAN，review_disposition 填 standard。"
            "细节偏差能否接受，先看本组规则和完成标准；规则已经说明的情况自己判断。\n"
            "6. "+REVIEW_WRITE_RULE)


def handoff_brief(context):
    """A readable summary of the chain so the agent cannot miss rework or human instructions in the JSON."""
    lines = [f"\n\n## 本轮交接\n当前阶段：{context.get('stage_name',context.get('stage'))} · 第 {context.get('attempt',1)} 次"]
    metadata = context.get("metadata") or {}
    if context.get("group_standard") or context.get("group_rules"):
        block = ["本任务组的完成标准与规则（所有阶段都遵守，与提示词里的通用要求冲突时以这里为准）："]
        if context.get("group_standard"):
            block.append("完成标准："+context["group_standard"])
        block += ["- "+rule for rule in context.get("group_rules") or []]
        lines.append("\n".join(block))
    if context.get("review_stage"):
        lines.append(review_contract(context))
    lines.append(faults.ENVIRONMENT_RULE)
    from .capabilities import RULE as CAPABILITY_RULE
    lines.append(CAPABILITY_RULE)
    if context.get("studio_profile"):
        from .studio import prompt_block
        lines.append(prompt_block(context["studio_profile"]))
    if context.get("prepared_evidence"):
        lines.append("本轮由工作台运行验收脚本采集的证据（依下列顺序交给看图工人）：\n"
                     +"\n".join(str(p) for p in context["prepared_evidence"]))
        if context.get("prepared_metrics"):
            lines.append("本轮验收脚本的实测记录：\n"+encode(context["prepared_metrics"]))
        lines.append("先用以上实测与所附图像逐项判断。只有证据仍有缺口时才需要另行读取原文件。")
    if context.get("lessons"):
        lines.append("本阶段历史经验（来自以往批次的复盘，交付前逐条自查）：\n"+"\n".join("- "+t for t in context["lessons"]))
    if isinstance(metadata,dict) and isinstance(metadata.get("prestart_answers"),list):
        lines.append("开工前已确认（按此执行，不必再问）：\n"+"\n".join(
            f"- 问：{a.get('question','')}\n  答：{a.get('answer','')}" for a in metadata["prestart_answers"] if isinstance(a,dict)))
    if isinstance(metadata,dict) and isinstance(metadata.get("batch_answers"),list) and metadata["batch_answers"]:
        lines.append("本批开工前已由用户确认（整批适用，按此执行，不必再问；需求单要求派发前确认的，即已在此确认）：\n"+"\n".join(
            f"- 问（{a.get('task','')}）：{a.get('question','')}\n  答：{a.get('answer','')}"
            for a in metadata["batch_answers"] if isinstance(a,dict)))
    if isinstance(metadata,dict) and isinstance(metadata.get("input_files"),dict) and metadata["input_files"]:
        lines.append("本批输入文件（已复制进工作台项目库，直接读取这些路径，不要去别处找）：\n"+"\n".join(
            f"- {label}：" + "、".join(map(str,paths)) for label,paths in metadata["input_files"].items()))
    if isinstance(metadata,dict) and metadata.get("delivery") and metadata.get("outputs"):
        wanted = metadata["outputs"] if isinstance(metadata["outputs"],list) else [metadata["outputs"]]
        lines.append(f"本项交付目录：{metadata['delivery']}\n交付清单（制作阶段必须把这些文件写进交付目录）："+"、".join(map(str,wanted)))
    if context.get("published_delivery_readonly"):
        lines.append(f"正式交付目录（旧版查阅、填写工单要求的发布目标）：{context['published_delivery_readonly']}\n"
                     "本轮只能在上面的交付草稿目录制作。即使工单原文、脚本或历史记录引用正式目录，也按草稿路径写入。"
                     "需改旧文件时，先把它复制到草稿目录。attachments 和你的证据清单都填本轮实际文件路径。"
                     "工作台按 metadata.outputs 和阶段声明的更新文件发布，并记录正式路径与散列。"
                     "如果索引、交接说明或其他正式配套文件需要更新，请先核对它们是否在发布清单里。"
                     "缺项时回报 BLOCKED 并列出相对路径，核对证据可用独立文件名留在草稿。")
    if context.get("shared_delivery"):
        lines.append(SHARED_RULE+"\n"+"\n".join(
            f"- {s['id']}「{s['title']}」（{s['status']}）："+("、".join(s["outputs"]) or "未列出文件")
            for s in context["shared_delivery"]))
    if isinstance(metadata,dict) and isinstance(metadata.get("acceptance"),list) and metadata["acceptance"]:
        lines.append("本任务验收标准：\n"+"\n".join("- "+str(a) for a in metadata["acceptance"]))
    from .provenance import RULE as SOURCE_RULE, required as needs_recordings
    if needs_recordings(metadata):
        lines.append(SOURCE_RULE)
    items = context.get("upstream_items") or {}
    if items:
        lines.append("前置工作项交付（文件见 upstream_items.<编号>.results.<阶段>.attachments）：")
        for key,info in items.items():
            files = sum(len(r["attachments"]) for r in info["results"].values())
            lines.append(f"- {key} {info['title']}：{len(info['results'])} 个阶段已通过，{files} 份文件")
            if info.get("delivery"):
                lines.append("  工单交付目录："+str(info["delivery"]))
            if info.get("delivery_files"):
                lines.append("  已核对的交付文件："+"、".join(info["delivery_files"]))
            if info.get("review_materials"):
                lines.append("  项目方补录材料（用以下版本）：\n" + "\n".join(
                    f"  - {Path(source).name} → {path}" for source,path in info["review_materials"].items()))
            gate = info.get("gate_approval")
            if gate:
                lines.append(f"  人工签收记录 #{gate['id']}："+(gate["notes"] or "已批准，无附加意见"))
    human = context.get("human_notes") or {}
    notes = human.get("notes","").strip()
    question = (human.get("question") or "").strip()
    if notes:
        topic = question if question not in notes else ""
        if context.get("run_dir") and len(topic)>240:
            topic = topic[:240]+"…（原问题见 input.json 的 human_notes.question）"
        lines.append("人工处理意见（本轮优先遵循）：\n"+(topic+"\n" if topic else "")+notes)
    if context.get("review_materials"):
        lines.append("本工单项目方补录材料（用以下版本）：\n" + "\n".join(
            f"- {Path(source).name} → {path}" for source,path in context["review_materials"].items()))
    trail = context.get("rework_trail") or []
    for answer in context.get("prior_answers") or []:
        if notes and question and (answer.get("question") or "").strip()==question and (answer.get("notes") or "").strip()==notes:
            continue
        lines.append(f"本工单已有答复 #{answer['id']}（同一问题以最新决定为准）\n问：{answer['question']}\n答：{answer['notes']}")
    if trail:
        last = trail[-1]
        if context.get("review_stage"):
            lines.append("请先对照标准独立查看本轮交付，再核对历次退回的位置。区分本轮仍可观察到的缺陷与已修复的缺陷，写明对应文件和辨认依据。")
        lines.append(f"最近一次返修意见（{last['stage_name']} · {last['worker']}）：\n"+(last["feedback"] or last["summary"]))
        if last.get("attachments") and not context.get("review_stage"):
            lines.append("本次退回所依据的材料：\n"+"\n".join(last["attachments"]))
            lines.append("交回前按原验收方法比较修改前后的实物，说明仍有差异的文件和位置。")
        if len(trail)>1:
            lines.append(f"此前已返修 {len(trail)-1} 次，历次意见见 rework_trail，请避免重复同类问题。")
    upstream = context.get("stage_results") or {}
    if upstream:
        lines.append("上游各阶段最近结论：")
        for sid,r in upstream.items():
            summary = r["summary"]
            if context.get("run_dir") and len(summary)>320:
                summary = summary[:320]+f"…（完整说明见 input.json 的 stage_results.{sid}.summary）"
            lines.append(f"- {r['stage_name']} · {r['worker']} · {r['verdict']}：{summary}")
        lines.append("上游交付文件见 stage_results.<阶段>.attachments。")
        if any("publication" in r for r in upstream.values()):
            lines.append("attachments 保存制作回件的实际证据路径。工作台的正式发布路径和散列见 "
                         "stage_results.<阶段>.publication。write_evidence 记录实际替换和从正式路径读回的散列核验结果；"
                         "重新发布时，republication 记录原制作回件和通过的核验轮次。")
    return "\n".join(lines)


CONTEXT_INLINE = 12_000          # characters of context JSON written straight into the prompt
LAUNCH_LIMIT = 24_000            # Windows refuses command lines over 32,767 UTF-16 units; stay well below
POINTER = ("本轮任务说明较长，完整内容（包括交接说明、上下文和最后要求的输出格式）保存在文件：\n{path}\n"
           "请先用读文件工具完整读取这个文件，严格按其中的要求执行；最后只输出文件里规定格式的 JSON。")
VALUE_FLAGS = ("-p","--prompt","--print","-q","--query","-m","--message")


SHARED_RULE = ("同一个交付目录里还有下列工作项的文件。它们属于那些工作项，不是本项白名单之外的多余文件："
               "制作时不要移动、删除或改写它们的成品；复核时不要因为它们在目录里而判本项不合格。"
               "说明类文件（.md、.csv、.txt，例如授权说明、晨报、清单、校验和）如果本项的工单或验收标准也要求交同名文件，"
               "就在原文件上续写：原有内容一字不删不改，在后面补上本项的部分；校验和这类按实际文件重算的，原有文件的行保持不变。"
               "这是正常做法，不必请人决定，工作台会核对原有内容是否都在。"
               "其他文件确实需要改时，返回 NEED_HUMAN 说明原因，由人决定。")


def context_block(context):
    """Complement handoff_brief. The complete, unabridged context is always available in input.json."""
    if not context.get("run_dir"):
        return "\n\n工作项与上一轮反馈：\n"+encode(context)
    path = Path(context["run_dir"])/"input.json"
    reference = f"\n完整工单、历史回件与附件路径见 {path}。"
    rendered = {"stage_name","attempt","run_dir","group_standard","group_rules","lessons","prior_answers","human_notes","studio_profile",
                "rework_trail","shared_delivery","prepared_evidence","upcoming_reviews","review_materials","published_delivery_readonly"}
    if context.get("review_stage"):
        rendered.add("group_evidence")
    if context.get("prepared_evidence"):
        rendered.add("prepared_metrics")
    data = {k:v for k,v in context.items() if k not in rendered and v not in (None,"",[],{})}
    for name,root in (context.get("workspaces") or {}).items():
        if root and root==data.get("reference_dir"):
            del data["reference_dir"]
            data["reference_workspace"] = name
            break
    meta = dict(context.get("metadata") or {})
    if isinstance(meta.get("acceptance"),list):
        meta.pop("acceptance")
    for key,kind in (("input_files",dict),("batch_answers",list),("prestart_answers",list)):
        if isinstance(meta.get(key),kind):
            meta.pop(key)
    if meta.get("delivery") and meta.get("outputs"):
        meta.pop("outputs")
        meta.pop("delivery")
    if meta:
        data["metadata"] = meta
    else:
        data.pop("metadata",None)
    # Receipt summaries and rework instructions appear in the readable handoff. Keep evidence and metrics inline.
    stages = context.get("stage_results") or {}
    if stages:
        data["stage_results"] = {sid:{k:v for k,v in r.items() if k not in ("stage_name","worker","summary","verdict")
                                     and v not in ("",[],{},None)} for sid,r in stages.items()}
    previous = context.get("previous_result") or {}
    if previous:
        for receipt in stages.values():
            if all(receipt.get(k)==previous.get(k) for k in ("summary","verdict","feedback","attachments")):
                unique = {k:v for k,v in previous.items() if v!=receipt.get(k) and v not in ("",[],{},None)}
                if unique:
                    data["previous_result"] = unique
                else:
                    data.pop("previous_result",None)
                break
    concise = json.dumps(data,ensure_ascii=False,separators=(",",":"))
    trail = context.get("rework_trail") or []
    if trail:
        reference += f" 共 {len(trail)} 轮返修。"
    if len(concise)<=CONTEXT_INLINE and len(encode(context))<=CONTEXT_INLINE:
        return "\n\n本轮工单参数：\n"+concise+reference
    brief = {k:data[k] for k in ("id","external_id","title","stage","workspaces","reference_workspace","reference_dir","context_files") if k in data}
    for key in ("delivery","work_order"):
        if isinstance(meta.get(key),str):
            brief[key] = meta[key]
    instruction = meta.get("instruction")
    if isinstance(instruction,str) and instruction:
        brief["instruction"] = instruction[:480]+("…（开工前读取完整 instruction）" if len(instruction)>480 else "")
    other = [k for k in meta if k not in brief]
    if other:
        keys = "、".join(other[:8])
        reference += " 其余工单规格见 metadata 的 "+keys+(f" 等 {len(other)} 项。" if len(other)>8 else "。")
    return "\n\n工单摘要：\n"+json.dumps(brief,ensure_ascii=False,separators=(",",":"))+reference


def launch_length(command):
    return len(subprocess.list2cmdline([str(part) for part in command]).encode("utf-16-le"))//2


def agy_message(prompt):
    return json.dumps({"event":"user","message":{"content":prompt}},ensure_ascii=False)+"\n"


def deliver(command, stdin_text, folder, backend, adapter=None, prompt=None):
    """Hand the prompt over the same way for every tool. The full text is always saved as prompt.md; a tool that
    takes it as a command-line argument gets a short pointer instead when the command would be too long to start."""
    prompt = prompt if prompt is not None else stdin_text
    path = Path(folder)/"prompt.md"
    if prompt:
        path.write_text(str(prompt),"utf-8")
    if stdin_text is not None or launch_length(command)<=LAUNCH_LIMIT:
        return command,stdin_text,False
    command = list(command)
    index = next((n for n,part in enumerate(command) if prompt and prompt in str(part)),None)
    if index is None:
        raise LaunchError(f"启动命令有 {launch_length(command)} 个字符，超过 Windows 上限；请检查工人的程序路径与附加参数")
    command[index] = str(command[index]).replace(prompt,POINTER.format(path=path.resolve()))
    access = []
    if backend in ("agy","kimi"):
        access = ["--add-dir",str(Path(folder).resolve())]
    elif adapter is not None and adapter["run"].get("add_dir"):
        from .adapters import _fill
        access = _fill(adapter["run"]["add_dir"],{"dir":str(Path(folder).resolve())})
    if access and str(Path(folder).resolve()) not in command:
        at = index-1 if index>0 and command[index-1] in VALUE_FLAGS else index
        command[at:at] = access
    if launch_length(command)>LAUNCH_LIMIT:
        raise LaunchError(f"启动命令仍有 {launch_length(command)} 个字符，超过 Windows 上限；请检查工人的程序路径与附加参数")
    return command,None,True


CLEAN_TOOLS = ("\n本任务只需要读写文件和运行命令行工具。不要调用 MCP 服务、记忆、插件或浏览器类外部工具："
               "它们属于这台电脑的个人配置，不在本流程里，无界面运行时会被拒绝并导致本轮没有结果。")
DENIAL = re.compile(r'denied_actions"\s*:\s*\[\s*\{|permission check failed|auto-denied|cannot prompt for|user denied permission',re.I)


def personal_tools(worker):
    keys = worker.keys() if hasattr(worker,"keys") else ()
    return bool(worker["personal_tools"]) if "personal_tools" in keys and worker["personal_tools"] is not None else False


KEEP_CODEX = ("windows",)    # machine settings, not personal tools: without [windows] sandbox Codex rejects every command


def codex_machine_settings(homes=None):
    """`-c` overrides that carry the machine part of the user's Codex config into an isolated run.

    --ignore-user-config keeps personal MCP servers and plugins out of workers, but it also drops [windows] sandbox
    ("elevated" after the one-time setup). Codex on Windows then has no usable sandbox and refuses every command
    as "blocked by policy". Account homes are read first, then the default ~/.codex."""
    import tomllib
    homes = homes if homes is not None else [os.environ.get("CODEX_HOME"),str(Path.home()/".codex")]
    found = {}
    for home in [h for h in homes if h]:
        try:
            config = tomllib.loads((Path(home)/"config.toml").read_text("utf-8"))
        except (OSError,ValueError):
            continue
        for table in KEEP_CODEX:
            for key,value in (config.get(table) or {}).items():
                if isinstance(value,(str,bool,int,float)):
                    found.setdefault(f"{table}.{key}",value)
    return [arg for key,value in found.items()
            for arg in ("-c",f"{key}={json.dumps(value) if isinstance(value,str) else str(value).lower()}")]


# What the workbench needs from Antigravity to work unattended. These are fixed by the workbench, not copied from
# whoever uses this computer: the same as the settings every flow was tuned with.
AGY_BASELINE = {"autoExecutionPolicy":"CASCADE_COMMANDS_AUTO_EXECUTION_EAGER",
                "enableTerminalSandbox":False,
                "nonWorkspaceFileAccessPolicy":"AGENT_SETTING_POLICY_ALLOW",
                "permissionPreset":"AGENT_PERMISSION_PRESET_TURBO"}


def agy_profile(home):
    """Environment for an Antigravity worker with its own profile folder instead of this computer's ~/.gemini.

    agy reads its MCP servers, plugins, skills and memory from the user profile, which the desktop app shares, so a
    worker used to see whatever the person at this computer had installed. A workbench-owned profile folder leaves
    all of that out. The Google login lives in the Windows credential store, not in the profile, so it still works."""
    folder = (Path(home)/"worker-profiles"/"agy").resolve()
    config = folder/".gemini"/"config"/"config.json"
    try:
        current = json.loads(config.read_text("utf-8"))
    except (OSError,ValueError):
        current = {}
    if not isinstance(current,dict):
        current = {}
    settings = current.get("userSettings") if isinstance(current.get("userSettings"),dict) else {}
    if any(settings.get(k)!=v for k,v in AGY_BASELINE.items()):
        current["userSettings"] = {**settings,**AGY_BASELINE}
        config.parent.mkdir(parents=True,exist_ok=True)
        config.write_text(json.dumps(current,ensure_ascii=False,indent=2),"utf-8")
    return {"USERPROFILE":str(folder),"HOME":str(folder)}


def tool_denied(folder):
    """Return the tools denied during headless execution, or None when no denial was reported."""
    text = ""
    for name in ("errors.log","output.log"):
        path = Path(folder)/name
        if path.is_file():
            text += read_tail(path,200_000)
    if not DENIAL.search(text):
        return None
    actions = []
    for line in reversed(text.splitlines()):
        if '"denied_actions"' not in line:
            continue
        try:
            record = json.loads(line)
        except ValueError:
            continue
        result = record.get("result") if isinstance(record,dict) else None
        denied = result.get("denied_actions") if isinstance(result,dict) else None
        if isinstance(denied,list):
            actions = [d["action"] for d in denied if isinstance(d,dict) and isinstance(d.get("action"),str)]
            break
    if not actions:
        actions = re.findall(r'tool required the "([^"]+)" permission',text)
    if actions and all(n in {"read_file","command","write_file","edit_file","list_directory"} for n in actions):
        return sorted(set(actions))
    names = re.findall(r'"ServerName"\s*:\s*"([^"]+)"',text)+re.findall(r'mcp\(([^)/]+)',text)
    return sorted(dict.fromkeys(n for n in names if n and "<" not in n)) or ["外部工具"]


CANCEL_FILE = "cancel.json"      # written into a run's folder by item_control "cancel"; the run stops within a second


class Cancelled(Exception):
    """A person stopped this run from the workbench."""


def cancel_reason(folder):
    try:
        return json.loads((Path(folder)/CANCEL_FILE).read_text("utf-8")).get("notes","")
    except (OSError,ValueError,AttributeError):
        return None


def check_cancel(folder):
    reason = cancel_reason(folder)
    if reason is not None:
        raise Cancelled(reason)


def folder_state(root, limit=20000):
    """{relative path: (size, mtime)} of every file under a delivery folder, or None when it is too big to watch."""
    state = {}
    if root is None or not root.is_dir():
        return state
    for path in root.rglob("*"):
        if path.is_file():
            state[path.relative_to(root).as_posix()] = (path.stat().st_size,path.stat().st_mtime_ns)
            if len(state)>limit:
                return None
    return state


def folder_changes(root, before):
    """What a run added, changed or removed in a delivery folder since `before`."""
    if before is None:
        return []
    after = folder_state(root)
    if after is None:
        return []
    return ([f"新增 {p}" for p in sorted(after.keys()-before.keys())]+[f"改动 {p}" for p in sorted(after) if p in before and after[p]!=before[p]]
            +[f"删除 {p}" for p in sorted(before.keys()-after.keys())])


REVIEW_WRITE_RULE = ("复核只判断，不改交付目录：不要在交付目录里新建、修改、移动或删除任何文件。"
                     "试听片段、截图、频谱图、测量结果这类临时文件一律写到本轮运行目录（run_dir）。"
                     "工作台会比对复核前后的交付目录，复核改动了它，本轮结论作废，交回制作阶段核对。")


class LaunchError(OSError):
    """The workbench could not start the worker's program: a problem on this computer, not the worker's answer."""


class MissingProgram(LaunchError):
    """The program may become available without rerunning the work item."""


CODEX_CORE_HINT = "Codex 的 Windows 命令进程缺少应用包身份。选用独立 Codex CLI 后，在「账号与连接」点「测试命令执行」"


def codex_launch_problem(stderr):
    for line in stderr.splitlines():
        if "exec_command failed: CreateProcess" in line and CODEX_CORE_ERROR in line:
            return "Codex 命令进程未启动："+CODEX_CORE_ERROR
        if "failed to initialize in-process app-server client" in line and "os error 5" in line:
            return CODEX_LOCAL_START_ERROR + line.strip()[-240:]
    return ""


def agent_command(job, base, folder, context, cwd, *, adapter=None):
    w, stage = job["worker"], job["stage"]
    planning = job.get("planning_brief",False)
    backend = w["backend"]
    adapter = adapter or adapters.get(backend)
    prompt = pack_file(base,stage["prompt_file"]).read_text("utf-8")
    if not planning:
        prompt += handoff_brief(context)
    if "produce" in stage.get("required_capabilities",[]) and not is_review(stage):
        prompt += "\n本轮负责制作。按本阶段要求完成并登记实际交付后返回 PASS，工作台会自动派发后续核验和签收。"
    if not is_review(stage):
        prompt += "\nreview_disposition 填 standard。"
    if stage.get("rework_prompt") and context.get("previous_result",{}).get("verdict")=="REWORK":
        prompt += "\n\n"+stage["rework_prompt"].strip()
    if planning:
        prompt += "\n这是文本规划。输入文件的可用情况以上面的工作台核对结果为准。直接在回件中输出任务书，不运行命令、不打开外部文件。"
    elif adapter and adapter["text_only"]:
        prompt += "\n\n本轮工单及历史回件的文字内容：\n"+encode(context)
    else:
        prompt += context_block(context)
        prompt += "\n只可写本阶段明确指定的交付目录与本次运行目录。游戏工程只供外部只读参考。禁止克隆、复制整项工程、创建工作树、导入工程缓存或归档整段验收录像。交付本项改动、资源及独立预览；项目侧接入、提交并实机验收。禁止读取或修改玩家真实存档。"
        if not personal_tools(w):
            prompt += CLEAN_TOOLS
    prompt += "\n请只输出符合下面契约的 JSON。\n"
    schema = Path(__file__).with_name("verdict.schema.json")
    prompt += json.dumps(json.loads(schema.read_text("utf-8")),ensure_ascii=False,separators=(",",":"))
    job["prompt_text"] = prompt      # deliver() needs to know which part of the command is the prompt
    if adapter is not None:
        program = adapters.prefix(adapter,"" if w["backend"]==CHATGPT_API else w["executable"])
        if not program:
            raise MissingProgram(MISSING_PROGRAM+backend)
        command,stdin = adapters.build(adapter,w,stage,prompt,folder,cwd,context,schema,program=program,
                                       write_result=backend!=CHATGPT_API)
        if backend==CHATGPT_API and not planning and (job.get("probe_execution") is None or stage.get("unattended_tools")):
            command += ["--shell-spec",str(api_shell_spec(w,job,folder,cwd,context))]
        return command,stdin
    command = cli_command(w)
    model = model_args(w)
    if backend == "kimi":
        prompt += "\nmetrics 必须填空对象 {}。检测数字写入 summary 或附件。notes_for_context 填字符串。"
        job["prompt_text"] = prompt
        delivery = context["metadata"].get("delivery")
        extra = []
        if delivery:
            target = Path(delivery).resolve()
            if not target.is_dir():
                if not target.is_relative_to(cwd):
                    raise WorkspaceBlocked("新建交付目录须位于制作工作区内")
                target.mkdir(parents=True,exist_ok=True)
            extra = ["--add-dir",str(target)]
        return command+model+extra+["--output-format","stream-json",prompt],None
    if backend == "codex":
        images = [p for p in context.get("prepared_evidence",[]) if Path(p).suffix.lower() in (".png",".jpg",".jpeg",".webp")]
        image_args = [arg for p in images for arg in ("-i",p)]
        # No personal MCP or plugins (login kept), but the machine's sandbox setup still applies.
        isolation = [] if personal_tools(w) else ["--ignore-user-config",*codex_machine_settings()]
        # The sandbox writes only -C and what is added: a delivery folder outside the workdir must be granted.
        access = [arg for d in delivery_access.writable_dirs(job.get("flow") or {},stage,context.get("metadata"),cwd,folder)
                  for arg in ("--add-dir",d)]
        return command+["exec","--skip-git-repo-check",*isolation,"-C",str(cwd),*access,"-s",stage.get("sandbox_mode","workspace-write"),
                        "--json","--output-schema",str(schema),"-o",str(folder/"result.json")]+model+image_args+["-"],prompt
    if backend == "agy":
        if planning:
            # The CLI's plan mode expands /plan into a tool-driven workspace investigation.
            # A brief is a text transformation. Send one complete user turn, including long sources.
            settings = encode({"toolPermission":"strict","agentMode":"accept-edits"})
            message = agy_message(prompt)
            return (command+model+["--settings",settings,"--disable-slash-commands","--input-format","stream-json",
                    "--output-format","stream-json","--json-schema",str(schema),"--log-file",str(folder/"provider.log")],
                    message)
        options = ["--mode","plan"] if stage.get("sandbox_mode")=="read-only" else (["--dangerously-skip-permissions"] if stage.get("unattended_tools") else [])
        if stage.get("sandbox_mode")!="read-only":
            for directory in delivery_access.writable_dirs(job.get("flow") or {},stage,context.get("metadata"),cwd,folder):
                options += ["--add-dir",directory]
        if stage.get("sandbox_mode")=="read-only":
            # Allow specific handoff documents in this plan-mode session. Never grant a shell or a write rule.
            files = [Path(folder)/"input.json",Path(folder)/"prompt.md"]
            files.extend(Path(p) for p in context.get("prepared_evidence",[]) if Path(p).is_file())
            meta = context.get("metadata") or {}
            files.extend(Path(p) for p in context.get("context_files",{}).values() if p and Path(p).is_file())
            inputs = meta.get("inputs",[])
            if isinstance(inputs,list):
                files.extend(Path(p) for p in inputs if isinstance(p,str) and Path(p).is_file())
            if meta.get("work_order") and Path(meta["work_order"]).is_file():
                files.append(Path(meta["work_order"]))
            for submission in (context, *context.get("upstream_items",{}).values()):
                files.extend(Path(p) for p in submission.get("review_materials",{}).values() if Path(p).is_file())
            deliveries = [{"delivery":meta.get("delivery"),"results":context.get("stage_results",{})},
                          *context.get("upstream_items",{}).values()]
            for submission in deliveries:
                if not submission.get("delivery"):
                    continue
                root = Path(submission["delivery"]).resolve()
                references = list(submission.get("delivery_files",[]))
                for receipt in submission.get("results",{}).values():
                    references.extend(receipt.get("attachments",[]))
                for name in references:
                    path = (root/name).resolve()
                    if path.is_relative_to(root) and path.is_file():
                        files.append(path)
            allow = [f"read_file({p.as_posix()})" for p in dict.fromkeys(p.resolve() for p in files)
                     if not any(c in str(p) for c in "*?[]()\r\n")]
            settings = Path(folder)/"review-settings.json"
            settings.write_text(encode({"permissions":{"allow":allow}}),"utf-8")
            options.extend(["--settings",str(settings)])
        if context.get("prepared_evidence") and stage.get("sandbox_mode")=="read-only":
            dirs=dict.fromkeys(str(Path(p).resolve().parent) for p in context.get("prepared_evidence",[]) if Path(p).is_file())
            for directory in dirs:
                options+=["--add-dir",directory]
            prompt+="\n请打开本轮所附图像，结合实测记录签收。如无法读取截图，请返回 BLOCKED 并说明缺失的证据。"
            job["prompt_text"] = prompt
        flags = command+model+options+["--log-file",str(folder/"provider.log"),"--output-format","stream-json","--json-schema",str(schema)]
        if launch_length(flags+["-p",prompt])>LAUNCH_LIMIT:
            return flags+["--disable-slash-commands","--input-format","stream-json"],agy_message(prompt)
        return flags+["-p",prompt],None
    raise ValueError("不支持的模型工人，请检查后端配置")


PROTECTED = {"id","external_id","stage","metadata","run_dir","workspaces","prepared_evidence","published_delivery_readonly"}


def freeze_evidence(attachments, cwd, folder):
    """Copy external evidence before review. Keep sibling files together and keep the original paths on record."""
    frozen, parents = {}, {}
    for name in attachments:
        source = (cwd/name).resolve()
        if source in frozen:
            continue
        if not source.is_file():
            raise FileNotFoundError(f"验收准备回执中的文件缺失：{source}")
        if source.is_relative_to(folder):
            frozen[source] = source
            continue
        from .production_boundary import asset_tree
        asset_tree(cwd/name)
        index = parents.setdefault(source.parent,len(parents)+1)
        target = folder/"submitted-evidence"/str(index)/source.name
        target.parent.mkdir(parents=True,exist_ok=True)
        # A fresh run owns this directory. Never overwrite an attachment generated by the pack.
        with source.open("rb") as src,target.open("xb") as dst:
            shutil.copyfileobj(src,dst)
        frozen[source] = target
    external = {str(src):str(dst) for src,dst in frozen.items() if src!=dst}
    if external:
        (folder/"evidence-sources.json").write_text(encode(external),"utf-8")
    return {str(src):str(dst) for src,dst in frozen.items()}


def check_review_evidence(stage, result, evidence):
    result.pop("review_evidence",None)
    if not evidence or not is_review(stage):
        return ""
    result["review_evidence"] = list(evidence.values())
    if result["verdict"]=="PASS":
        for original,frozen in evidence.items():
            if original==frozen:
                continue
            try:
                with Path(original).open("rb") as current,Path(frozen).open("rb") as saved:
                    if hashlib.file_digest(current,"sha256").digest()!=hashlib.file_digest(saved,"sha256").digest():
                        return "复核期间材料已变更，重新采集后复验："+original
            except FileNotFoundError:
                return "复核期间材料已缺失，重新采集后复验："+original
    return ""


def _review_write_violation(stage, watched, before, result, log):
    if watched is None:
        return None
    wrote = folder_changes(watched,before)
    if not wrote:
        return None
    # a sample order left open whether a review may write: it may not touch the delivery. Its verdict on files it
    # changed itself means nothing, so it goes back to the maker with the list (see REVIEW_WRITE_RULE).
    return "COMPLETED",{"verdict":"REWORK","summary":f"复核阶段改动了交付目录（{len(wrote)} 处），本轮复核结论作废",
        "feedback":"「"+stage.get("name",stage["id"])+"」在复核时改动了交付目录："+"；".join(wrote[:20])
                   +"。这些不是制作阶段的改动：请逐个核对，恢复为本项应交的内容，交付目录之外的临时文件删掉，然后重新交付。"
                   +f"复核原结论（{result['verdict']}）：{result['summary']}",
        "review_wrote":wrote,"attachments":[str(log)]},log


def output_snapshot(stage, metadata):
    """Hash the delivery files a production stage promises to change, before the worker starts."""
    patterns = stage.get("changed_outputs") or []
    delivery = metadata.get("delivery") if isinstance(metadata,dict) else None
    if not patterns or not delivery:
        return None
    root = Path(delivery).resolve()
    return root,patterns,output_hashes(root,patterns)


def output_hashes(root, patterns):
    found = {}
    for pattern in patterns:
        for path in root.glob(pattern):
            if path.is_file():
                with path.open("rb") as stream:
                    found[path.relative_to(root).as_posix()] = hashlib.file_digest(stream,"sha256").hexdigest()
    return found


def unchanged_outputs(snapshot):
    root,patterns,before = snapshot
    now = output_hashes(root,patterns)
    wanted = "、".join(patterns)
    if not now:
        return f"交付目录没有本阶段要求的文件（{wanted}）"
    if all(before.get(k)==v for k,v in now.items()):
        return f"交付文件（{wanted}）与领单时相同"
    return ""


def stop_tree(process):
    if os.name == "nt":
        try:
            subprocess.run(["taskkill","/PID",str(process.pid),"/T","/F"],capture_output=True,
                           creationflags=subprocess.CREATE_NO_WINDOW,timeout=15)
        except (OSError,subprocess.TimeoutExpired):
            # Fall back to terminating the child directly if the OS tree utility cannot run.
            pass
    else:
        try:
            os.killpg(process.pid,signal.SIGKILL)
        except ProcessLookupError:
            pass
    if process.poll() is None:
        process.kill()
    process.wait(timeout=10)


@contextmanager
def managed_process(process):
    try:
        yield process
    finally:
        if process.poll() is None:
            stop_tree(process)


def process_ticks(process, folder, deadline, timeout):
    while process.poll() is None:
        check_cancel(folder)
        left = deadline-time.monotonic()
        if left<=0:
            raise subprocess.TimeoutExpired(getattr(process,"args","worker"),timeout)
        try:
            process.wait(timeout=min(1.0,left))
        except subprocess.TimeoutExpired:
            yield


def read_tail(path, limit=64000):
    with path.open("rb") as f:
        f.seek(max(0,f.seek(0,2)-limit))
        return f.read().decode("utf-8","replace")


UNSUPPORTED_AGY_STREAM = re.compile(r"(?:flag provided but not defined:|unknown (?:flag|option):?)\s*['\"]?--?(?:input-format|disable-slash-commands)\b",re.I)


def failure(detail, backend):
    if backend=="agy" and detail.strip().lower()=="authentication failed or timed out":
        # The CLI also emits this for a connection timeout before account verification.
        return "TIMEOUT",{"summary":"Antigravity 未能在时限内完成登录验证，请检查网络连接和登录状态"}
    if backend=="agy" and "backend returned an empty conversation id" in detail.lower():
        return "FAILED",{"summary":"Antigravity 服务未能建立会话（empty conversation id），请稍后重试"}
    if backend=="agy" and UNSUPPORTED_AGY_STREAM.search(detail):
        return "FAILED",{"summary":"当前 Antigravity CLI 版本不支持文本规划所需的参数。请更新 agy，或选择其他规划工人"}
    status = "FAILED"
    if backend != "script":
        # A vertex index or asset ID in tool output can also be 429/401.
        http = r'(?:\b(?:https?(?:/[\d.]+)?|status(?:\s*code)?|error(?:\s*code)?|code|response)\b["\s:=(_-]*{code}\b|^\s*{code}\s*$)'
        if re.search(http.format(code=429)+r"|rate.?limit|resource_exhausted|quota (?:exceeded|exhausted)|usage[ _-]limit|insufficient_quota|too many requests",detail,re.I|re.M):
            status = "RATE_LIMITED"
        elif re.search(http.format(code=401)+r"|401\s+unauthorized|unauthenticated|login required|not logged in|invalid_grant|authentication required|set an Auth method|not authenticated",detail,re.I|re.M):
            status = "AUTH_ERROR"
    return status,{"summary":detail.strip()[-2000:]}


def execute(home, job):
    folder = (Path(home)/"runs"/str(job["run"])).resolve() if job["run"] is not None else Path(job["probe_dir"])
    track = Execution(home,job,folder)
    try:
        status,result,log = _execute(home,job,folder,track)
    except Exception as exc:
        track.update(str(exc)[:300],state="FAILED",finished=time.time())
        if track.pending:
            job["pending_usage"] = dict(track.pending)
        raise
    output = folder/"output.log"
    fields = {}
    try:
        fields = usage_fields(job["worker"]["backend"],output)
        if output.is_file():
            fields["response_bytes"] = output.stat().st_size
    except (OSError,ValueError,TypeError):
        pass   # A missing counter must not turn a finished, potentially paid run into a retry.
    track.update(result.get("summary",status)[:300],state=status,finished=time.time(),**fields)
    if track.pending:
        job["pending_usage"] = dict(track.pending)
    return status,result,log


def live_activity(backend, log):
    lines = read_tail(log,16000).splitlines()[-15:]
    if backend==CHATGPT_API:
        backend = "codex"  # offline shell events share the command event format
    if backend not in ("script","codex","agy","kimi"):
        text = next((l.strip() for l in reversed(lines) if l.strip() and not l.strip().startswith("{")),"")
        return text[:150] or None
    for line in reversed(lines):
        if backend=="script" and line.startswith(("核对交付","Blender 正在")):
            return line[:150]
        if backend in ("codex","agy","kimi"):
            try:
                event = json.loads(line)
            except ValueError:
                continue
            if not isinstance(event,dict):
                continue
            if backend=="kimi":
                calls = event.get("tool_calls") or []
                if calls:
                    explanation = event.get("content")
                    if isinstance(explanation,str) and explanation.strip():
                        return "Kimi · "+" ".join(explanation.split())[:140]
                    name = calls[-1].get("function",{}).get("name","制作工具")
                    return "Kimi "+{"ReadMediaFile":"正在看图对照","Read":"正在核对文件","ReadFile":"正在核对文件",
                        "Bash":"正在执行制作或检查命令","Write":"正在写入制作文件","WriteFile":"正在写入制作文件",
                        "Edit":"正在修改制作文件","Glob":"正在查找文件","Grep":"正在查找制作资料"}.get(name,"正在使用 "+str(name)[:60])
                if event.get("role")=="assistant":
                    return "Kimi 正在整理回件"
                continue
            if backend=="agy":
                step = event.get("step_update") or {}
                kind = step.get("step_type")
                if kind:
                    if kind=="tool":
                        kind = step.get("tool_name") or "tool"
                    labels = {"user_input":"已接单","agent_response":"正在整理回件","run_command":"正在运行命令",
                              "view_file":"正在查看文件","list_dir":"正在核对交付目录","write_to_file":"正在写入文件",
                              "edit_file":"正在编辑文件","tool":"正在使用制作工具","finish":"正在完成交付"}
                    what = labels.get(kind) or "正在执行 "+str(kind)[:60]
                    index = step.get("step_index")
                    return (f"步骤 {index+1} · " if type(index) is int else "")+what
                if event.get("event")=="init":
                    return "Antigravity 会话已就绪"
                continue
            if event.get("type")=="item.started" and isinstance(event.get("item"),dict):
                kind = event["item"].get("type")
                if kind in ("command_execution","file_change","mcp_tool_call"):
                    return {"command_execution":"Codex 正在执行检查命令","file_change":"Codex 正在更新文件",
                            "mcp_tool_call":"Codex 正在调用工具"}[kind]
            if event.get("type")=="turn.started":
                return "Codex 已接单，正在处理本轮任务"
    return None


def run_process(command, stdin_text, folder, cwd, env, worker, track, deadline, timeout):
    log = folder/"output.log"
    import tempfile
    with log.open("wb") as output, (folder/"errors.log").open("wb") as errors, tempfile.TemporaryFile(dir=folder) as request:
        if stdin_text:
            request.write(stdin_text.encode("utf-8"))
            request.seek(0)
        check_cancel(folder)
        try:
            process = subprocess.Popen(command,cwd=cwd,stdin=request if stdin_text else subprocess.DEVNULL,
                stdout=output,stderr=errors,start_new_session=os.name!="nt",
                creationflags=subprocess.CREATE_NO_WINDOW if os.name=="nt" else 0,env=env)
        except OSError as exc:
            raise LaunchError(str(exc)) from exc
        with managed_process(process):
            if worker["backend"]=="script":
                track.update("正在运行 "+Path(command[1]).name,called=1)
            else:
                sent = stdin_text if stdin_text is not None else command[-1]
                track.update("已调用 "+worker["name"]+"，等待模型回件",called=1,prompt_bytes=len(sent.encode("utf-8")))
            size,activity = 0,None
            for _ in process_ticks(process,folder,deadline,timeout):
                new_size = log.stat().st_size
                if new_size!=size:
                    size = new_size
                    progress = live_activity(worker["backend"],log)
                    if progress and progress!=activity:
                        activity = progress
                        track.update(progress)
    return process.returncode


def _resolve_execution_workspace(home, job, folder):
    stage, i = job["stage"], job["item"]
    from .production_boundary import PROJECT_SIDE
    if job.get("inspect_current_scene"):
        raise WorkspaceBlocked(PROJECT_SIDE)
    cwd, roots = prepare(home, job["flow"], stage, folder, i["metadata"])
    # Match a supplier producer's actual sandbox root to the directory the scheduler locked.
    space = job["flow"].get("workspaces", {}).get(stage.get("workdir"), {})
    delivery = i["metadata"].get("delivery")
    if (
        delivery and stage.get("kind") == "agent" and "produce" in stage.get("required_capabilities", [])
        and space.get("access") == "write" and not space.get("git_write")
        and stage.get("lock_scope") != "workspace" and stage.get("sandbox_mode") != "read-only"
    ):
        target = Path(delivery).resolve()
        if target.is_relative_to(cwd) and target != cwd:
            cwd = target
    return cwd, roots


def _build_execution_context(home, job, folder, roots):
    stage, i = job["stage"], job["item"]
    workspaces = {name: str(path) for name, path in roots.items()}
    context = {key: i[key] for key in ("id", "external_id", "title", "metadata", "stage", "reworks", "feedback", "summary", "previous_result")}
    context.update(
        stage_name=stage.get("name", stage["id"]), stage_results=i.get("stage_results", {}),
        rework_trail=i.get("rework_trail", []), human_notes=i.get("human_notes", {}), prior_answers=i.get("prior_answers", []),
        upstream_items=i.get("upstream_items", {}), lessons=i.get("lessons", []), review_materials=i.get("review_materials", {}),
        group_standard=i.get("group_standard", ""), group_rules=i.get("group_rules", []),
        group_evidence=i.get("group_evidence", ""), review_stage=is_review(stage), studio_profile=i.get("studio_profile", {}),
        upcoming_reviews=i.get("upcoming_reviews", []), shared_delivery=i.get("shared_delivery", []),
        attempt=job["attempt"], workspaces=workspaces, reference_dir=workspaces.get(stage.get("workdir")), run_dir=str(folder),
    )
    if i.get("previous_maker_run"):
        context["previous_production_run_readonly"] = str((Path(home) / "runs" / str(i["previous_maker_run"])).resolve())
    if i.get("previous_review"):
        context["previous_review"] = i["previous_review"]
    context["context_files"] = {c["id"]: str(context_path(c, roots)) for c in job["flow"].get("context_files", [])}
    return context


def _run_prepare_script(stage, base, i, cwd, folder, input_file, deadline, timeout, track, context):
    if not stage.get("prepare_script"):
        return None, [], {}
    track.update("生成本阶段验收材料")
    proof = folder / "preparation.json"
    prep_log = folder / "preparation.log"
    with prep_log.open("wb") as stream:
        helper = subprocess.Popen(
            [executable("script"), str(pack_file(base, stage["prepare_script"])),
             "--input", str(input_file), "--result-out", str(proof)],
            cwd=cwd, stdin=subprocess.DEVNULL, stdout=stream, stderr=stream,
            start_new_session=os.name != "nt",
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
        )
        with managed_process(helper):
            try:
                for _ in process_ticks(helper, folder, deadline, timeout):
                    pass
            except subprocess.TimeoutExpired:
                return ("TIMEOUT", {"summary": "准备阶段超时"}, prep_log), [], {}
    if helper.returncode:
        raise WorkspaceBlocked(read_tail(prep_log)[-1500:] or "准备阶段执行失败")
    outcome = verdict(json.loads(proof.read_text("utf-8-sig")))
    if outcome["verdict"] in ("REWORK", "BLOCKED"):
        from .inputs import REVIEW_INPUT_WAIT, missing_review_reference
        reference = missing_review_reference(outcome, i["metadata"], pack_file(base, stage["prepare_script"]))
        if reference:
            return ("WAITING_INPUT", {"summary": REVIEW_INPUT_WAIT + reference["path"] + "，到位或验收脚本更新后自动复验",
                                      "reference": reference}, prep_log), [], {}
    prepared, evidence = [], {}
    if outcome["verdict"] in ("PASS", "REWORK"):
        evidence = freeze_evidence(outcome.get("attachments", []), cwd, folder)
        prepared = list(evidence.values())
        if prepared != outcome.get("attachments", []):
            outcome["attachments"] = prepared
            proof.write_text(encode(outcome), "utf-8")
    if outcome["verdict"] != "PASS":
        return ("COMPLETED", outcome, prep_log), prepared, evidence
    # The pack's preparation script may hand extra keys to the agent, e.g. earlier evidence to compare.
    if isinstance(outcome.get("context"), dict):
        context.update({k: v for k, v in outcome["context"].items() if k not in PROTECTED})
    context["prepared_evidence"] = prepared
    context["prepared_metrics"] = outcome.get("metrics", {})
    input_file.write_text(encode(context), "utf-8")
    return None, prepared, evidence


def _classify_nonzero_exit(w, adapter, code, log, stderr):
    from . import adapters
    if w["backend"] == "codex" and (problem := codex_launch_problem(stderr)):
        return "LAUNCH_ERROR", {"summary": problem}, log
    detail = (read_tail(log) + "\n" + stderr).strip() or f"退出码 {code}"
    if w["backend"] == "agy":
        try:
            terminal = agy_result(log)
        except ValueError:
            terminal = {}
        error = terminal.get("error")
        if terminal.get("denied_actions"):
            raise ValueError("Antigravity 的工具调用受限")
        if error:
            detail = error if isinstance(error, str) else encode(error)
            # The service may give the reset time only on stderr.
            if stderr and (diagnosis := failure(stderr, "agy"))[0] == "RATE_LIMITED":
                return *diagnosis, log
        elif DENIAL.search(stderr):
            raise ValueError("Antigravity 的工具调用受限")
        elif stderr.strip():
            detail = stderr
    if w["backend"] == "codex":
        for line in reversed(read_tail(log).splitlines()):
            try:
                message = json.loads(line)
            except ValueError:
                continue
            if isinstance(message, dict) and message.get("type") in ("turn.failed", "error"):
                detail = encode(message.get("error") or message.get("message") or message)
                break
    if adapter is not None and (status := adapters.classify_failure(adapter, detail)):
        return status, {"summary": detail.strip()[-2000:]}, log
    return *failure(detail, w["backend"]), log


def _parse_worker_result(w, adapter, log, result_file):
    from . import adapters
    if adapter is not None:
        try:
            data = adapters.parse(adapter, log, result_file, accept_file=w["backend"]!=CHATGPT_API)
        except RuntimeError as exc:
            detail = str(exc)
            status = adapters.classify_failure(adapter, detail)
            return (*((status, {"summary": detail[-2000:]}) if status else failure(detail, w["backend"])), log), None
    elif w["backend"] == "agy":
        data = agy_result(log)
        if isinstance(data, dict) and data.get("error"):
            error = data["error"]
            return (*failure(error if isinstance(error, str) else encode(error), w["backend"]), log), None
        if isinstance(data, dict) and "verdict" not in data:
            data = data.get("structured_output") or data.get("response", data.get("result"))
            if isinstance(data, str):
                if not data.strip():
                    raise ValueError("Antigravity 已结束会话，未返回交付结果。请查看本轮工具日志和权限提示。")
                data = re.sub(r"^" + chr(96) * 3 + r"(?:json)?\s*|\s*" + chr(96) * 3 + r"$", "", data.strip(), flags=re.I)
                data = json.loads(data)
    else:
        data = json.loads(result_file.read_text("utf-8-sig"))
    return None, verdict(data)


def _execute(home, job, folder, track):
    log = folder / "output.log"
    try:
        try:
            folder.mkdir(parents=True, exist_ok=job["run"] is None)
        except FileExistsError:
            check_cancel(folder)  # a person may cancel between claim and process launch
            raise
        check_cancel(folder)
        stage, i, w = job["stage"], job["item"], job["worker"]
        if job.get("republish"):
            from contextlib import closing
            from .store import connect
            try:
                track.update("重新发布已核验的原件")
                with closing(connect(home)) as db:
                    current = db.execute("SELECT * FROM work_items WHERE id=?",(i["id"],)).fetchone()
                    if publication.verified_build(db,current,job["flow"])!=job["republish"]:
                        raise publication.PublicationBlocked("可用的原件或核验回件已变化，请重新选择发布版本")
                    prior = json.loads(db.execute("SELECT result FROM stage_runs WHERE id=?",
                                                  (job["republish"]["build"],)).fetchone()[0])
                result = publication.replay(home,job,folder,prior,lambda: check_cancel(folder))
                log.write_text(encode(result),"utf-8")
                return "COMPLETED",result,log
            except (ValueError,OSError) as exc:
                return "COMPLETED",{"verdict":"BLOCKED","summary":"重新发布受阻","feedback":str(exc),
                                    "publication_blocked":True},log
        adapter = adapters.get(w["backend"],home)
        if accounts.needs_account(w):
            return "AUTH_ERROR", {"summary": accounts.support(w["backend"])["system"]}, log
        if problem := adapters.stage_problem(adapter,stage,response_only=job["run"] is None):
            return "FAILED", {"summary": problem}, log
        i["metadata"] = absolute_delivery(job["flow"], i["metadata"])
        base = Path(i["path"]).parent
        cwd, roots = _resolve_execution_workspace(home, job, folder)
        context = _build_execution_context(home, job, folder, roots)
        try:
            draft = publication.Draft.for_job(home, job, folder, cwd)
            require_write = i["metadata"].get(publication.REQUIRE_WRITE) is True
            if require_write and delivery_access.producing(stage) and not draft:
                raise publication.PublicationBlocked("本工单要求实际发布，需要支持交付草稿的工人和独立的交付目录")
        except (ValueError, OSError) as exc:
            return "COMPLETED", {"verdict": "BLOCKED", "summary": "本项交付草稿准备失败",
                "feedback": str(exc), "publication_blocked": True}, log
        if draft:
            cwd = draft.root
            context["published_delivery_readonly"] = str(draft.target)
            context["metadata"] = {**i["metadata"], "delivery": str(cwd)}
        elif not cwd.is_dir():
            cwd.mkdir(parents=True, exist_ok=True)
        input_file, result_file = folder / "input.json", folder / "result.json"
        input_file.write_text(encode(context), "utf-8")
        stdin_text = None
        timeout = stage_timeout(stage, job["flow"])
        deadline = time.monotonic() + timeout
        early, prepared, evidence = _run_prepare_script(stage, base, i, cwd, folder, input_file, deadline, timeout, track, context)
        if early is not None:
            return early
        snapshot = output_snapshot(stage, context["metadata"])
        watched = (delivery_access.delivery_root(i["metadata"]) if is_review(stage) and stage.get("kind") == "agent"
                   else None)
        before = folder_state(watched) if watched is not None else None
        if w["backend"] == "script":
            interpreter = executable("script", w["executable"])
            if not interpreter:
                raise WorkspaceBlocked("本地脚本工人的 Python 路径无效")
            command = [interpreter, str(pack_file(base, stage["script"])), "--input", str(input_file), "--result-out", str(result_file)]
        else:
            command, stdin_text = agent_command(job, base, folder, context, cwd, adapter=adapter)
        if w["backend"] != "script":
            command, stdin_text, pointed = deliver(command, stdin_text, folder, w["backend"], adapter, job.get("prompt_text"))
            if pointed:
                track.update("任务说明较长，改为让工人读取 prompt.md")
        env = worker_environment(w["backend"],{**(adapters.environment(adapter) if adapter else {}),
                                               **accounts.environment(home,w.get("account"))})
        if w["backend"] == "agy" and not personal_tools(w):
            env.update(agy_profile(home))
        if w["backend"] == "kimi":
            from .kimi import run
            delivery = i["metadata"].get("delivery")
            retained = folder.parent / str(i["pending_kimi_run"]) if i.get("pending_kimi_run") else None
            status, result, log = run(command, folder, Path(delivery).resolve() if delivery else None, env, deadline, track,
                                      outputs=stage.get("changed_outputs"), resume_from=retained)
            if status == "COMPLETED":
                if changed := check_review_evidence(stage, result, evidence):
                    return "FAILED", {"summary": changed}, log
                if violation := _review_write_violation(stage, watched, before, result, log):
                    return violation
                result["attachments"] = list(dict.fromkeys(prepared + [str((folder / a).resolve()) for a in result.get("attachments", [])]))
                finalize(job, cwd, roots, result)
            return status, result, log
        try:
            code = run_process(command, stdin_text, folder, cwd, env, w, track, deadline, timeout)
            stderr = read_tail(folder / "errors.log")
            if code and w["backend"] == "agy" and "--input-format" in command and UNSUPPORTED_AGY_STREAM.search(stderr):
                # The CLI rejected the arguments before accepting any work. Preserve the original tool permissions.
                (folder / "cli-options.log").write_text(stderr, "utf-8")
                legacy = list(command)
                legacy.remove("--disable-slash-commands")
                index = legacy.index("--input-format")
                del legacy[index:index + 2]
                prompt = job["prompt_text"]
                legacy.extend(["-p", prompt])
                if launch_length(legacy) > LAUNCH_LIMIT and job.get("planning_brief"):
                    return "FAILED", {"summary": "当前 Antigravity 版本无法接收这份长任务书的完整文本。草稿已保留，可选用支持长文本的工人或更新 Antigravity。"}, log
                legacy, stdin_text, _ = deliver(legacy, None, folder, "agy", prompt=prompt)
                code = run_process(legacy, stdin_text, folder, cwd, env, w, track, deadline, timeout)
        except subprocess.TimeoutExpired:
            return "TIMEOUT", {"summary": f"执行超过 {timeout} 秒，已停止进程"}, log
        stderr = read_tail(folder / "errors.log")
        if code:
            return _classify_nonzero_exit(w, adapter, code, log, stderr)
        early, result = _parse_worker_result(w, adapter, log, result_file)
        if early is not None:
            return early
        if changed := check_review_evidence(stage, result, evidence):
            return "FAILED", {"summary": changed}, log
        if result["verdict"] in ("BLOCKED", "NEED_HUMAN"):
            if w["backend"] == "codex":
                problem = codex_launch_problem(stderr)
                if not problem and CODEX_CORE_ERROR in (result["summary"] + " " + result.get("feedback", "")):
                    problem = "Codex 命令进程未启动：" + CODEX_CORE_ERROR
                if problem:
                    return "LAUNCH_ERROR", {"summary": problem, "feedback": result["summary"], "attachments": prepared}, log
            elif w["backend"] == "agy" and (denied := tool_denied(folder)):
                return "TOOL_DENIED", {"summary": "Antigravity 本轮工具调用受限（" + "、".join(denied) + "）",
                                       "denied_actions": denied, "attachments": prepared}, log
        track.update("校验回件并登记交付文件")
        if violation := _review_write_violation(stage, watched, before, result, log):
            return violation
        if result["verdict"] == "PASS" and snapshot and (problem := unchanged_outputs(snapshot)):
            return "COMPLETED", {"verdict": "BLOCKED", "summary": problem,
                "feedback": f"{w['name']} 回报通过，但{problem}。工人回件摘要：{result['summary']}",
                "attachments": [str(log)]}, log
        finalize(job, cwd, roots, result)
        result.pop("publication",None)
        result.pop("republication",None)
        result.pop("review_attachments",None)
        attachments = [str((cwd / a).resolve()) for a in result.get("attachments", [])]
        if draft and result["verdict"] == "PASS":
            try:
                result["publication"] = draft.publish(lambda: check_cancel(folder),require_write=require_write,
                                                        attachments=attachments)
            except (ValueError, OSError) as exc:
                return "COMPLETED", {"verdict": "BLOCKED", "summary": "本项正式交付发布失败，草稿已保留",
                    "feedback": str(exc), "publication_blocked": True,
                    "attachments": [str(log), str(draft.root)]}, log
        result["attachments"] = list(dict.fromkeys(prepared + attachments))
        return "COMPLETED", result, log
    except Cancelled as exc:
        return "CANCELLED", {"summary": "已按人工要求中止本轮" + (f"：{exc}" if str(exc) else "")}, log
    except WorkspaceBlocked as exc:
        return "COMPLETED", {"verdict": "BLOCKED", "summary": "工作区或准备步骤需要处理", "feedback": str(exc)}, log
    except MissingProgram as exc:
        return "LAUNCH_ERROR", {"summary": str(exc)}, log
    except LaunchError as exc:
        return "LAUNCH_ERROR",{"summary":f"工作台没能启动 {job['worker']['name']}：{exc}"},log
    except (ValueError,TypeError) as exc:
        denied = tool_denied(folder)
        if denied:
            return "TOOL_DENIED",{"summary":f"{job['worker']['name']} 的工具调用被无界面运行环境拒绝（{'、'.join(denied)}），本轮未交付",
                                  "denied_actions":denied},log
        return "FAILED",{"summary":str(exc)},log
    except (OSError,ValueError,TypeError,subprocess.SubprocessError) as exc:
        return "FAILED",{"summary":str(exc)},log

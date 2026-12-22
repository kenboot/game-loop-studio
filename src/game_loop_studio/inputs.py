"""开工前的输入检查：工作项写明要读的文件或目录还不存在时，先不派单，等它们到位后自动开工。

以前工人领了单才发现输入包没到，只能回 NEED_HUMAN，每一项都变成一条要你处理的决定，输入到了还得一件件手动重派。
现在调度在入口阶段先看工单里引用的路径：
- 绝对路径（如 F:/Program Files/Example Assets/demo_inputs/…/SAMPLE/）；
- 写明「同目录」时，相对于 metadata.work_order 所在目录的文件（如 vfx_brief_refs/current_rain_night.png）。
缺了就挂起，原因显示「等待输入：…」，不开决定、不耗额度；文件到位后下一轮调度自动派出。
交付目录（metadata.delivery 及其上下级）和「写入 / 回交 / 产物统一写入」后面的路径是产出位置，不算输入。只在入口阶段检查，开工后的阶段不受影响。"""
import os
import re
import ast
import json
import tempfile
from pathlib import Path

from .delivery_access import inspect_path
from .workflow import entry

# A quoted path has an explicit delimiter. In prose, allow mixed-language
# directory names (including spaces) before a slash. An isolated space
# followed by Chinese after the final component generally starts the sentence.
_DRIVE = r"(?<![A-Za-z0-9_])[A-Za-z]:[\\/]"
_QUOTED = (r"(?<=[`\"'“‘])" + _DRIVE
           + r"[^`\"'”’\n\r\t<>|*?:]+(?=[`\"'”’])")
_FILE_REF = (r"[^\r\n\t，。；;、,`\"'“”‘’（）()<>|*?:]+?\.[A-Za-z][A-Za-z0-9]{0,9}"
             r"(?=$|[\s，。；;、,`\"'“”‘’（）()<>\]】]|[\u4e00-\u9fff])")
_PART = r"[^\s\\/，。；;、,`\"'“”‘’（）()<>|*?:：\]】]+"
_DIR_REF = (rf"(?:{_PART}(?: +{_PART})*[\\/])*"
            rf"(?:(?!中的|下的|里的|内的){_PART}(?: +(?=[A-Za-z0-9]){_PART})*)?")
ABSOLUTE = re.compile(rf"{_QUOTED}|{_DRIVE}(?:{_FILE_REF}|{_DIR_REF})")
RELATIVE = re.compile(r"(?<![\w:/\\.])[A-Za-z0-9_\-]+(?:/[A-Za-z0-9_\-.]+)+")
# 「F:/…/SAMPLE 下已补齐的 SAMPLE-A_外包需求单.md」: a folder, a few Chinese words, then a file in that folder.
NAME = r"[^\s/\\，。；;、,\"'“”‘’（）()<>|*?:]+\.[A-Za-z][A-Za-z0-9]{0,9}"
PROSE = re.compile(r"^(?P<folder>.*?[^\s]) +[^\x00-\x7f\s]+ +(?P<name>" + NAME + r")$")
# 「… 和 SAMPLE-A_开工材料核验.md」: more files in the same folder.
SIBLING = re.compile(r"\s*(?:以及|和|与|及|、|，|,)\s*(" + NAME + r")(?=$|[\s，。；;、,）)\]】]|[\u4e00-\u9fff])")
OUTPUT = re.compile(r"写入|写到|回交|交付到|交到|输出到|产物|保存到|存放|放到|放在|放进|生成到|导出到")   # a path after these is where results go
TEXT_FIELDS = ("instruction","references","package","work_order","reference_views","inputs")
LIMIT = 12


def text_of(value):
    if isinstance(value,str):
        return value
    if isinstance(value,(list,tuple)):
        return "\n".join(text_of(v) for v in value)
    if isinstance(value,dict):
        return "\n".join(text_of(v) for v in value.values())
    return ""


def clean(raw):
    # Workers quote paths in Markdown backticks: `F:/…/SAMPLE-B/` must not become a missing ".../`" to wait for.
    return raw.strip("`").rstrip(" .。，,;；:：)）]】`").replace("\\","/")


def related(path, delivery):
    """True when path is the delivery folder, inside it, or one of its parents: an output location, not an input."""
    if not delivery:
        return False
    try:
        a,b = inspect_path(path,Path.resolve),inspect_path(delivery,Path.resolve)
    except (OSError,ValueError):
        return False
    return a==b or b in a.parents or a in b.parents


def delivery_of(metadata):
    """Where this item's results go: metadata.delivery, else the first absolute path the instruction names right after
    an output word (「产物统一写入 F:/…/D2-B01」). Without it a run locks the whole workspace and every other item
    in it waits."""
    metadata = metadata or {}
    delivery = metadata.get("delivery")
    if isinstance(delivery,str) and delivery.strip():
        return delivery
    body = text_of(metadata.get("instruction"))
    for match in ABSOLUTE.finditer(body):
        if OUTPUT.search(body[max(0,match.start()-14):match.start()]):
            return clean(match.group(0))
    return None


def split_prose(path, body, end):
    """The real paths behind one absolute match. A match that does not exist and reads
    「<folder> 下已补齐的 <file>」 is the folder's file, plus any files listed right after it (「和 <file2>」)."""
    try:
        if inspect_path(path,Path.exists):
            return [path]
    except (OSError,ValueError):
        pass
    parts = PROSE.match(path)
    if not parts:
        return [path]
    folder = parts["folder"].rstrip("/")
    found = [f"{folder}/{parts['name']}"]
    while more := SIBLING.match(body,end):
        found.append(f"{folder}/{clean(more.group(1))}")
        end = more.end()
    return found


def referenced(metadata):
    """Paths this work item says it reads, as strings."""
    metadata = metadata or {}
    found = []
    prose = []
    for field in TEXT_FIELDS:
        value = metadata.get(field)
        if field in ("work_order","inputs"):
            for candidate in value if isinstance(value,list) else [value]:
                if isinstance(candidate,str) and "\n" not in candidate and Path(candidate).is_absolute():
                    if not related(candidate,metadata.get("delivery")):
                        found.append(clean(candidate))
                else:
                    prose.append(text_of(candidate))
        else:
            prose.append(text_of(value))
    body = "\n".join(prose)
    for match in ABSOLUTE.finditer(body):
        path = clean(match.group(0))
        if path and not related(path,metadata.get("delivery")) and not OUTPUT.search(body[max(0,match.start()-14):match.start()]):
            found.extend(split_prose(path,body,match.end()))
    order = metadata.get("work_order")
    if isinstance(order,str) and order and "同目录" in body:
        base = Path(order).parent
        for raw in RELATIVE.findall(text_of(metadata.get("instruction"))):
            name = clean(raw)
            if "." in Path(name).name or name.endswith("/"):
                found.append(str(base/name).replace("\\","/"))
    return list(dict.fromkeys(found))[:LIMIT]


def missing(metadata):
    out = []
    for path in referenced(metadata):
        try:
            if not inspect_path(path,Path.exists):
                out.append(path)
        except (OSError,ValueError):
            out.append(path)
    return out


def missing_review_reference(outcome, metadata, script):
    """A missing external reference reported by the local validator cannot be fixed by remaking the asset."""
    if outcome["verdict"] not in ("REWORK","BLOCKED") or not metadata.get("delivery"):
        return None
    error = outcome.get("feedback") or outcome["summary"]
    match = re.search(r"(?:\[Errno 2\] No such file or directory|\[WinError [23]\][^:\n]*):\s*(.+)$",error,re.M)
    if not match:
        return None
    try:
        value = ast.literal_eval(match.group(1))
        if not isinstance(value,str):
            return None
        path = Path(value)
        if not path.is_absolute() or path.exists() or path.resolve().is_relative_to(Path(metadata["delivery"]).resolve()):
            return None
        return {"path":str(path),"script":str(script),"mtime":script.stat().st_mtime_ns}
    except (OSError,ValueError,SyntaxError):
        return None


REVIEW_INPUT_WAIT = "等待验收引用文件："


def review_wait(db,item,stage):
    if not (item["summary"] or "").startswith(REVIEW_INPUT_WAIT):
        return ""
    row = db.execute("""SELECT r.result,r.status FROM stage_runs r JOIN projects p ON p.active_version=r.version
        WHERE r.item=? AND r.stage=? ORDER BY r.id DESC LIMIT 1""",(item["id"],stage["id"])).fetchone()
    if not row or row["status"]!="WAITING_INPUT":
        return ""
    ref = json.loads(row["result"])["reference"]
    try:
        if Path(ref["path"]).exists() or Path(ref["script"]).stat().st_mtime_ns!=ref["mtime"]:
            return ""
    except OSError:
        return ""
    return item["summary"]


# Inputs a worker reported missing during a later stage; the item waits for them like for entry inputs.
AWAITED = "awaited_inputs"
REQUIRED_PREFIX = "等待补全工单："
UNWRITABLE_PREFIX = "交付目录不可写："
WRITE_CHECK_TTL = 60
_write_checks = {}


def listing(paths):
    return "、".join(paths[:3]) + (f" 等 {len(paths)} 处" if len(paths)>3 else "")


def missing_in_text(text, metadata, ignore=()):
    """Absolute input paths a worker's question names that do not exist. Output locations (the item's delivery and
    paths after 写入 / 回交 …) and anything under `ignore` (the workbench's own data folder) are not inputs."""
    metadata = metadata or {}
    found = []
    for match in ABSOLUTE.finditer(text or ""):
        path = clean(match.group(0))
        if not path or related(path,metadata.get("delivery")) or OUTPUT.search(text[max(0,match.start()-14):match.start()]):
            continue
        for candidate in split_prose(path,text,match.end()):
            try:
                resolved = Path(candidate).resolve()
                if any(resolved.is_relative_to(Path(root).resolve()) for root in ignore) or resolved.exists():
                    continue
            except (OSError,ValueError):
                continue
            found.append(candidate)
    return list(dict.fromkeys(found))[:LIMIT]


def unmet_requirements(stage, metadata):
    """Work-order fields the flow says this stage needs (stage `requires`), missing or empty on this item."""
    absent = []
    for key in stage.get("requires") or []:
        value = metadata
        for part in key.split("."):
            value = value.get(part) if isinstance(value,dict) else None
        if value in (None,"",[],{}):
            absent.append(key)
    return absent


def writes_delivery(stage):
    return stage.get("kind")=="agent" and "produce" in stage.get("required_capabilities",[]) and stage.get("sandbox_mode")!="read-only"


def delivery_unwritable(delivery, now=None, *, fresh=False, flow=None):
    """Why this computer cannot write the delivery folder, or ''. Checked by creating and removing a probe file;
    the answer is cached for a minute because dispatch asks every loop. `fresh` skips the cache (a person says it
    is fixed now)."""
    import time
    from .delivery_access import existing_ancestor, read_only_preview
    now = time.time() if now is None else now
    from .production_boundary import check_write, game_references
    try:
        check_write(delivery, references=game_references(flow))
    except ValueError as exc:
        return str(exc)
    cached = _write_checks.get(delivery)
    if cached and now-cached[0]<WRITE_CHECK_TTL and not fresh:
        return cached[1]
    if read_only_preview.get():
        ancestor = existing_ancestor(delivery)
        return "" if ancestor and os.access(ancestor,os.W_OK) else f"{delivery}（未找到可写目录）"
    problem = ""
    try:
        folder = Path(delivery)
        folder.mkdir(parents=True,exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=folder,prefix=".gls-write-check-") as probe:
            probe.write(b"ok")
            probe.flush()
    except OSError as exc:
        problem = f"{delivery}（{exc.strerror or exc}）"
    _write_checks[delivery] = (now,problem)
    return problem


def waiting(item, stage, flow):
    """Why this item may not start this stage yet, or ''. A stage starts only when everything it needs is in place:
    the work order's required fields, its input files, the inputs a worker reported missing, and a writable delivery
    folder. Each wait clears by itself once the cause is fixed, so none of them is a decision."""
    if stage.get("kind")!="agent":
        return ""
    import json
    metadata = item["metadata"]
    if isinstance(metadata,str):
        metadata = json.loads(metadata or "{}")
    absent = unmet_requirements(stage,metadata)
    if absent:
        return REQUIRED_PREFIX+"「"+stage.get("name",stage["id"])+"」需要 "+"、".join("metadata."+k for k in absent)
    gone = missing(metadata) if stage["id"]==entry(flow) else []
    reported = metadata.get(AWAITED)
    if isinstance(reported,list):
        gone += [p for p in reported if isinstance(p,str) and p not in gone and not Path(p).exists()]
    if gone:
        return "等待输入：" + listing(gone) + " 还不存在，到位后自动开工"
    delivery = delivery_of(metadata)
    if delivery and writes_delivery(stage):
        problem = delivery_unwritable(delivery,flow=flow)
        if problem:
            return UNWRITABLE_PREFIX+problem+"。请换一个本机账号可写的位置（例如不在 Program Files 下），或调整文件夹权限"
    return ""

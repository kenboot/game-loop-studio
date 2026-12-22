"""Check an AI planning result against the draft it was asked to plan, before the operator sees it.

Planning may order a batch but must preserve the supplied work orders.
An error rejects the proposal. Warnings remain visible at confirmation.

A draft row with acceptance criteria is a ready work order: it must survive with its criteria, metadata and input
paths, and is split only where the source itself sets a checkpoint (the planner quotes it in split_basis). A row
without criteria is a bare requirement the planner is there to break down; only the general rules apply to it."""
import re
from itertools import islice
from pathlib import Path

from .inputs import ABSOLUTE,clean,referenced

# What a planned task's own metadata may change: text the planner writes, and its provenance.
FREE = {"instruction","acceptance","brief_goal","outputs","executor","execution_owner","source_task","split_basis","confirm"}
PROVIDE = re.compile(r"项目方[^。；;\n]{0,30}?(?:提供|补齐|补充|补交|准备)|(?:提供|补齐|补交)[^。；;\n]{0,6}?(?:后|再)?开工")
FILE = re.compile(r"[A-Za-z0-9_\-./\\]+\.[A-Za-z][A-Za-z0-9]{0,9}")
PUNCTUATION = re.compile(r"[\s`*_「」『』“”\"'‘’，,。．.；;：:、（）()\[\]【】<>《》!！?？·—–-]+")


def norm(text):
    return PUNCTUATION.sub("",str(text or "")).casefold()


def issue(level, message, task=""):
    return {"level":level,"task":task,"message":message}


def meta(row):
    value = row.get("metadata")
    return value if isinstance(value,dict) else {}


def criteria(row):
    value = meta(row).get("acceptance") or []
    return [str(c) for c in value] if isinstance(value,list) else [str(value)]


def work_order(row):
    return bool(criteria(row))


def sentences(text):
    return [s.strip() for s in re.split(r"[。；;\n]",str(text or "")) if s.strip()]


def path_key(path):
    return clean(str(path)).rstrip("/").casefold()


def origin(row, source):
    named = meta(row).get("source_task")
    if isinstance(named,str) and named.strip() in source:
        return named.strip()
    return row["id"] if row["id"] in source else None


def in_input(name, row):
    """True when a file of this name (or this absolute path) is already there for the task to read."""
    candidate = Path(clean(name))
    try:
        if candidate.is_absolute():
            return candidate.exists()
        folder = meta(row).get("input")
        if not isinstance(folder,str) or not Path(folder).is_dir():
            return False
        wanted = candidate.name.casefold()
        return any(p.name.casefold()==wanted for p in islice(Path(folder).rglob("*"),5000))
    except OSError:
        return False


def naming_rules(text):
    """File-name rules the source spells out, like sfx_<资产ID>_<两位变体号>.wav, as patterns a filled-in name matches."""
    rules = []
    for rule in set(re.findall(r"[A-Za-z0-9_\-.]*(?:<[^<>\s]{1,20}>[A-Za-z0-9_\-.]*)+\.[A-Za-z][A-Za-z0-9]{0,9}",text)):
        parts = re.split(r"<[^<>\s]{1,20}>",rule)
        rules.append(re.compile("[A-Za-z0-9_\\-]+".join(map(re.escape,parts)),re.IGNORECASE))
    return rules


def check_plan(source, planned, materials=""):
    """Issues found comparing planned rows with the source draft rows they came from."""
    found = []
    source = {r["id"]:r for r in source or []}
    if not source:
        return found
    every = "\n".join([materials]+[str(meta(r).get("instruction",""))+"\n"+"\n".join(criteria(r)) for r in source.values()])
    every_norm = norm(every)
    patterns = naming_rules(every)
    derived = {sid:[] for sid in source}
    owner = {}
    for row in planned:
        sid = origin(row,source)
        owner[row["id"]] = sid
        if sid:
            derived[sid].append(row)
        elif all(work_order(r) for r in source.values()):
            found.append(issue("error",f"{row['id']}「{row['title']}」在原任务书里没有对应的任务，是规划新增的。"
                               "原任务书的每项都是现成工单，规划只能保留或按原文拆分",row["id"]))
    for sid,src in source.items():
        if not work_order(src):
            continue
        rows = derived[sid]
        if not rows:
            found.append(issue("error",f"原任务 {sid}「{src['title']}」在规划结果里不见了（编号被改掉，"
                               "或拆出的子任务没写 source_task）",sid))
            continue
        text = norm(str(meta(src).get("instruction",""))+"".join(criteria(src))+materials)
        if len(rows)>1:
            ids = "、".join(r["id"] for r in rows)
            bases = [str(meta(r).get("split_basis") or "") for r in rows]
            if not all(b.strip() and norm(b) in text for b in bases):
                found.append(issue("error",f"{sid}「{src['title']}」被拆成 {len(rows)} 项（{ids}），但原文没有规定这样分段。"
                                   f"每多一项就多一次评审和签收；拆分须在 split_basis 逐字引用原文规定检查点的那句话",sid))
            else:
                found.append(issue("info",f"{sid} 按原文「{bases[0][:60]}」拆成 {len(rows)} 项：{ids}",sid))
        kept = [norm(line) for r in rows for line in criteria(r)]
        for criterion in criteria(src):
            if norm(criterion) and not any(norm(criterion) in line for line in kept):
                found.append(issue("error",f"{sid} 的原验收条目被删改：「{criterion[:80]}」。原验收须逐字保留，可以追加更具体的条目",sid))
        for key,value in meta(src).items():
            if key in FREE:
                continue
            for r in rows:
                if meta(r).get(key)!=value:
                    found.append(issue("error",f"{r['id']} 改动了原任务的 metadata.{key}（原为 {str(value)[:80]}）",r["id"]))
        paths = {path_key(p) for r in rows for p in referenced(meta(r))}
        for path in referenced(meta(src)):
            if path_key(path) not in paths:
                found.append(issue("error",f"{sid} 引用的输入 {path} 在规划结果里不见了",sid))
        allowed = {target for target,_ in src.get("depends_on") or []}
        for r in rows:
            for target,_ in r.get("depends_on") or []:
                other = owner.get(target,target if target in source else None)
                if other and other!=sid and other not in allowed:
                    found.append(issue("error",f"{r['id']} 新增了原文没有的前后依赖：要等 {target}。"
                                       f"原任务 {sid} 不依赖 {other}",r["id"]))
    for row in planned:
        src = source.get(owner.get(row["id"]))
        before = norm(meta(src).get("instruction","")) if src else ""
        for sentence in sentences(meta(row).get("instruction","")):
            claim = PROVIDE.search(sentence)
            if not claim or norm(sentence) in before:
                continue
            asked = sentence[claim.start():]          # what the project is asked for, not what the task reads
            present = [n for n in ABSOLUTE.findall(asked)+FILE.findall(asked) if in_input(n,row)]
            if present:
                found.append(issue("error",f"{row['id']} 要求项目方提供 {present[0]}，但它已经在输入里。"
                                   "核对结果列出的文件都在，不要写成待补",row["id"]))
            else:
                found.append(issue("warn",f"{row['id']} 加了原文没有的开工条件：「{asked[:100]}」。请核对是否真的缺",row["id"]))
        outputs = meta(row).get("outputs")
        for name in outputs if isinstance(outputs,list) else []:
            if isinstance(name,str) and norm(Path(name).name) not in every_norm and not any(
                    p.fullmatch(Path(name).name) for p in patterns):
                found.append(issue("warn",f"{row['id']} 的产出文件名 {name} 在任务书和输入材料里都找不到，"
                                   "可能是规划起的名字；下游会按这个名字找文件，请核对",row["id"]))
    return found

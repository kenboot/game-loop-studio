"""交付目录的写权限：流程的底层机制，不交给 Loop 助手或工人自己判断。

制作阶段要把成品写进工作项的 metadata.delivery。工人在沙箱里运行，沙箱只允许写它的工作目录和明确授权的目录。
这台电脑的账户写得进（派单前 inputs.waiting 已经检查过），不等于工人的沙箱写得进。后者统一由这里负责：
- 设计流程时（apply）：从任务的交付路径推出可写的供方工作区，给制作阶段配好 workdir 和无人值守的工具权限。
  这一层由程序补齐，Loop 助手的草案里不需要、也不能写；
- 已有的 Loop 助手流程缺这一层时，调度启动时补上（upgrade_designed）；
- 启动工人时（writable_dirs）：交付目录或本次运行目录在工作目录之外，就明确授权给工人的沙箱；
- 工人仍报告交付目录拒写时，由调度判断是不是整组的问题（scheduler.group_fault），整组只问一次。"""
import os
import re
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path

from .assignments import is_review
from .store import stored_metadata

SUPPLIER = "supplier"
DESIGNED = "# 由 Loop 助手按任务书设计"
read_only_preview = ContextVar("read_only_delivery_preview",default=False)
_preview_path_cache = ContextVar("preview_path_cache",default=None)
DENIAL = ("拒绝访问","访问被拒绝","的访问被拒绝","写入被拒","拒绝写入","拒写","无权","没有权限","未授予","只读",
          "access is denied","access denied","permission denied","unauthorizedaccess","errno 13","os error 5","[winerror 5]","read-only")


def write_roots(flow):
    """{workspace key: folder} of the flow's writable, non-Git workspaces."""
    spaces = (flow or {}).get("workspaces") or {}
    return {k:Path(v["path"]) for k,v in spaces.items()
            if isinstance(v,dict) and v.get("access")=="write" and not v.get("git_write") and v.get("path")}


def producing(stage):
    """A model stage that writes the item's deliverables."""
    return (stage.get("kind")=="agent" and "produce" in stage.get("required_capabilities",[])
            and stage.get("sandbox_mode")!="read-only" and not is_review(stage))


def inside(path, root):
    try:
        return Path(path).resolve().is_relative_to(Path(root).resolve())
    except (OSError,ValueError):
        return False


def existing_ancestor(path):
    for folder in (Path(path),*Path(path).parents):
        if folder.is_dir():
            return folder
        if os.path.lexists(folder):
            return None
    return None


def inspect_path(path, check):
    """Share repeated path queries for one preview; execution always reads the current filesystem."""
    path = Path(path)
    cache = _preview_path_cache.get()
    if cache is None:
        return check(path)
    key = check,path
    if key not in cache:
        cache[key] = check(path)
    return cache[key]


@contextmanager
def preview_deliveries():
    """A simulated claim or human decision may inspect the original delivery, even on a live UI thread."""
    token = read_only_preview.set(True)
    cache = _preview_path_cache.set({})
    try:
        yield
    finally:
        _preview_path_cache.reset(cache)
        read_only_preview.reset(token)


def absolute(deliveries):
    return [Path(d) for d in deliveries if isinstance(d,str) and d.strip() and Path(d.strip()).is_absolute()]


def derive_root(deliveries, candidates=()):
    """The writable supplier folder for these delivery folders.

    The first candidate (an existing writable workspace) that holds them all; else their deepest common folder that
    exists. Never a whole drive: then None, and the pre-dispatch check names each folder that cannot be written."""
    folders = absolute(deliveries)
    for candidate in candidates:
        if candidate and Path(candidate).is_dir() and folders and all(inside(d,candidate) for d in folders):
            return Path(candidate)
    if not folders:
        return None
    try:
        common = Path(os.path.commonpath([str(d.resolve()) for d in folders]))
    except ValueError:                  # different drives
        return None
    root = existing_ancestor(common)
    if root is None or root==Path(root.anchor):
        return None
    return root


def apply(flow, root):
    """(flow, changed): the flow with a writable workspace at `root` and every producing stage working in it.

    A producing stage that already has a workdir keeps it. Producing stages also get unattended tools: a headless
    worker cannot ask anyone to approve a file write, so without it the write is refused."""
    if root is None:
        return flow,False
    root = Path(root)
    key = next((k for k,p in write_roots(flow).items() if inside(p,root) and inside(root,p)),None)
    spaces = dict(flow.get("workspaces") or {})
    changed = False
    if key is None:
        key = SUPPLIER
        n = 2
        while key in spaces:
            key,n = f"{SUPPLIER}{n}",n+1
        spaces[key] = {"path":root.as_posix(),"access":"write"}
        changed = True
    stages = []
    for stage in flow.get("stages",[]):
        if producing(stage) and not stage.get("workdir"):
            stage = {**stage,"workdir":key,"unattended_tools":True}
            changed = True
        stages.append(stage)
    if not changed:
        return flow,False
    out = {}
    for k,v in flow.items():
        if k=="workspaces":
            continue
        out[k] = stages if k=="stages" else v
        if k=="entry" and "description" not in flow or k=="description":
            out["workspaces"] = spaces
    out.setdefault("workspaces",spaces)
    return out,True


def problem(flow, stage, metadata, *, fresh=False):
    """'' when this computer's account can write the producing stage's delivery folder, else why not.

    The same check that holds an item before dispatch (inputs.waiting): asked again when a worker reports the
    folder refused, and before a stopped group resumes (`fresh`: not from the one-minute cache)."""
    if not producing(stage) or not isinstance(metadata,dict):
        return ""
    delivery = metadata.get("delivery")
    if not isinstance(delivery,str) or not delivery.strip() or not Path(delivery.strip()).is_absolute():
        return ""
    from .inputs import UNWRITABLE_PREFIX, delivery_unwritable
    error = delivery_unwritable(delivery.strip(),fresh=fresh,flow=flow)
    return UNWRITABLE_PREFIX+error if error else ""


def grant(flow, stage, metadata, cwd):
    """Folders to add to a producing worker's sandbox: the delivery folder, when it lies outside the working directory.

    A folder that does not exist yet is created only inside one of the flow's writable workspaces."""
    if not producing(stage) or not isinstance(metadata,dict):
        return []
    delivery = metadata.get("delivery")
    if not isinstance(delivery,str) or not delivery.strip() or not Path(delivery.strip()).is_absolute():
        return []
    target = Path(delivery.strip()).resolve()
    if inside(target,cwd):
        return []
    if not target.is_dir():
        if not any(inside(target,root) for root in write_roots(flow).values()):
            from .workspaces import WorkspaceBlocked
            raise WorkspaceBlocked(f"交付目录 {target} 不存在，也不在流程声明的可写工作区内")
        target.mkdir(parents=True,exist_ok=True)
    return [str(target)]


def writable_dirs(flow, stage, metadata, cwd, run_dir):
    """Every folder a writing worker's sandbox must be given besides its working directory.

    A stage works in its workspace (or the delivery folder inside it), yet the worker is also told it may write the
    run folder (probes, previews, notes). Once the working directory is not the run folder, the run folder has to be
    granted too, or the first probe there is refused."""
    if stage.get("sandbox_mode")=="read-only":
        return []
    dirs = grant(flow,stage,metadata,cwd)
    if run_dir is not None and not inside(run_dir,cwd):
        dirs.append(str(Path(run_dir).resolve()))
    return list(dict.fromkeys(dirs))


def mentioned(text, delivery):
    """Whether a worker's explanation says the item's delivery folder refused a write."""
    if not isinstance(delivery,str) or not delivery.strip():
        return False
    text = (text or "").replace("\\","/").casefold()
    folder = delivery.strip().replace("\\","/").rstrip("/").casefold()
    return folder in text and any(word in text for word in DENIAL)


def mentioned_child(text, delivery):
    """Distinguish replacing an existing output from a fresh-file folder probe."""
    if not mentioned(text, delivery):
        return False
    key = delivery.strip().replace("\\", "/").rstrip("/")
    report = text.replace("\\", "/")
    for match in re.finditer(re.escape(key) + r"/([^\s\"”'’`：:，,。）」）][^\"”'’`\r\n：:，,。）」）]*)", report, re.I):
        if any(word in report.casefold() for word in ("os.replace", "replace existing", "替换", "覆盖", "读写模式打开")):
            return True
        candidate = match[1].strip()
        # Keep quoted Windows names with spaces intact, and handle paths followed by prose.
        for name in {candidate, candidate.split(" ",1)[0]}:
            try:
                if (Path(delivery)/name).is_file():
                    return True
            except OSError:
                continue
    return False


def group_problems(db, pid, flow):
    """'EXT: why' for each unfinished item of the group whose current producing stage cannot write its delivery."""
    from .workflow import absolute_delivery, stages
    import json
    by_id = stages(flow)
    found, seen = [], {}
    for row in db.execute("""SELECT external_id,stage,metadata FROM work_items WHERE project=?
            AND status NOT IN ('DONE','FROZEN','RUNNING') ORDER BY priority,id""",(pid,)):
        stage = by_id.get(row["stage"])
        if not stage:
            continue
        try:
            metadata = absolute_delivery(flow,json.loads(row["metadata"]))
        except ValueError as exc:
            found.append(f"{row['external_id']}：{exc}")
            continue
        key = (stage["id"],str(metadata.get("delivery")))
        if key not in seen:
            seen[key] = problem(flow,stage,metadata,fresh=True)
        if seen[key]:
            found.append(f"{row['external_id']}：{seen[key]}")
    return found


def sha256(path):
    from .store import file_sha256
    return file_sha256(path)


def delivery_root(metadata):
    value = metadata.get("delivery") if isinstance(metadata,dict) else None
    if not isinstance(value,str) or not value.strip() or not Path(value.strip()).is_absolute():
        return None
    return Path(value.strip()).resolve()


RECORDS = (".md",".csv",".txt")      # notes, lists and checksums a later item in the same folder may extend
RECORD_LIMIT = 64*1024


def is_record(rel):
    return rel.lower().endswith(RECORDS) and not rel.replace("\\","/").startswith("project-review/")


def kept(old, new):
    """Whether every non-blank line of the accepted text is still there: the file was extended, not rewritten.
    Order is not compared, so a checksum list sorted again with the new files still counts."""
    have = {line.strip() for line in new.splitlines()}
    return all(line.strip() in have for line in old.splitlines() if line.strip())


def remember_accepted(db, item):
    """When an item is done, write down what was accepted: {path in its delivery folder: SHA-256}.

    Its listed outputs and the files its passed runs registered there. Later runs in a shared folder are checked
    against this (check_accepted), and a downstream item that moves these files cannot strand its dependents."""
    import json,time
    row = db.execute("SELECT metadata FROM work_items WHERE id=?",(item,)).fetchone()
    metadata = json.loads(row["metadata"] or "{}")
    root = delivery_root(metadata)
    if root is None or not root.is_dir():
        return {}
    from .delivery_gate import listed_files
    names,_ = listed_files(root,metadata.get("outputs") or [],all_matches=True)
    for (result,) in db.execute("""SELECT result FROM stage_runs WHERE item=? AND status='COMPLETED' AND verdict='PASS'
                                   AND worker IS NOT NULL""",(item,)):
        receipt = json.loads(result or "{}")
        names += [p for p in receipt.get("attachments",[]) if isinstance(p,str)]
        names += [f["target"] for f in receipt.get("publication",[])]
    accepted = {}
    texts = {}
    for name in names:
        path = (root/name).resolve() if not Path(name).is_absolute() else Path(name).resolve()
        if path.is_relative_to(root) and path.is_file():
            rel = path.relative_to(root).as_posix()
            if rel in accepted:
                continue
            accepted[rel] = sha256(path)
            if is_record(rel) and path.stat().st_size<=RECORD_LIMIT:
                try:
                    texts.setdefault(rel,path.read_text("utf-8"))
                except (OSError,UnicodeDecodeError):
                    pass
    metadata.update(accepted_files=accepted,accepted_text=texts,accepted_at=time.time())
    db.execute("UPDATE work_items SET metadata=? WHERE id=?",(json.dumps(metadata,ensure_ascii=False),item))
    return accepted


def check_accepted(db, project, root, by, now):
    """After a run in folder `root` (by item `by`), compare the done items delivering there with what they accepted.

    A file found elsewhere in the folder with the same hash was moved: the done item's record and its listed output
    follow it, so its dependents still find it. A changed or vanished file is recorded on the done item
    (changed_after_acceptance) and in the event log; the handoff report shows it."""
    from .store import transaction
    with transaction(db):
        return _check_accepted(db,project,root,by,now)


def _check_accepted(db, project, root, by, now):
    import json
    from .store import event
    if root is None or not Path(root).is_dir():
        return []
    root = Path(root).resolve()
    notes = []
    index = None
    for row in db.execute("SELECT id,external_id,metadata FROM work_items WHERE project=? AND status='DONE' AND id!=?",
                          (project,by["id"])).fetchall():
        metadata = stored_metadata(row["metadata"])
        accepted = metadata.get("accepted_files") if metadata else None
        if not isinstance(accepted,dict) or not accepted or delivery_root(metadata)!=root:
            continue
        changed = False
        texts = metadata.get("accepted_text") or {}
        for rel,digest in list(accepted.items()):
            path = root/rel
            if path.is_file() and sha256(path)==digest:
                continue
            if path.is_file() and rel in texts:
                try:
                    extended = kept(texts[rel],path.read_text("utf-8"))
                except (OSError,UnicodeDecodeError):
                    extended = False
                if extended:
                    # A shared note (rights, morning report, manifest, checksums) that kept everything accepted and added
                    # the later item's part: what SHARED_RULE asks for, not a change to the done item's work.
                    accepted[rel] = sha256(path)
                    event(db,"ACCEPTED_EXTENDED",f"{by['external_id']} 在 {row['external_id']} 已验收的 {rel} 后续写了本项内容，原有内容都在",
                          project,row["id"])
                    changed = True
                    continue
            if index is None:
                index = {}
                for candidate in root.rglob("*"):
                    if candidate.is_file() and candidate.resolve().is_relative_to(root) and candidate.stat().st_size<512*1024*1024:
                        index.setdefault(sha256(candidate),[]).append(candidate.relative_to(root).as_posix())
            matches = [name for name in index.get(digest,[]) if name not in accepted]
            if len(matches)>1:
                continue  # Keep the original fingerprint until a unique destination can be established.
            moved = matches[0] if matches else None
            if moved and moved!=rel:
                accepted[moved] = accepted.pop(rel)
                if rel in texts:
                    texts[moved] = texts.pop(rel)
                outputs = metadata.get("outputs")
                if isinstance(outputs,list):
                    metadata["outputs"] = [moved if str(o).replace("\\","/").strip("/")==rel else o for o in outputs]
                elif isinstance(outputs,str) and outputs.replace("\\","/").strip("/")==rel:
                    metadata["outputs"] = moved
                text = f"{row['external_id']} 已验收的 {rel} 被 {by['external_id']} 移到 {moved}（内容未变），登记位置已跟随"
                kind = "moved"
            else:
                text = f"{row['external_id']} 已验收的 {rel} 在验收后被 {by['external_id']} " + ("改动" if path.is_file() else "删除")
                kind = "changed" if path.is_file() else "deleted"
            metadata.setdefault("changed_after_acceptance",[]).append({"file":rel,"by":by["external_id"],"kind":kind,
                                                                       "at":now,**({"to":moved} if kind=="moved" else {})})
            if kind!="moved":
                accepted.pop(rel)       # say it once, not after every later run
            event(db,"ACCEPTED_CHANGED",text,project,row["id"])
            notes.append(text)
            changed = True
        if changed:
            metadata["accepted_files"] = accepted
            db.execute("UPDATE work_items SET metadata=? WHERE id=?",(json.dumps(metadata,ensure_ascii=False),row["id"]))
    return notes


def item_deliveries(db, pid):
    import json
    out = []
    for (metadata,) in db.execute("SELECT metadata FROM work_items WHERE project=?",(pid,)):
        try:
            out.append(json.loads(metadata).get("delivery"))
        except (ValueError,AttributeError):
            pass
    return out


def upgrade_designed(db):
    """Give flows Loop assistant designed before this layer existed their writable workspace. Returns event notes.

    Only flows the designer wrote (their first line says so) are rewritten; a hand-written flow is the person's,
    and the pre-dispatch check asks about it instead."""
    import yaml
    from .flows import activate
    from .store import event, transaction
    from .workflow import parse
    notes = []
    rows = db.execute("""SELECT p.id,p.path,v.source FROM projects p JOIN workflow_versions v ON v.id=p.active_version
                         WHERE p.archived IS NULL""").fetchall()
    for pid,path,source in rows:
        if not source.lstrip().startswith(DESIGNED):
            continue
        flow = parse(source)
        root = derive_root(item_deliveries(db,pid))
        upgraded,changed = apply(flow,root)
        if not changed:
            continue
        header = source.lstrip().splitlines()[0]
        text = header+"\n"+yaml.safe_dump(upgraded,allow_unicode=True,sort_keys=False)
        try:
            activate(db,path,source=text,write=True)
        except (ValueError,OSError) as exc:
            notes.append((pid,f"流程缺少可写的交付工作区，自动补齐暂未应用：{exc}"))
            continue
        notes.append((pid,f"流程已补齐可写的交付工作区 {root.as_posix()}，制作阶段在其中工作"))
    for pid,note in notes:
        with transaction(db):
            event(db,"WORKFLOW",note,pid)
    return [note for _,note in notes]

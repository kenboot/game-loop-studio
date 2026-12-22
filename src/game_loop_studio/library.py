"""托管项目库：客户交来的文件和做出来的交付，都放在工作台自己的文件夹里。

以前工单引用客户电脑上的任意路径（F:\\Program Files\\…），路径可能不存在、不可写、被移动，交付目录也可能没填。
类型化模板（见 work_order）的任务书改为：
- 开工前把文件「交」进来：按模板的输入槽位复制进 <数据目录>/library/<流程>/inputs/，记录内容指纹；
  原文件之后被移动或删除都不影响任务；
- 每个工作项自动获得库内交付目录 <数据目录>/library/<流程>/items/<编号>/deliverables/，按交付清单设好 outputs；
- 完成后一键导出到客户指定的位置。导出是唯一写客户磁盘的地方，写之前先试写。"""
import json
import re
import shutil
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path

from . import input_staging, work_order
from .flows import project_flow
from .store import data_dir, event, file_sha256 as digest, transaction

SAFE = re.compile(r"[^\w.\-]+",re.U)


def root(home, flow_key):
    return Path(home)/"library"/SAFE.sub("_",flow_key)


def item_folder(home, flow_key, external_id):
    return root(home,flow_key)/"items"/SAFE.sub("_",external_id)/"deliverables"


def managed(home, path):
    try:
        return Path(path).resolve().is_relative_to((Path(home)/"library").resolve())
    except (OSError,ValueError):
        return False


def expand(paths, kinds):
    """Files behind the given paths; a folder contributes every file inside it with an allowed extension."""
    from .production_boundary import asset_tree
    out = []
    for raw in paths:
        files = asset_tree(raw)
        out.extend(p for p in files if Path(raw).is_file() or not kinds or p.suffix.lower() in kinds)
    return out


def input_slot(flow, slot_id):
    slots = work_order.slots(flow)
    slot = next((s for s in slots if s["id"]==slot_id),None)
    if slot is None:
        names = "、".join(f"{s['id']}（{s.get('label',s['id'])}）" for s in slots) or "无"
        raise ValueError(f"流程「{flow['name']}」没有输入槽位 {slot_id}。可用的槽位：{names}")
    return slot


def validate_files(slot, files):
    kinds = [k.lower() for k in slot.get("kinds",[])]
    label = slot.get("label",slot["id"])
    if not files:
        raise ValueError(f"「{label}」没有可用的文件"+(f"（接受 {'、'.join(kinds)}）" if kinds else ""))
    wrong = [f.name for f in files if kinds and f.suffix.lower() not in kinds]
    if wrong:
        raise ValueError(f"「{label}」只接受 {'、'.join(kinds)}：{'、'.join(wrong[:5])}")
    if not slot.get("many") and len(files)>1:
        raise ValueError(f"「{label}」只放一个文件")


@contextmanager
def stage_inputs(db, flow, paths_by_slot):
    if not paths_by_slot:
        yield None
        return
    selected = {}
    for sid,paths in paths_by_slot.items():
        slot = input_slot(flow,sid)
        paths = [paths] if isinstance(paths,(str,Path)) else paths
        files = expand(paths,[k.lower() for k in slot.get("kinds",[])])
        validate_files(slot,files)
        selected[sid] = files
    with input_staging.workspace(db) as folder:
        staged = {}
        for index,(sid,files) in enumerate(selected.items()):
            staged[sid] = [input_staging.copy_input(path,folder/f"{index}-{n}") for n,path in enumerate(files)]
        yield folder,staged


def draft_for_inputs(db, bid):
    brief = db.execute("""SELECT b.project,b.status,p.flow_key FROM briefs b JOIN projects p ON p.id=b.project
                          WHERE b.id=?""",(bid,)).fetchone()
    if not brief:
        raise ValueError("任务书不存在")
    if brief["status"]!="DRAFT":
        raise ValueError("只能给待确认的任务书添加文件")
    return brief


def register_inputs(db, bid, prepared, *, source=""):
    """Publish all slots and refresh the draft together. Each replacement gets its own physical path."""
    if not prepared:
        return []
    from .briefs import refresh
    folder,staged = prepared
    added = []
    with transaction(db):
        brief = draft_for_inputs(db,bid)
        flow = project_flow(db,brief["project"])
        base = root(data_dir(db),brief["flow_key"])/"inputs"/f"brief-{bid}"
        pending,obsolete = [],[]
        for sid,files in staged.items():
            slot = input_slot(flow,sid)
            validate_files(slot,[f.original for f in files])
            rows = db.execute("SELECT name,path FROM library_inputs WHERE brief=? AND slot=?",(bid,sid)).fetchall()
            taken = {r["name"].casefold() for r in rows} if slot.get("many") else set()
            if not slot.get("many"):
                obsolete.extend(r["path"] for r in rows)
                db.execute("DELETE FROM library_inputs WHERE brief=? AND slot=?",(bid,sid))
            target_dir = base/sid/("upload-"+folder.name.removeprefix(".input-import-"))
            for f in files:
                name,n = f.original.name,1
                while name.casefold() in taken:
                    n += 1
                    name = f"{f.original.stem}-{n}{f.original.suffix}"
                taken.add(name.casefold())
                pending.append((sid,f,target_dir/name))
            event(db,"BRIEF",f"任务书 #{bid} 收到「{slot.get('label',sid)}」{len(files)} 个文件",brief["project"])
        directories = {path.parent for _,_,path in pending}
        if any(directory.exists() for directory in directories):
            raise ValueError("素材保存目录重名，请重新导入")
        input_staging.record(db,folder,[path for _,_,path in pending],obsolete)
        for directory in directories:
            directory.mkdir(parents=True)
        for sid,f,path in pending:
            f.staged.rename(path)
            db.execute("""INSERT INTO library_inputs(project,brief,slot,name,sha256,size,path,source,added)
                          VALUES(?,?,?,?,?,?,?,?,?)""",(brief["project"],bid,sid,path.name,f.sha256,
                          f.size,str(path),source or str(f.original),time.time()))
            added.append(str(path))
        refresh(db,bid)
    return added


def attach_many(db, bid, files, *, source=""):
    brief = draft_for_inputs(db,bid)
    with stage_inputs(db,project_flow(db,brief["project"]),files) as prepared:
        return register_inputs(db,bid,prepared,source=source)


def attach(db, bid, slot_id, paths, *, source=""):
    return attach_many(db,bid,{slot_id:paths},source=source)


def detach(db, input_id):
    from .briefs import refresh
    with input_staging.workspace(db) as folder, transaction(db):
        row = db.execute("""SELECT l.*,b.status FROM library_inputs l JOIN briefs b ON b.id=l.brief
                            WHERE l.id=?""",(input_id,)).fetchone()
        if not row:
            raise ValueError("文件不存在")
        if row["status"]!="DRAFT":
            raise ValueError("任务书已确认，文件已交给工作项使用")
        input_staging.record(db,folder,[],[row["path"]])
        db.execute("DELETE FROM library_inputs WHERE id=?",(input_id,))
        event(db,"BRIEF",f"任务书 #{row['brief']} 移除文件 {row['name']}",row["project"])
        refresh(db,row["brief"])


def brief_inputs(db, bid):
    return [dict(r) for r in db.execute("SELECT * FROM library_inputs WHERE brief=? ORDER BY slot,id",(bid,))]


def by_slot(db, bid):
    out = {}
    for row in brief_inputs(db,bid):
        out.setdefault(row["slot"],[]).append(row["path"])
    return out


def slot_problems(db, flow, bid):
    """Messages for required input slots that are still empty or whose files went missing."""
    have = by_slot(db,bid) if bid is not None else {}
    problems = []
    for slot in work_order.slots(flow):
        files = have.get(slot["id"],[])
        gone = [Path(p).name for p in files if not Path(p).is_file()]
        if gone:
            problems.append(f"「{slot.get('label',slot['id'])}」的文件已不在项目库：{'、'.join(gone)}，请重新添加")
        elif slot.get("required") and not files:
            kinds = slot.get("kinds") or []
            problems.append(f"还缺「{slot.get('label',slot['id'])}」"+(f"（{'、'.join(kinds)}）" if kinds else "")
                            +f"：添加后才能开工，命令行用 add-input <任务书编号> {slot['id']} <文件>")
    return problems


def prepare(db, flow, bid, rows):
    """Bind a typed brief's rows to the library before import: their input files, their delivery folder and the
    files that folder must end up holding."""
    if not work_order.typed(flow):
        return rows
    home = data_dir(db)
    have = by_slot(db,bid) if bid is not None else {}
    labels = {s["id"]:s.get("label",s["id"]) for s in work_order.slots(flow)}
    patterns = work_order.output_patterns(flow)
    out = []
    for row in rows:
        metadata = dict(row["metadata"])
        if have:
            metadata["input_files"] = {labels.get(k,k):v for k,v in have.items()}
            metadata["inputs"] = list(dict.fromkeys([*(metadata.get("inputs") or []),*(p for v in have.values() for p in v)]))
        if work_order.deliverables(flow) and not metadata.get("delivery"):
            folder = item_folder(home,flow["id"],row["id"])
            folder.mkdir(parents=True,exist_ok=True)
            metadata["delivery"] = str(folder)
            if patterns and "outputs" not in metadata:
                metadata["outputs"] = patterns
        out.append({**row,"metadata":metadata})
    return out


def export(db, pid, target, *, include_unfinished=False):
    """Copy finished items' library deliveries to target/<编号>/. Returns (items, files)."""
    from .inputs import delivery_unwritable
    home = data_dir(db)
    target = Path(target).resolve()
    from .production_boundary import asset_tree, check_write, game_references
    refs = game_references(project_flow(db,pid))
    check_write(target, home, refs)
    if managed(home,target):
        raise ValueError("请选择项目库之外的导出目录")
    # Validate the whole batch before even the write probe creates a destination.
    planned = {}
    items = 0
    for row in db.execute("""SELECT external_id,status,metadata FROM batch_items
                             WHERE project=? AND NOT removed_from_batch ORDER BY id""",(pid,)):
        if row["status"]!="DONE" and not include_unfinished:
            continue
        folder = json.loads(row["metadata"] or "{}").get("delivery")
        if not folder or not managed(home,folder) or not Path(folder).is_dir():
            continue
        selected = asset_tree(folder)
        for path in selected:
            dest = target/SAFE.sub("_",row["external_id"])/path.relative_to(folder)
            check_write(dest, home, refs)
            if not dest.resolve().is_relative_to(target) or managed(home,dest):
                raise ValueError(f"导出路径越界：{dest}")
            if dest in planned:
                raise ValueError(f"多件交付使用了同一导出文件名：{dest}")
            planned[dest] = path
        if selected:
            items += 1
    problem = delivery_unwritable(str(target))
    if problem:
        raise ValueError("导出位置不可写："+problem)
    for dest, path in planned.items():
        dest.parent.mkdir(parents=True,exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=dest.parent,prefix=".gls-export-",delete=False) as handle:
            temporary = Path(handle.name)
        try:
            shutil.copy2(path,temporary)
            temporary.replace(dest)
        finally:
            temporary.unlink(missing_ok=True)
    files = len(planned)
    with transaction(db):
        event(db,"EXPORT",f"已导出 {items} 项、{files} 个交付文件到 {target}",pid)
    return items,files

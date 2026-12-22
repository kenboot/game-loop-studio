import hashlib
import re
import runpy
import shutil
from pathlib import Path

import workflow_packs
from .flows import activate, project_flow
from .item_import import import_items
from .store import atomic_text, event, transaction
from .workflow import pack_file

# Keep the public distribution explicit. Extra directories are local extensions.
PUBLIC_TEMPLATES = (
    "audio_production", "game_localization", "interaction_polish", "level_layout",
    "novel_writing", "numeric_tuning", "quest_dialogue", "ui_art_landing", "ui_slicing",
)

# Content fingerprints (LF line endings) of built-in pack files as they shipped before a revision.
# An installed copy that still matches one of these was never edited and can be upgraded in place.
SHIPPED = {
    "local_demo": {"scripts/demo.py": {"42e788b41e84bdf5"}},
}

# Copies created from templates have new names and IDs. For workflow.yaml the
# fingerprint uses retitle(source, "template", "template"); comments still count.
TEMPLATE_COPIES = {
    "audio_production": {"workflow.yaml":("592c3db9ef612307","7065482e0445731b","2de873ac958ef523","ee87cd1bd8c72cde"), "prompts/integrate.md":"633ca2fb62ecd6f2",
                         "scripts/audio_check.py":"504720c2a8632de4"},
    "interaction_polish": {"workflow.yaml":"91530b913e9e1c88", "prompts/implement.md":"e3a7e55caae51e05",
                           "prompts/ux_review.md":"e6984c42a6e2d638", "scripts/run_tests.py":"befb4f7eecb76cfb"},
    "numeric_tuning": {"workflow.yaml":"4d47973f005e3143", "prompts/experience_target.md":"a9f41d099cf8e131",
                       "prompts/implement_tables.md":"1930238c5d619688",
                       "scripts/simulate.py":"c185fb9e2657b169"},
    "ui_art_landing": {"workflow.yaml":"ec4ebc83f6908ff4", "prompts/ui_build.md":"58b4db1d2442ddd3",
                       "scripts/png_check.py":"969e5904954d0a33"},
    "novel_writing": {"scripts/manuscript_check.py":"8a3bf38487e212b7"},
}

def fingerprint(path):
    return hashlib.sha256(Path(path).read_bytes().replace(b"\r\n",b"\n")).hexdigest()[:16]


def builtin(name):
    return Path(workflow_packs.__file__).parent/name


def refresh_template_copies(db, home):
    from .projects import retitle
    from .workflow import parse
    notes = []
    root = (Path(home)/"packs").resolve()
    rows = db.execute("""SELECT p.id,p.flow_key,p.path,v.source FROM projects p
                         JOIN workflow_versions v ON v.id=p.active_version""").fetchall()
    for pid,key,path,source in rows:
        if re.fullmatch(r"project_[a-f0-9]{12}",key) and Path(path).resolve()==root/key/"workflow.yaml":
            check = root/key/"scripts"/"deliverables_check.py"
            if (check.is_file() and check.resolve().is_relative_to(root/key) and fingerprint(check)=="7f0c0219122d02ae"):
                reference = Path(__file__).parent/"flow_parts"/"deliverables_check.py"
                with transaction(db):
                    atomic_text(check,reference.read_text("utf-8"))
                    note = f"已更新 {key} 的基础文件核验"
                    event(db,"PACK",note,pid)
                    notes.append(note)
        match = re.fullmatch(r"(.+)_([a-f0-9]{8})",key)
        if not match or match[1] not in TEMPLATE_COPIES or Path(path).resolve()!=root/key/"workflow.yaml":
            continue
        template = match[1]
        updated = []
        with transaction(db):
            running = {r[0] for r in db.execute("SELECT stage FROM work_items WHERE project=? AND status='RUNNING'",(pid,))}
            if running:
                # Keep a checker and its helpers on one revision throughout a running check or capture.
                if "workflow.yaml" in TEMPLATE_COPIES[template]:
                    continue
                if any(s["id"] in running and (s.get("script") or s.get("prepare_script")) for s in parse(source)["stages"]):
                    continue
            # Apply workflow.yaml first so an activate() validation error rolls back before touching helper files.
            entries = sorted(TEMPLATE_COPIES[template].items(),key=lambda kv: 0 if kv[0]=="workflow.yaml" else 1)
            planned = []
            for rel,old in entries:
                file = root/key/rel
                if not file.resolve().is_relative_to(root/key):
                    continue
                if not file.is_file():
                    if isinstance(old,tuple) and None in old:
                        planned.append((rel,file,(builtin(template)/rel).read_text("utf-8"),False))
                    continue
                if rel=="workflow.yaml":
                    normalized = retitle(source,"template","template")
                    if (hashlib.sha256(normalized.encode()).hexdigest()[:16] not in (old if isinstance(old,tuple) else (old,))
                            or file.read_text("utf-8-sig")!=source):
                        continue
                    new = retitle((builtin(template)/rel).read_text("utf-8"),key,parse(source)["name"])
                    planned.append((rel,file,new,True))
                else:
                    if fingerprint(file) not in (old if isinstance(old,tuple) else (old,)):
                        continue
                    planned.append((rel,file,(builtin(template)/rel).read_text("utf-8"),False))
            for rel,file,content,is_flow in planned:
                if is_flow:
                    activate(db,file,content,write=True,expected=source)
                else:
                    atomic_text(file,content)
                updated.append(rel)
            if updated:
                note = f"已升级任务组 {key} 的原版模板文件：" + "、".join(updated)
                event(db,"PACK",note,pid)
                notes.append(note)
    return notes


def load_pack(db, home, name):
    source = builtin(name)
    dest = Path(home)/"packs"/name
    if not (dest/"workflow.yaml").exists():
        from .production_boundary import asset_tree
        asset_tree(source)
        shutil.copytree(source,dest,dirs_exist_ok=True,ignore=shutil.ignore_patterns("__pycache__"))
    registered = db.execute("SELECT id FROM projects WHERE flow_key=?",(name,)).fetchone()
    return (registered[0] if registered else activate(db,dest/"workflow.yaml")),dest


def refresh_builtin(db, home):
    """Bring installed copies of built-in packs up to date without touching files the user changed.

    Returns notes for the event log: what was upgraded, and what was kept because it was edited."""
    notes = []
    for name in SHIPPED:
        source, dest = builtin(name), Path(home)/"packs"/name
        if not (dest/"workflow.yaml").is_file():
            continue
        updated, kept = [], []
        for path in sorted(p for p in source.rglob("*") if p.is_file() and "__pycache__" not in p.parts):
            rel = path.relative_to(source).as_posix()
            target = dest/rel
            if target.is_file():
                current = fingerprint(target)
                if current==fingerprint(path):
                    continue
                if current not in SHIPPED[name].get(rel,set()):
                    kept.append(rel)
                    continue
            target.parent.mkdir(parents=True,exist_ok=True)
            if path.suffix in {".py",".gd",".yaml",".json",".md"}:
                atomic_text(target,path.read_text("utf-8"))
            else:
                shutil.copyfile(path,target)
            updated.append(rel)
        pid = db.execute("SELECT id FROM projects WHERE flow_key=?",(name,)).fetchone()
        mine = []
        if updated:
            mine.append(f"已升级内置包 {name}：" + "、".join(updated))
        # Also retries an upgrade that was written earlier but could not be applied at that time.
        if pid and fingerprint(dest/"workflow.yaml")==fingerprint(source/"workflow.yaml"):
            try:
                activate(db,dest/"workflow.yaml")
            except ValueError as exc:
                mine.append(f"{name} 流程已写入磁盘但暂未应用：{exc}")
        if kept:
            mine.append(f"内置包 {name} 有本地修改，保留未覆盖：" + "、".join(kept))
        if pid and mine:
            with transaction(db):
                for note in mine:
                    event(db,"PACK",note,pid[0])
        notes += mine
    from .delivery_access import upgrade_designed
    # Flows the Loop assistant designed before the delivery-access layer get their writable workspace.
    return notes + refresh_template_copies(db,home) + upgrade_designed(db)


def importer(db, pid):
    """The project's declared item importer, or None."""
    row = db.execute("SELECT path FROM projects WHERE id=?",(pid,)).fetchone()
    spec = project_flow(db,pid).get("importer")
    if not row or not spec:
        return None
    return pack_file(Path(row[0]).parent,spec["script"]),spec.get("label","同步任务清单")


def sync(db, pid, **options):
    """Run the pack's importer (read_items(**options) -> rows) and merge the rows into the project."""
    found = importer(db,pid)
    if not found:
        raise ValueError("当前任务组的流程没有声明 importer，请用「导入任务书」选择 JSON 清单")
    script,_ = found
    reader = runpy.run_path(str(script)).get("read_items")
    if not callable(reader):
        raise ValueError(f"{script.name} 需要提供 read_items(**options) 函数")
    rows = reader(**{k:v for k,v in options.items() if v is not None})
    return import_items(db,pid,rows)


def sync_brief(db, pid, **options):
    """Run the importer but stop at a draft brief, so the operator reviews the rows before they land."""
    from .briefs import create
    found = importer(db,pid)
    if not found:
        raise ValueError("当前任务组的流程没有声明 importer，请用「导入任务书」选择文件")
    script,label = found
    reader = runpy.run_path(str(script)).get("read_items")
    if not callable(reader):
        raise ValueError(f"{script.name} 需要提供 read_items(**options) 函数")
    import json
    rows = reader(**{k:v for k,v in options.items() if v is not None})
    return create(db,pid,json.dumps({"title":label,"tasks":rows},ensure_ascii=False,indent=2),
                  source=label,origin="importer:"+script.name)


def demo(db, home):
    pid,_ = load_pack(db,home,"local_demo")
    import_items(db,pid,[
        {"id":"DEMO-01","title":"营地道具 · 命名检查","group":"场景道具","metadata":{"route":"pass","needs_signoff":"no"}},
        {"id":"DEMO-02","title":"背包图标 · 返修示例","group":"界面资源","metadata":{"route":"rework","needs_signoff":"no"}},
        {"id":"DEMO-03","title":"道具清单 · 人工签收","group":"交付签收","metadata":{"route":"review"},
         "depends_on":[["DEMO-01","DONE"],["DEMO-02","DONE"]]},
    ])
    return pid

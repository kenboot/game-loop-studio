"""Stage original files on the library volume and reconcile interrupted publications against SQLite."""
import hashlib
import json
import os
import re
import shutil
import sqlite3
import tempfile
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from pathlib import Path

from .store import atomic_text, data_dir, exclusive, transaction


@dataclass(frozen=True)
class InputFile:
    original: Path
    staged: Path
    sha256: str
    size: int


def copy_input(original, target):
    digest = hashlib.sha256()
    with original.open("rb") as reader, target.open("xb") as writer:
        before = os.fstat(reader.fileno())
        for block in iter(lambda: reader.read(1024 * 1024), b""):
            writer.write(block)
            digest.update(block)
        size = writer.tell()
        stamp = os.fstat(reader.fileno())
        if size != before.st_size or size != stamp.st_size or before.st_mtime_ns != stamp.st_mtime_ns:
            raise ValueError(f"复制时原文件发生变化，请在保存完成后重新导入：{original}")
    os.utime(target,ns=(stamp.st_atime_ns,stamp.st_mtime_ns))
    return InputFile(original,target,digest.hexdigest(),size)


def record(db, folder, added, replaced):
    """The journal survives a crash. The receipt commits or rolls back with the input rows."""
    paths = {"added":[str(p) for p in added],"replaced":[str(p) for p in replaced]}
    atomic_text(folder/"paths.json",json.dumps(paths,ensure_ascii=False))
    db.execute("INSERT INTO settings(key,value) VALUES(?,'1')",("input_import:"+folder.name,))


def reconcile_group(home, folder, committed):
    manifest = folder/"group.json"
    if not manifest.exists():
        return []
    name = json.loads(manifest.read_text("utf-8"))
    if not isinstance(name,str) or not re.fullmatch(r"[\w.-]+_[a-f0-9]{8}",name):
        raise ValueError("任务组暂存记录损坏")
    trash = []
    for parent in (home/"packs",home/"library"):
        target = parent/name
        marker = target/".gls-preparing"
        if not marker.is_file() or marker.read_text("utf-8")!=folder.name:
            continue
        if committed:
            marker.unlink()
        else:
            discarded = parent/(".incomplete-group-"+folder.name)
            target.rename(discarded)
            trash.append(discarded)
    return trash


def reconcile(db, folder):
    home = data_dir(db)
    key = "input_import:"+folder.name
    committed = db.execute("SELECT 1 FROM settings WHERE key=?",(key,)).fetchone()
    trash = reconcile_group(home,folder,committed)
    manifest = folder/"paths.json"
    if manifest.is_file():
        library = (home/"library").resolve()
        journal = json.loads(manifest.read_text("utf-8"))
        paths = journal.get("replaced" if committed else "added") if isinstance(journal,dict) else None
        if not isinstance(paths,list) or not all(isinstance(p,str) for p in paths):
            raise ValueError("素材导入暂存记录损坏")
        for name in paths:
            path = Path(name)
            resolved = path.resolve()
            if not resolved.is_relative_to(library):
                continue
            parts = resolved.relative_to(library).parts
            if len(parts)<5 or parts[1]!="inputs" or not parts[2].startswith("brief-"):
                continue
            if not db.execute("SELECT 1 FROM library_inputs WHERE path=?",(name,)).fetchone():
                path.unlink(missing_ok=True)
                if path.parent.name.startswith("upload-") and path.parent.is_dir() and not any(path.parent.iterdir()):
                    path.parent.rmdir()
    db.execute("DELETE FROM settings WHERE key=?",(key,))
    return trash


def retire(folder):
    trash = folder.with_name(folder.name.replace(".input-import-", ".input-trash-", 1))
    folder.rename(trash)
    return trash


def recover(db):
    """A dead process releases its lease. Live copies keep theirs for the whole import."""
    root = data_dir(db)/"library"
    if db.in_transaction or not root.is_dir():
        return
    for parent in (root,root.parent/"packs"):
        for leftover in parent.glob(".incomplete-group-.input-import-*"):
            marker = leftover/".gls-preparing"
            try:
                if marker.is_file() and marker.read_text("utf-8")==leftover.name.removeprefix(".incomplete-group-"):
                    shutil.rmtree(leftover)
            except OSError:
                continue
    for trash in root.glob(".input-trash-*"):
        # A process may have exited between retiring the directory and committing the receipt cleanup.
        with transaction(db):
            db.execute("DELETE FROM settings WHERE key=?",("input_import:"+trash.name.replace(".input-trash-",".input-import-",1),))
        shutil.rmtree(trash,ignore_errors=True)
    for folder in root.glob(".input-import-*"):
        try:
            with transaction(db):
                if not folder.is_dir():
                    continue
                with exclusive(folder/"owner.lock") as acquired:
                    if not acquired:
                        continue
                    discarded = reconcile(db,folder)
                trash = retire(folder)
            for path in [trash,*discarded]:
                shutil.rmtree(path,ignore_errors=True)
        except (OSError,ValueError,sqlite3.OperationalError):
            continue   # e.g. a viewer still has a replaced file open on Windows


@contextmanager
def workspace(db):
    root = data_dir(db)/"library"
    root.mkdir(exist_ok=True)
    with ExitStack() as owner:
        # Recovery takes this same short transaction before inspecting owner.lock.
        with transaction(db):
            folder = Path(tempfile.mkdtemp(prefix=".input-import-",dir=root))
            if not owner.enter_context(exclusive(folder/"owner.lock")):
                raise OSError("无法取得本次素材导入的文件锁")
        try:
            yield folder
        finally:
            # An enclosing caller-owned transaction can still roll back. Startup recovery resolves it.
            if not db.in_transaction:
                try:
                    with transaction(db):
                        discarded = reconcile(db,folder)
                        owner.close()
                        trash = retire(folder)
                    for path in [trash,*discarded]:
                        shutil.rmtree(path,ignore_errors=True)
                except (OSError,sqlite3.OperationalError):
                    pass

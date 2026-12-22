"""数据层底座：连接与事务、事件、编号分配和不依赖流程的小型记录操作。

本模块只依赖标准库，是核心层的最底层；需要流程定义、调度或复盘的操作放在上层模块：
flows（流程激活与生效流程）、item_import（导入工作项）、item_control（人工决定）、
reporting（工作汇报）、schema（建表、迁移与启动恢复）。"""
import hashlib
import json
import os
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path


@contextmanager
def exclusive(path):
    """Try the process-owned file lock once. Closing the handle releases it, including on process exit."""
    with path.open("a+b") as file:
        file.seek(0)
        if os.name == "nt":
            import msvcrt
            try:
                msvcrt.locking(file.fileno(),msvcrt.LK_NBLCK,1)
            except OSError:
                yield False
                return
        else:
            import fcntl
            try:
                fcntl.flock(file,fcntl.LOCK_EX|fcntl.LOCK_NB)
            except BlockingIOError:
                yield False
                return
        yield True


def connect(home):
    db = sqlite3.connect(Path(home) / "studio.db", timeout=8, isolation_level=None)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA foreign_keys=ON")
    db.execute("PRAGMA synchronous=NORMAL")
    return db


def get_setting(db, key, default=""):
    row = db.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
    return row[0] if row else default


def set_setting(db, key, value):
    db.execute("INSERT INTO settings(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
               (key, str(value)))


put = set_setting


def daemon_online(db):
    raw = get_setting(db, "daemon_seen", "")
    return bool(raw and time.time() - float(raw) < 8)


def file_sha256(path, algorithm="sha256"):
    with open(path, "rb") as stream:
        return hashlib.file_digest(stream, algorithm).hexdigest()


def data_dir(db):
    return Path(db.execute("PRAGMA database_list").fetchone()["file"]).parent


def stored_metadata(raw):
    """Read a peer item's metadata. An invalid peer can be isolated without guessing its delivery folder."""
    try:
        value = json.loads(raw or "{}")
    except (TypeError,ValueError):
        return None
    return value if isinstance(value,dict) else None


def database_busy(exc):
    if not isinstance(exc, sqlite3.OperationalError):
        return False
    code = getattr(exc,"sqlite_errorcode",None)
    if code is not None:
        return (code & 0xff) in (sqlite3.SQLITE_BUSY,sqlite3.SQLITE_LOCKED)
    return str(exc).lower() in ("database is locked","database table is locked","database is busy")


@contextmanager
def transaction(db):
    if db.in_transaction:
        db.execute("SAVEPOINT studio_nested")
        try:
            yield
        except BaseException:
            db.execute("ROLLBACK TO studio_nested")
            raise
        finally:
            db.execute("RELEASE studio_nested")
        return
    db.execute("BEGIN IMMEDIATE")
    try:
        yield
        db.commit()
    except BaseException:
        db.rollback()
        raise


def event(db, kind, message, project=None, item=None):
    db.execute("INSERT INTO events(ts,project,item,kind,message) VALUES(?,?,?,?,?)",
               (time.time(), project, item, kind, message))


def last_run_folder(runs):
    if not runs.is_dir():
        return 0
    return max((int(p.name) for p in runs.iterdir() if p.name.isascii() and p.name.isdecimal()
                and len(p.name)<=19 and int(p.name)<2**63-1),default=0)


def next_run_id(db):
    """Allocate inside the same write transaction as the new run."""
    last = db.execute("""SELECT max(CAST(value AS INTEGER),(SELECT coalesce(max(id),0) FROM stage_runs))
        FROM settings WHERE key='last_run_id'""").fetchone()[0]
    runs = data_dir(db)/"runs"
    if os.path.lexists(runs/str(last+1)):
        last = max(last,last_run_folder(runs))
    db.execute("UPDATE settings SET value=? WHERE key='last_run_id'",(last+1,))
    return last+1


def reviewed_delivery(db,item,stage=None,before=None):
    """The latest actual worker attempt in scope, if it delivered something that a human can judge."""
    row = db.execute("""SELECT id,verdict FROM stage_runs WHERE item=? AND worker IS NOT NULL
        AND (? IS NULL OR stage=?) AND (? IS NULL OR finished<=?) ORDER BY id DESC LIMIT 1""",
        (item,stage,stage,before,before)).fetchone()
    return row["id"] if row and row["verdict"] in ("PASS","NEED_HUMAN") else None


def open_decision(db, item, reason, question, status="NEED_HUMAN"):
    with transaction(db):
        now = time.time()
        db.execute("""UPDATE decisions SET resolved=?,action='superseded' WHERE item=? AND resolved IS NULL
                    AND (reason!=? OR question!=?)""",(now,item,reason,question))
        db.execute("UPDATE work_items SET status=?,summary=?,updated=? WHERE id=?", (status,question,now,item))
        db.execute("DELETE FROM rerun_requests WHERE item=?",(item,))
        db.execute("INSERT OR IGNORE INTO decisions(item,reason,question,created) VALUES(?,?,?,?)",
                   (item,reason,question,now))


def split_name(name):
    """'纸上花园 · ICON-A' -> ('纸上花园', 'ICON-A'); a name without the separator is both project and task group."""
    head,sep,tail = (name or "").partition(" · ")
    if sep and head.strip() and tail.strip():
        return head.strip(),tail.strip()
    return name,name


def group_label(name):
    return split_name(name)[1]


def set_umbrella(db, pid, umbrella):
    umbrella = (umbrella or "").strip()
    if not umbrella:
        raise ValueError("请填写项目名称")
    with transaction(db):
        db.execute("UPDATE projects SET umbrella=? WHERE id=?",(umbrella,pid))
        event(db,"PROJECT",f"任务组归入项目「{umbrella}」",pid)


def rename_umbrella(db, old, new):
    new = (new or "").strip()
    if not new:
        raise ValueError("请填写项目名称")
    with transaction(db):
        changed = db.execute("UPDATE projects SET umbrella=? WHERE umbrella=?",(new,old)).rowcount
    return changed


def atomic_text(path, text):
    import tempfile
    with tempfile.NamedTemporaryFile("w",encoding="utf-8",dir=path.parent,delete=False) as f:
        tmp = Path(f.name)
        try:
            f.write(text)
        except BaseException:
            f.close()
            tmp.unlink(missing_ok=True)
            raise
    try:
        os.replace(tmp,path)
    finally:
        tmp.unlink(missing_ok=True)


def set_item_priority(db,item,value):
    if type(value) is not int:
        raise ValueError("优先级必须是整数")
    with transaction(db):
        row = db.execute("SELECT project,external_id,priority,status FROM work_items WHERE id=?",(item,)).fetchone()
        if not row or row["status"]=="DONE":
            raise ValueError("请选择尚未完成的工作项")
        db.execute("UPDATE work_items SET priority=?,updated=? WHERE id=?",(value,time.time(),item))
        message = f"{row['external_id']} 优先级从 {row['priority']} 调整为 {value}"
        event(db,"PRIORITY",message,row["project"],item)
    return message


def reopen_archived(db, pid, reason):
    """New work for an archived task group brings it back to the selector (dispatch stays paused)."""
    with transaction(db):
        if db.execute("SELECT archived FROM projects WHERE id=?",(pid,)).fetchone()[0]:
            db.execute("UPDATE projects SET archived=NULL WHERE id=?",(pid,))
            event(db,"PROJECT",reason+"，派单保持暂停",pid)
            return True
    return False


def set_paused(db, pid, paused):
    with transaction(db):
        project = db.execute("SELECT archived FROM projects WHERE id=?",(pid,)).fetchone()
        if project is None:
            raise ValueError("这个任务组已经不存在")
        if not paused and project["archived"]:
            raise ValueError("这个任务组已归档，不能开启派单。需要继续做时先在「管理」里取消归档")
        if not paused and group_blocked(db,pid):
            raise ValueError("本组整组受阻，请先在待决定事项中复查并恢复本组派单")
        db.execute("UPDATE projects SET paused=? WHERE id=?",(int(paused),pid))
        event(db,"CONTROL","已暂停派单" if paused else "已开启派单",pid)


def group_blocked(db, pid):
    return db.execute("SELECT id FROM open_group_stops WHERE project=?",(pid,)).fetchone()


def next_due(db, override, now):
    minutes = int(db.execute("SELECT value FROM settings WHERE key='digest_interval_minutes'").fetchone()[0]) if override is None else override
    return now + minutes * 60 if minutes else None


def set_interval(db, pid, minutes):
    if minutes is not None and minutes < 0 or pid is None and minutes is None:
        raise ValueError("周期无效")
    with transaction(db):
        if pid is None:
            db.execute("UPDATE settings SET value=? WHERE key='digest_interval_minutes'",(str(minutes),))
            db.execute("UPDATE projects SET next_digest=? WHERE digest_minutes IS NULL",(next_due(db,None,time.time()),))
        else:
            db.execute("UPDATE projects SET digest_minutes=?,next_digest=? WHERE id=?",
                       (minutes,next_due(db,minutes,time.time()),pid))
        event(db,"SETTINGS","已更新汇报周期",pid)

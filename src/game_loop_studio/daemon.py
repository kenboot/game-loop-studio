import os
import signal
import time
from concurrent.futures import Future,ThreadPoolExecutor
from pathlib import Path

from . import faults, handoff
from .runner import execute
from .briefs import scan_inbox
from .health import checks,save_checks
from .run_outcome import Action, classify
from .scheduler import claim, finish, previous_attempts, recover
from .reporting import make_digest
from .schema import init, recover_background_calls
from .store import daemon_online as online, database_busy, event, exclusive, open_decision, put, transaction


def bind_windows_children():
    """Put this daemon and descendants in a kill-on-close Windows job."""
    if os.name != "nt":
        return
    import ctypes as c
    from ctypes import wintypes as w
    class Limits(c.Structure):
        _fields_ = [("per_proc",c.c_int64),("per_job",c.c_int64),("flags",w.DWORD),
                    ("min_ws",c.c_size_t),("max_ws",c.c_size_t),("active",w.DWORD),
                    ("affinity",c.c_size_t),("priority",w.DWORD),("scheduling",w.DWORD)]
    class Extended(c.Structure):
        _fields_ = [("basic",Limits),("io",c.c_uint64*6),("memory",c.c_size_t*4)]
    api = c.WinDLL("kernel32",use_last_error=True)
    api.CreateJobObjectW.restype = w.HANDLE
    handle = api.CreateJobObjectW(None,None)
    info = Extended()
    info.basic.flags = 0x2000
    if not handle or not api.SetInformationJobObject(w.HANDLE(handle),9,c.byref(info),c.sizeof(info)):
        raise c.WinError(c.get_last_error())
    if not api.AssignProcessToJobObject(w.HANDLE(handle),w.HANDLE(-1)):
        raise c.WinError(c.get_last_error())
    # The OS closes this non-inheritable handle on daemon exit.


def serve(home, drain=False, managed=False):
    """The dispatcher. It must keep running whatever happens inside: every step is isolated, an unexpected error is
    written to <data>/crash and the event log, and the loop carries on (see faults)."""
    home = Path(home)
    home.mkdir(parents=True,exist_ok=True)
    crashes = faults.CrashLog(home)

    def report(step, exc, project=None, item=None):
        path = crashes.write(step,exc)
        if path is None:
            return
        try:
            with transaction(db):
                event(db,"INTERNAL",f"调度的「{step}」步骤出错：{exc}。调度继续运行，详情见 {path}",project,item)
        except Exception:
            pass

    def guard(step, action, *args, **kwargs):
        try:
            return action(*args,**kwargs)
        except Exception as exc:
            report(step,exc)
            return None

    def abandon(job, exc):
        """`finish` itself failed: release the run and requeue the item, and stop a fault that keeps repeating."""
        report("记录回件",exc,job["item"]["project"],job["item"]["id"])
        summary = faults.INTERNAL_PREFIX+f"记录回件时出错：{exc}"
        now = time.time()
        try:
            with transaction(db):
                updated = db.execute("UPDATE stage_runs SET status='FAILED',summary=?,finished=? WHERE id=? AND status='RUNNING'",
                                     (summary,now,job["run"]))
                if not updated.rowcount:
                    return True
                db.execute("UPDATE executions SET state='FAILED',activity=?,updated=?,finished=? WHERE run=? AND finished IS NULL",
                           (summary,now,now,job["run"]))
                db.execute("DELETE FROM resource_locks WHERE run=?",(job["run"],))
                from .item_control import after_run
                if after_run(db,job["item"]["id"],now):
                    return True
                db.execute("UPDATE work_items SET status='QUEUED',summary=?,updated=? WHERE id=? AND status='RUNNING'",
                           (summary,now,job["item"]["id"]))
                recent = previous_attempts(db,job["item"]["id"],job["stage"]["id"],job["run"],"FAILED",summary)
                outcome = classify("FAILED",{"summary":summary},job["stage"]["kind"],previous=recent)
                if outcome.action is Action.ESCALATE_INTERNAL:
                    open_decision(db,job["item"]["id"],"EXEC_ERROR",summary+"（连续出现，详情见数据目录 crash 文件夹）")
            return True
        except Exception as again:
            report("释放回件",again)
            return False

    with exclusive(home/"daemon.lock") as acquired:
        if not acquired:
            return
        stopping = False
        def stop(*_):
            nonlocal stopping
            stopping = True
        signal.signal(signal.SIGTERM,stop)
        signal.signal(signal.SIGINT,stop)
        # Publish startup only once, after the writer locking the database has released it.
        db = None
        while not stopping:
            try:
                if db is None:
                    db = init(home)
                with transaction(db):
                    if not managed:
                        put(db,"daemon_stop","0")
                    put(db,"daemon_seen",time.time())
                    from .launcher import code_stamp
                    put(db,"daemon_code",code_stamp() or "")
                    event(db,"DAEMON","调度已启动")
                break
            except Exception as exc:
                if not database_busy(exc):
                    if db is not None:
                        db.close()
                    raise
                time.sleep(1)
        else:
            if db is not None:
                db.close()
            return
        guard("绑定子进程",bind_windows_children)
        recovered = False
        try:
            recover(db)
            recovered = True
        except Exception as exc:
            report("恢复中断的运行",exc)
        def learn():
            from .capabilities import learn_from_history, reclassify
            with transaction(db):
                if learn_from_history(db)+reclassify(db):
                    event(db,"WORKER","已从运行记录中学到工人做不到的事，见工人状态")
        guard("读取工人能力记录",learn)
        from .packs import refresh_builtin
        try:
            refresh_builtin(db,home)
        except Exception as exc:
            guard("记录内置包升级状态",event,db,"PACK","内置包升级检查未完成："+str(exc))
        active = {}
        retry_at = {}
        next_recovery = time.time()+5
        last_tick = 0
        next_probe = 0
        next_inbox = 0
        claim_paused_until = 0
        probe = None
        try:
            with ThreadPoolExecutor(max_workers=33) as pool:
                while True:
                    try:
                        now = time.time()
                        if now-last_tick >= 1:
                            with transaction(db):
                                put(db,"daemon_seen",now)
                                if active:
                                    db.executemany("UPDATE resource_locks SET expires=? WHERE run=?",
                                                   [(now+60,j["run"]) for j in active.values()])
                            last_tick = now
                        stopping |= db.execute("SELECT value FROM settings WHERE key='daemon_stop'").fetchone()[0]=="1"
                        if not recovered and now>=next_recovery:
                            try:
                                recover(db)
                                recovered = True
                            except Exception as exc:
                                report("恢复中断的运行",exc)
                                next_recovery = now+5
                        for future, job in list(active.items()):
                            if not future.done() or now<retry_at.get(future,0):
                                continue
                            try:
                                status,result,log = future.result()
                            except Exception as exc:
                                report("执行工作项",exc,job["item"]["project"],job["item"]["id"])
                                status,result,log = ("FAILED",{"summary":faults.INTERNAL_PREFIX+str(exc)},
                                                     home/"runs"/str(job["run"])/"output.log")
                            try:
                                finish(db,job,status,result,log)
                            except Exception as exc:
                                if database_busy(exc) or not abandon(job,exc):
                                    retry_at[future] = time.time()+2
                                    continue
                            del active[future]
                            retry_at.pop(future,None)
                            from . import consistency
                            guard("同批一致性比对",consistency.check,db,job["item"]["project"])
                            try:
                                handoff.on_progress(db,home,job["item"]["project"])   # group finished: write its handoff
                            except Exception as exc:
                                with transaction(db):
                                    event(db,"HANDOFF","交付报告没有生成："+str(exc),job["item"]["project"])
                        if not stopping:
                            if not drain and probe is None and now>=next_probe:
                                workers = [dict(w) for w in db.execute("SELECT * FROM workers")]
                                # Avoid probing unrelated providers in the background.
                                probe = pool.submit(checks,home,workers,False)
                                next_probe = now+300
                            if probe is not None and probe.done():
                                try:
                                    save_checks(db,probe.result())
                                except Exception as exc:
                                    with transaction(db):
                                        event(db,"HEALTH","环境检测未完成："+str(exc))
                                probe = None
                            if recovered and now>=claim_paused_until:
                                try:
                                    while len(active)<32 and (job:=claim(db)):
                                        try:
                                            future = pool.submit(execute,home,job)
                                        except RuntimeError as exc:
                                            future = Future()
                                            future.set_exception(exc)
                                            active[future] = job
                                            raise
                                        active[future] = job
                                except Exception as exc:
                                    report("派单",exc)
                                    claim_paused_until = now+10
                            if now>=next_inbox or (drain and not active):
                                guard("发布交付报告",handoff.publish_pending,db,home)
                            if now>=next_inbox:
                                next_inbox = now+5
                                try:
                                    recover_background_calls(db,home)
                                    scan_inbox(db,home)
                                    from .insights import create_due
                                    create_due(db)
                                except Exception as exc:
                                    with transaction(db):
                                        event(db,"BRIEF","收件箱读取失败："+str(exc))
                            for row in db.execute("SELECT id FROM projects WHERE next_digest<=?",(now,)).fetchall():
                                try:
                                    make_digest(db,home,row[0])
                                except Exception as exc:
                                    report("生成工作汇报",exc,row[0])
                                    with transaction(db):     # try again in an hour, not on every loop
                                        db.execute("UPDATE projects SET next_digest=? WHERE id=?",(now+3600,row[0]))
                        if not active and (stopping or (drain and recovered and now>=claim_paused_until)):
                            break
                    except Exception as exc:
                        report("调度循环",exc)
                        time.sleep(2)
                    time.sleep(0.25)
        finally:
            try:
                with transaction(db):
                    put(db,"daemon_seen",0)
                    event(db,"DAEMON","调度已停止")
            finally:
                db.close()

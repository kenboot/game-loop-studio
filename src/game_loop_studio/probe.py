import json
import time
import uuid
from contextlib import closing, ExitStack
from datetime import date
from pathlib import Path

from . import faults
from .assignments import capacity_text,worker_engine
from .runner import execute
from .store import connect, event, transaction

_CURRENT_ACCOUNT = object()


TOOL_FILE = "tool-check.txt"


def codex_ran_command(log):
    if not log.is_file():
        return False
    with log.open(encoding="utf-8-sig",errors="replace") as stream:
        for line in stream:
            try:
                event = json.loads(line)
            except ValueError:
                continue
            item = event.get("item") if isinstance(event,dict) else None
            if (isinstance(item,dict) and event.get("type")=="item.completed" and
                    item.get("type")=="command_execution" and item.get("exit_code")==0):
                return True
    return False


def probe_worker(home, worker_id, *, force=False,expected_account=_CURRENT_ACCOUNT,tools=False):
    """One tiny real call. `force` (connection tests) ignores the daily cap and cooldown: testing a fresh account
    is exactly what you do after the old one ran out.

    `tools` also makes the worker run a shell command and write a file, launched exactly like a real production
    stage. A plain answer only proves login; this proves the worker can work (a Codex run that lost its Windows
    sandbox setting answered fine but refused every command)."""
    folder = (Path(home)/"probes"/uuid.uuid4().hex).resolve()
    with ExitStack() as owner:
        return _probe(home,folder,worker_id,force,expected_account,tools,owner)


def recover_probes(db,home):
    from .store import exclusive
    root = (Path(home)/"probes").resolve()
    for row in db.execute("SELECT id,source_dir FROM executions WHERE run IS NULL AND finished IS NULL").fetchall():
        folder = Path(row["source_dir"]).resolve()
        lock = folder/"owner.lock"
        if folder.parent!=root or not lock.is_file():
            continue
        with exclusive(lock) as acquired:
            if acquired:
                now = time.time()
                db.execute("""UPDATE executions SET state='CANCELLED',activity='试调用进程已退出，已释放并发',
                    finished=?,updated=? WHERE id=? AND finished IS NULL""",(now,now,row["id"]))


def _probe(home,folder,worker_id,force,expected_account,tools,owner):
    from .store import exclusive
    from .scheduler import worker_roster
    with closing(connect(home)) as db, transaction(db):
        worker = db.execute("SELECT * FROM workers WHERE id=?",(worker_id,)).fetchone()
        if not worker or worker["backend"]=="script":
            raise ValueError("请选择模型工人")
        if expected_account is not _CURRENT_ACCOUNT and worker["account"]!=expected_account:
            raise ValueError("工人账号已切换，请对当前账号重新测试")
        if worker["backend"]=="gemini":
            raise ValueError("Gemini CLI 已停用，请选择 Antigravity")
        used = worker["used"] if worker["usage_day"]==date.today().isoformat() else 0
        if worker["daily_cap"] and used>=worker["daily_cap"] and not force:
            raise ValueError("已到工作台设置的每日调用上限")
        if worker["cooldown"]>time.time() and not force:
            raise ValueError("工人仍在冷却，恢复后可试调用")
        row = next(w for w in worker_roster(db,worker["backend"]) if w["id"]==worker_id)
        if row["busy"]>=row["capacity"]:
            raise ValueError(f"{row['name']} 并发已满 · {capacity_text(row)}")
        folder.mkdir(parents=True)
        if not owner.enter_context(exclusive(folder/"owner.lock")):
            raise RuntimeError("试调用目录已被占用")
        marker = "GLS-"+uuid.uuid4().hex[:8]
        if tools:
            (folder/"challenge.txt").write_text(marker,"utf-8")
            (folder/"probe.md").write_text(f"这是工作环境自检。请用命令行（shell）读取当前目录的 challenge.txt，把读到的一行文字原样写入 {TOOL_FILE}。"
                "再用命令行读回这个文件，把读出的内容原样写进 summary，verdict 返回 PASS。使用 UTF-8 文本。"
                "如果命令无法执行或文件写不进去，verdict 返回 BLOCKED，summary 写明被拒绝的原因。","utf-8")
        else:
            (folder/"probe.md").write_text("请直接返回契约中的 PASS，summary 必须原样写 "+marker+
                "。其他字段留空字符串、数组和对象。无需使用任何工具或读取文件。","utf-8")
        now = time.time()
        probe_execution = db.execute("""INSERT INTO executions(worker,backend,model,started,updated,activity,source_dir)
            VALUES(?,?,?,?,?,?,?)""",(worker_id,worker["backend"],worker["model"],now,now,"准备试调用",str(folder))).lastrowid
        db.execute("UPDATE workers SET used=?,usage_day=? WHERE id=?",(used+1,date.today().isoformat(),worker_id))
    stage = {"id":"probe","kind":"agent","prompt_file":"probe.md","sandbox_mode":"read-only","timeout_sec":120}
    if tools:
        stage.update(sandbox_mode="workspace-write",unattended_tools=True,timeout_sec=300)
    item = dict(id=None,external_id="CLI",title="真实调用验证",metadata={},stage="probe",reworks={},feedback="",
                summary="",previous_result={},path=str(folder/"probe.md"))
    job = dict(run=None,probe_execution=probe_execution,probe_dir=folder,worker=dict(worker),flow={},stage=stage,item=item,attempt=1)
    state,result,log = execute(home,job)
    problem = ""
    if state=="COMPLETED":
        written = folder/TOOL_FILE
        if tools and (not written.is_file() or written.read_text("utf-8-sig",errors="replace").strip()!=marker):
            problem = "工人能应答，但没能用命令行写文件："+str(result.get("summary",""))[:300]
        elif tools and worker_engine(worker["backend"])=="codex" and not codex_ran_command(folder/"output.log"):
            problem = "测试文件已写入，但工人没有成功执行命令的记录"
        elif result.get("verdict")!="PASS" or marker not in str(result.get("summary","")):
            problem = "模型已应答，回件未通过本次校验"
    with closing(connect(home)) as db, transaction(db):
        if problem:
            state,result = "FAILED",{"summary":problem}
            db.execute("UPDATE executions SET state=?,activity=? WHERE id=?",(state,problem,probe_execution))
        event(db,"PROBE",worker["name"]+" · "+state)
        if state=="COMPLETED" and tools:
            restore(db,worker_id,worker["error"])     # a working tool call proves the environment fault is gone
    return state,result,log


def restore(db, worker_id, tested_error):
    """A passing tool test (connection test, preflight) ends an environment-fault rest at once, unless the worker's
    error changed while the test ran."""
    if not faults.is_environment_error(tested_error):
        return False
    changed = db.execute("UPDATE workers SET error='',cooldown=0 WHERE id=? AND error=?",(worker_id,tested_error)).rowcount
    if changed:
        name = db.execute("SELECT name FROM workers WHERE id=?",(worker_id,)).fetchone()[0]
        event(db,"WORKER",f"{name} 工具自检通过，已恢复接单")
    return bool(changed)

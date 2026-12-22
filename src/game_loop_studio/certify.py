"""认证回放：模板进客户版之前，用一份标准样例把整条流程真实地跑一遍。

每个可认证的模板带一个 certification/ 文件夹：
- sample.json    样例需求：title、requirement、tasks（拆解结果，等同 AI 拆出来的任务书）、inputs（槽位 → 样例文件）、answers；
- replies.json   录制好的模型回件：{工作项编号: {阶段 id: [第 1 次回件, 第 2 次回件, …]}}。回件里的 files 由回放生成
                 （wav 按给定时长、响度合成正弦波，text 原样写入），写进这一件的交付目录，和真实工人一样；
- expected.json  合格线：全部完成、一次通过率下限、找人次数上限、单件最多运行次数、每件的预期（是否返修过）。

回放走的是真实的那一套：客户版开批（customer.start / launch，去掉中途签收）、真实调度（claim / finish / 返修路由 /
开工闸门）、模板自己的校验脚本（真的运行）、同批一致性比对、交付报告。只有模型的回答换成录制的回件。
不达标就不能发布：build-installer 会先跑认证。"""
import json
import math
import shutil
import struct
import tempfile
import time
import wave
from contextlib import closing
from pathlib import Path

STEP_LIMIT = 400
REPLAY_WORKERS = (("认证回放·制作","codex",'["produce"]'),("认证回放·复核","agy",'["review"]'))


def certifiable():
    """Templates declared for the customer edition, including ones with a broken fixture."""
    from . import customer
    return [t["key"] for t in customer.templates()]


def tone(path, seconds=1.0, amplitude=0.12, freq=440.0, channels=1, rate=48000):
    """A clean sine wave: starts at a zero crossing, so no head silence and no click."""
    path.parent.mkdir(parents=True,exist_ok=True)
    frames = int(rate*seconds)
    peak = int(32767*min(max(amplitude,0.0),1.0))
    with wave.open(str(path),"wb") as out:
        out.setnchannels(channels)
        out.setsampwidth(2)
        out.setframerate(rate)
        data = bytearray()
        for n in range(frames):
            value = int(peak*math.sin(2*math.pi*freq*n/rate))
            data += struct.pack("<h",value)*channels
        out.writeframes(bytes(data))
    return path


def png(path, width=32, height=32, alpha=True, color=(200,120,40)):
    """A flat-colour PNG (RGBA when alpha) written with the standard library."""
    import zlib
    path.parent.mkdir(parents=True,exist_ok=True)
    pixel = bytes(color)+(b"\xff" if alpha else b"")
    raw = b"".join(b"\x00"+pixel*width for _ in range(height))
    def chunk(kind, body):
        return struct.pack(">I",len(body))+kind+body+struct.pack(">I",zlib.crc32(kind+body)&0xffffffff)
    header = struct.pack(">IIBBBBB",width,height,8,6 if alpha else 2,0,0,0)
    path.write_bytes(b"\x89PNG\r\n\x1a\n"+chunk(b"IHDR",header)+chunk(b"IDAT",zlib.compress(raw,9))+chunk(b"IEND",b""))
    return path


def write_files(folder, files):
    written = []
    for name,spec in (files or {}).items():
        target = (folder/name).resolve()
        if not target.is_relative_to(folder.resolve()):
            raise ValueError(f"回件文件名越界：{name}")
        if "wav" in spec:
            tone(target,**spec["wav"])
        elif "png" in spec:
            png(target,**{k:(tuple(v) if k=="color" else v) for k,v in spec["png"].items()})
        elif "json" in spec:
            target.parent.mkdir(parents=True,exist_ok=True)
            target.write_text(json.dumps(spec["json"],ensure_ascii=False,indent=2),"utf-8")
        else:
            target.parent.mkdir(parents=True,exist_ok=True)
            target.write_text(str(spec.get("text","")),"utf-8")
        written.append(str(target))
    return written


def replay(db, job, replies, folder):
    """The recorded reply for this item, stage and attempt; its files are written like a worker would."""
    i,stage = job["item"],job["stage"]
    earlier = db.execute("SELECT count(*) FROM stage_runs WHERE item=? AND stage=? AND id<?",
                         (i["id"],stage["id"],job["run"])).fetchone()[0]
    answers = (replies.get(i["external_id"]) or {}).get(stage["id"])
    if not isinstance(answers,list) or earlier>=len(answers) or not isinstance(answers[earlier],dict):
        raise ValueError(f"{i['external_id']} 的 {stage['id']} 第 {earlier+1} 轮缺少录制回件")
    reply = dict(answers[earlier])
    delivery = Path(i["metadata"].get("delivery") or folder)
    attachments = write_files(delivery,reply.pop("files",{}))
    return {"feedback":"","metrics":{},"notes_for_context":"",**reply,"attachments":[*reply.get("attachments",[]),*attachments]}


def certify(key, progress=lambda text:None):
    """Replay one template's sample. Returns {'template','passed','problems','quality','items','runs'}."""
    try:
        return _certify(key,progress)
    except (OSError,ValueError,KeyError) as exc:
        return report(key,[f"认证失败：{exc}"],{},[],0)


def _certify(key, progress):
    from . import briefs, consistency, customer, handoff, metrics, projects, runner, schema
    from .scheduler import claim, finish
    template = next((t for t in projects.templates() if t["key"]==key),None)
    if template is None:
        raise ValueError(f"没有名为 {key} 的模板")
    cert = template["folder"]/"certification"
    sample = json.loads((cert/"sample.json").read_text("utf-8"))
    replies = json.loads((cert/"replies.json").read_text("utf-8"))
    expected = json.loads((cert/"expected.json").read_text("utf-8"))
    if not all(isinstance(doc,dict) for doc in (sample,replies,expected)):
        raise ValueError("sample.json、replies.json、expected.json 应为 JSON 对象")
    home = Path(tempfile.mkdtemp(prefix=f"gls-cert-{key}-"))
    problems = []
    try:
        with closing(schema.init(home)) as db:
            db.execute("UPDATE workers SET role='DISABLED'")
            db.execute("UPDATE workers SET role='PRIMARY',cooldown=0,auth_error=0 WHERE backend='script'")
            for name,backend,tags in REPLAY_WORKERS:
                db.execute("""INSERT INTO workers(name,backend,role,priority,capacity,tags) VALUES(?,?,'PRIMARY',100,8,?)""",
                           (name,backend,tags))
            files = {slot:[str(cert/p) for p in paths] for slot,paths in (sample.get("inputs") or {}).items()}
            pid,bid = customer.start(db,home,key,sample.get("title","认证样例"),sample["requirement"],files)
            briefs.revise(db,bid,json.dumps({"title":sample.get("title","认证样例"),"tasks":sample["tasks"]},ensure_ascii=False))
            pending = customer.questions(db,bid)
            if pending["errors"]:
                problems += [f"样例拆解不合格：{t} {m}" for t,m in pending["errors"]]
                return report(key,problems,{},[],0)
            customer.launch(db,bid,sample.get("answers") or {})
            db.execute("UPDATE projects SET paused=1 WHERE id!=?",(pid,))      # only the sample batch runs
            progress(f"{template['name']}：{pending['items']} 件开始回放")
            steps,now = 0,time.time()
            while steps<STEP_LIMIT and (job:=claim(db,now)):
                steps += 1
                if job["stage"]["kind"]=="script":
                    status,result,log = runner.execute(home,job)       # the template's own check, for real
                else:
                    folder = home/"replay"/str(job["run"])
                    folder.mkdir(parents=True,exist_ok=True)
                    try:
                        result = replay(db,job,replies,folder)
                    except ValueError as exc:
                        problems.append(str(exc))
                        break
                    status,log = "COMPLETED","certification replay"
                if status!="COMPLETED" and job["stage"]["kind"]=="script":
                    problems.append(f"{job['item']['external_id']} 的「{job['stage'].get('name')}」没有运行起来："
                                    f"{str(result.get('summary',''))[:200]}")
                finish(db,job,status,result,log,now)
                consistency.check(db,pid)
                handoff.on_progress(db,home,pid)
                now += 1
            if steps>=STEP_LIMIT:
                problems.append(f"回放超过 {STEP_LIMIT} 步仍未结束，流程可能在返修里打转")
            items = [dict(r) for r in db.execute("SELECT id,external_id,title,stage,status,summary FROM work_items WHERE project=?",(pid,))]
            runs = {r["external_id"]:db.execute("SELECT count(*) FROM stage_runs WHERE item=?",(r["id"],)).fetchone()[0] for r in items}
            reworked = {r[0] for r in db.execute("""SELECT DISTINCT i.external_id FROM stage_runs s JOIN work_items i ON i.id=s.item
                                                    WHERE i.project=? AND s.verdict='REWORK'""",(pid,))}
            for r in items:
                if r["status"]!="DONE":
                    problems.append(f"{r['external_id']} 没有完成（{r['stage']} · {r['status']}）：{r['summary'][:160]}")
            acts = metrics.interventions(db,pid,0,now+1)        # the same count the work report shows
            asked = acts["business"]+acts["needless"]
            if asked>expected.get("max_human_stops",0):
                problems.append(f"中途找人 {asked} 次，上限 {expected.get('max_human_stops',0)} 次")
            quality = metrics.quality(db,pid,0,now+1)          # the replay runs on its own clock
            floor = expected.get("first_pass_min")
            if floor is not None and quality.get("items") and quality["first_pass"]<floor:
                problems.append(f"一次通过率 {quality['first_pass']:.0%}，合格线 {floor:.0%}")
            limit = expected.get("max_runs_per_item")
            for ext,count in runs.items():
                if limit and count>limit:
                    problems.append(f"{ext} 运行了 {count} 次，上限 {limit} 次")
            for ext,want in (expected.get("items") or {}).items():
                if ext not in runs:
                    problems.append(f"缺少预期工作项 {ext}")
                elif "reworked" in want and (ext in reworked)!=want["reworked"]:
                    problems.append(f"{ext} 预期{'应' if want['reworked'] else '不应'}返修，实际{'返修了' if ext in reworked else '没有返修'}")
            if not (handoff.project_folder(db,home,pid)/"handoff.md").is_file():
                problems.append("没有生成交付报告")
            return report(key,problems,quality,items,steps,runs)
    finally:
        shutil.rmtree(home,ignore_errors=True)


def report(key, problems, quality, items, steps, runs=None):
    return {"template":key,"passed":not problems,"problems":problems,"quality":quality,
            "items":len(items),"done":sum(1 for i in items if i["status"]=="DONE"),"steps":steps,"runs":runs or {}}


def certify_all(keys=None, progress=lambda text:None):
    keys = keys or certifiable()
    if not keys:
        raise ValueError("客户版没有可认证的模板，请检查流程包是否完整")
    return [certify(k,progress) for k in keys]


def text(results):
    lines = []
    for r in results:
        q = r["quality"] or {}
        head = f"{'通过' if r['passed'] else '未通过'} · {r['template']}：完成 {r.get('done',0)}/{r['items']} 件"
        if q.get("items"):
            head += f"，一次通过率 {q['first_pass']:.0%}"
        lines.append(head)
        lines += [f"  · {p}" for p in r["problems"]]
    return "\n".join(lines)

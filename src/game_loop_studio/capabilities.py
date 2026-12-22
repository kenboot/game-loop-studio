"""工人能力缺口：工人本身做不了某类工作（听不了音频、看不了图像），这不是运行环境故障。

环境故障会让工人暂停接单，等它恢复；能力缺口不会自己恢复，也不影响这个工人做别的事。所以：
- 本项立刻换一个工人接手本阶段，不暂缓这个工人；
- 缺口记在工作台里（不属于某个任务组），以后任何任务组里需要这种能力的阶段，只要还有别的工人能接，就不派给它；
- 没有别的工人能接时才请人决定。

一个阶段是否需要某种能力，看两处：阶段名称和提示词里有没有这类工作（「试听」「目视」），工作项本身是不是这类素材
（音频、图像）。两处都有才算需要。说不清是哪种能力的缺口，只对同名阶段生效。"""
import json
import re
import time
from pathlib import Path

PREFIX = "能力不足："
KEEP_DAYS = 60            # a model update may add the ability; the record then lapses by itself

# key: (给人看的名称, 工人回答里的特征, 阶段需要它的迹象, 工作项是这类素材的迹象)
KINDS = {
    "listen_audio": ("收听音频",
                     ("do not support audio input","does not support audio","audio input is not supported",
                      "cannot listen to audio","can't listen to audio","不支持音频输入","无法收听","听不了","不能收听"),
                     ("试听","听感","听审","收听","监听","音色","listen"),
                     (".wav",".ogg",".mp3",".flac","音效","音频","录音","sfx")),
    "view_image": ("查看图像",
                   ("do not support image input","does not support image input","image input is not supported",
                    "cannot view images","can't view images","不支持图像输入","无法查看图片","无法查看图像","看不了图"),
                   ("目视","看图","观感","视觉效果","画面","预览图","可见穿模","截图","look at"),
                   (".png",".jpg",".jpeg",".webp",".tga","贴图","图像","截图","画面")),
}
# Words that, after the 能力不足 prefix, name the kind in the worker's own wording (Example: Codex wrote
# "当前会话无法直接试听音频", which named no listed phrase and was kept as an unknown gap).
SAID = {"listen_audio":("音频","试听","听感","收听","聆听","听不","听取","listen","audio"),
        "view_image":("图像","图片","画面","贴图","截图","看不到","看不了","目视","image")}

RULE = ("能力不足（所有阶段都按这条执行）：如果本阶段要用到你本身不具备的能力（例如收听音频、查看图像）——不是命令或程序出错——"
        "返回 BLOCKED，summary 以「"+PREFIX+"」开头，写明缺哪种能力、本阶段哪一步用得到它。工作台会换一个具备这种能力的工人接手，"
        "以后需要这种能力的阶段也不再派给你。不要写成环境故障，也不要据此判断交付不合格。")


def label(capability):
    kind = KINDS.get(capability)
    return kind[0] if kind else capability.partition(":")[2] or capability


def cannot(capability):
    """「不能收听音频」, or for a gap of a kind not listed the worker's own words: 「做不到：……」."""
    return "不能"+label(capability) if capability in KINDS else "做不到："+label(capability)


def detect(summary, feedback=""):
    """The capability a BLOCKED or NEED_HUMAN answer says the worker lacks: a KINDS key, "other:<words>" for one the
    worker named that is not listed, or "" when the answer is about something else."""
    summary = (summary or "").strip()
    text = (summary+"\n"+(feedback or "")).casefold()
    for key,(_,signs,_,_) in KINDS.items():
        if any(sign in text for sign in signs):
            return key
    if summary.startswith(PREFIX):
        said = summary[len(PREFIX):].casefold()
        for key,(name,_,_,_) in KINDS.items():
            if name in said or any(word in said for word in SAID[key]):
                return key
        words = re.split(r"[，。；,.;：:\n]",summary[len(PREFIX):].strip())[0].strip()[:40]
        return "other:"+(words or "未说明")
    return ""


def _field(item, key):
    try:
        return item[key]
    except (KeyError,IndexError):
        return None


def _stage_text(stage, item):
    text = str(stage.get("name",""))
    prompt = stage.get("prompt_file")
    path = _field(item,"path")
    if prompt and path:
        try:
            text += "\n"+(Path(path).parent/prompt).read_text("utf-8")
        except OSError:
            pass
    return text.casefold()


def _item_text(item):
    metadata = item["metadata"] if isinstance(item["metadata"],dict) else json.loads(item["metadata"] or "{}")
    parts = [str(_field(item,"title") or "")]
    parts += [json.dumps(metadata.get(k,""),ensure_ascii=False) for k in ("outputs","instruction","acceptance")]
    return "\n".join(parts).casefold()


def needs(stage, item):
    """The KINDS this stage needs for this item. The work is asked for in two places: the stage (name, prompt) and
    the item itself — an order that says 「逐条试听」 asks every agent stage on it to listen, even when the stage prompt
    is generic (Example: 「制作核心素材」 had no listening words, so Codex was sent there and could not do it)."""
    if stage.get("kind")!="agent":
        return set()
    stage_text, item_text = _stage_text(stage,item), _item_text(item)
    return {key for key,(_,_,stage_signs,item_signs) in KINDS.items()
            if any(s in stage_text or s in item_text for s in stage_signs) and any(s in item_text for s in item_signs)}


def limits(db, now=None):
    """{worker id: [record, ...]} of the gaps still on record."""
    now = time.time() if now is None else now
    found = {}
    for row in db.execute("SELECT * FROM worker_limits WHERE created>=?",(now-KEEP_DAYS*86400,)):
        found.setdefault(row["worker"],[]).append(dict(row))
    return found


def applies(records, stage, item):
    """The first record that keeps this worker off this stage for this item, or None."""
    if not records or stage.get("kind")!="agent":
        return None
    needed = None
    for record in records:
        if record["stage_name"] and record["stage_name"]==stage.get("name") and record["project"]==item["project"]:
            return record          # the very stage it said it could not do
        if record["capability"] in KINDS:
            needed = needs(stage,item) if needed is None else needed
            if record["capability"] in needed:
                return record
        elif record["stage_name"]==stage.get("name"):
            return record          # a gap of a kind not listed: same-named stages only
    return None


def record(db, worker, capability, detail, stage, item, now=None):
    now = time.time() if now is None else now
    db.execute("""INSERT OR REPLACE INTO worker_limits(worker,capability,stage_name,detail,project,item,created)
                  VALUES(?,?,?,?,?,?,?)""",(worker["id"],capability,stage.get("name",""),(detail or "")[:400],
                                            item["project"],item["id"],now))


def forget(db, worker_id, capability=None):
    if capability is None:
        return db.execute("DELETE FROM worker_limits WHERE worker=?",(worker_id,)).rowcount
    return db.execute("DELETE FROM worker_limits WHERE worker=? AND capability=?",(worker_id,capability)).rowcount


def describe(db, worker_id, now=None):
    """One line per gap, for the worker's status text."""
    lines = []
    for r in limits(db,now).get(worker_id,[]):
        where = db.execute("SELECT p.name,i.external_id FROM work_items i JOIN projects p ON p.id=i.project WHERE i.id=?",
                           (r["item"],)).fetchone()
        place = f"{where[0]} · {where[1]} 「{r['stage_name']}」" if where else f"「{r['stage_name']}」"
        lines.append(f"{cannot(r['capability'])}（{time.strftime('%m-%d',time.localtime(r['created']))} {place} 报告）")
    return lines


def reclassify(db):
    """Gaps kept as an unknown kind whose words now name a listed one (the words a worker uses keep growing). Runs at
    every dispatcher start; returns how many were updated."""
    changed = 0
    for r in db.execute("SELECT * FROM worker_limits WHERE capability LIKE 'other:%'").fetchall():
        kind = detect(PREFIX+r["capability"][len("other:"):],"")
        if kind not in KINDS:
            kind = detect(r["detail"],"")
        if kind in KINDS:
            db.execute("""INSERT OR REPLACE INTO worker_limits(worker,capability,stage_name,detail,project,item,created)
                          VALUES(?,?,?,?,?,?,?)""",(r["worker"],kind,r["stage_name"],r["detail"],r["project"],r["item"],
                                                   r["created"]))
            db.execute("DELETE FROM worker_limits WHERE worker=? AND capability=? AND stage_name=?",
                       (r["worker"],r["capability"],r["stage_name"]))
            changed += 1
    return changed


def learn_from_history(db):
    """Once: the gaps workers reported before this record existed (Example: Codex "does not support audio input",
    answered as an environment fault). Later gaps are recorded as they happen; a gap a person cleared stays cleared."""
    if db.execute("SELECT 1 FROM settings WHERE key='capability_history_learned'").fetchone():
        return 0
    from .flows import project_flow
    from .workflow import stages
    names, added = {}, 0
    rows = db.execute("""SELECT r.item,r.stage,r.worker,r.summary,r.result,r.finished,i.project FROM stage_runs r
        JOIN work_items i ON i.id=r.item WHERE r.status='COMPLETED' AND r.verdict IN ('BLOCKED','NEED_HUMAN')
        AND r.worker IS NOT NULL AND r.finished>=?""",(time.time()-KEEP_DAYS*86400,)).fetchall()
    for r in rows:
        try:
            feedback = json.loads(r["result"] or "{}").get("feedback","")
        except ValueError:
            feedback = ""
        gap = detect(r["summary"],feedback)
        if not gap:
            continue
        if r["project"] not in names:
            try:
                names[r["project"]] = {sid:s.get("name",sid) for sid,s in stages(project_flow(db,r["project"])).items()}
            except ValueError:
                names[r["project"]] = {}
        added += db.execute("""INSERT OR IGNORE INTO worker_limits(worker,capability,stage_name,detail,project,item,created)
            VALUES(?,?,?,?,?,?,?)""",(r["worker"],gap,names[r["project"]].get(r["stage"],r["stage"]),(r["summary"] or "")[:400],
                                     r["project"],r["item"],r["finished"])).rowcount
    db.execute("INSERT OR REPLACE INTO settings(key,value) VALUES('capability_history_learned','1')")
    return added

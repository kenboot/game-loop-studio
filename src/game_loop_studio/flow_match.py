"""任务书导入后，判断哪套流程适合它：当前任务组的流程、内置模板、还是其他任务组用过的流程。

不调用模型、零额度：把每套流程的名称、说明、阶段、能力、规划提示和示例任务书做成词袋（中文按两字切分，英文按单词），
与任务书比对 TF-IDF 余弦相似度。所有流程都会写到的词（任务、交付、验收……）权重自然很低，
真正区分领域的词（音效、贴图、章节、关卡……）决定结果。

结论三选一：
- fits    当前流程合适，照常确认；
- switch  另一套流程明显更合适（任务组还是空白流程时，只要有一套够格就建议）；
- design  没有一套够格，建议让 Loop 助手按任务书设计新流程。"""
import json
import math
import re
from collections import Counter
from pathlib import Path

from . import projects,store
from .workflow import parse

GOOD = 0.12          # similarity at which a flow is a real candidate (calibrated on the bundled example briefs)
MARGIN = 0.05        # how much better another flow must be before we suggest leaving the current one
WEAK = 0.06          # below this even the group's own flow has nothing in common with the brief
WORD = re.compile(r"[A-Za-z][A-Za-z0-9_]{2,}")
CJK = re.compile(r"[一-鿿]+")
STOP = {"the","and","for","with","json","yaml","md","png","metadata","item","stage","path","run","dir","verdict",
        "pass","rework","summary","feedback","attachments","true","false","none"}


def tokens(text):
    text = str(text or "")[:40000]
    found = [w.lower() for w in WORD.findall(text) if w.lower() not in STOP]
    for run in CJK.findall(text):
        found.extend(run[i:i+2] for i in range(len(run)-1))
    return Counter(found)


def is_starter(flow):
    """The two-stage flow a blank task group starts with: it fits everything, so it fits nothing in particular."""
    return [s["id"] for s in flow.get("stages",[])]==["produce","review","done"]


def signature(flow):
    return tuple(s["id"] for s in flow.get("stages",[]))


def flow_text(flow, base):
    parts = [flow.get("name",""),flow.get("description","")]
    parts += [s.get("name","") for s in flow.get("stages",[])]
    parts += [s.get("question","") for s in flow.get("stages",[])]
    parts += list((flow.get("capabilities") or {}).values())
    if base:
        base = Path(base)
        planning = (flow.get("planning") or {}).get("prompt_file")
        for name in ([planning] if planning else [])+["example_brief.json"]:
            try:
                parts.append((base/name).read_text("utf-8-sig")[:6000])
            except (OSError,TypeError):
                pass
    return "\n".join(str(p) for p in parts if p)


def catalog(db, exclude=None):
    """Every flow a task group could run: templates first, then flows other task groups made their own."""
    found = []
    for t in projects.templates():
        flow = parse((t["folder"]/"workflow.yaml").read_text("utf-8-sig"))
        found.append({"source":("template",t["key"]),"label":f"模板 · {t['name']}","name":t["name"],
                      "flow":flow,"text":flow_text(flow,t["folder"])})
    templates = {t["key"] for t in projects.templates()}
    for row in db.execute("""SELECT p.id,p.name,p.flow_key,p.path,v.source FROM projects p
                             JOIN workflow_versions v ON v.id=p.active_version ORDER BY p.id""").fetchall():
        if row["id"]==exclude or row["flow_key"] in templates:
            continue
        flow = parse(row["source"])
        if is_starter(flow):
            continue
        found.append({"source":("copy",row["id"]),"label":f"复制任务组流程 · {store.group_label(row['name'])}（#{row['id']}）",
                      "name":store.group_label(row["name"]),"flow":flow,"text":flow_text(flow,Path(row["path"]).parent)})
    return found


def similarity(query, docs):
    """Cosine similarity of the query against each doc, TF-IDF weighted over this set of docs."""
    bags = [tokens(d) for d in docs]
    n = len(bags)
    df = Counter(t for bag in bags for t in bag)
    idf = {t:math.log((n+1)/(c+0.5)) for t,c in df.items()}
    def vector(bag):
        return {t:(1+math.log(c))*idf[t] for t,c in bag.items() if t in idf and idf[t]>0}
    q = vector(tokens(query))
    qn = math.sqrt(sum(v*v for v in q.values())) or 1
    scores = []
    for bag in bags:
        d = vector(bag)
        dn = math.sqrt(sum(v*v for v in d.values())) or 1
        scores.append(sum(v*d.get(t,0) for t,v in q.items())/(qn*dn))
    return scores


def brief_text(raw, plan=None):
    text = raw or ""
    for task in plan or []:
        text += "\n"+" ".join(str(task.get(k,"")) for k in ("title","instruction","group"))
    return text


def suggest(db, pid, raw, plan=None):
    """{"verdict": fits|switch|design, "current": score|None, "starter": bool, "ranked": [candidates with score]}."""
    row = db.execute("""SELECT p.path,v.source FROM projects p JOIN workflow_versions v ON v.id=p.active_version
                        WHERE p.id=?""",(pid,)).fetchone()
    current = parse(row["source"])
    starter = is_starter(current)
    candidates = catalog(db,exclude=pid)
    docs = [c["text"] for c in candidates]+[flow_text(current,Path(row["path"]).parent)]
    scores = similarity(brief_text(raw,plan),docs)
    for c,score in zip(candidates,scores):
        c["score"] = round(score,3)
    mine = None if starter else round(scores[-1],3)
    if not starter:
        # The group runs a copy of one of the candidates (same stages): that candidate's score is its own.
        same = [c for c in candidates if signature(c["flow"])==signature(current)]
        mine = max([mine]+[c["score"] for c in same])
        candidates = [c for c in candidates if c not in same]
    ranked = sorted(candidates,key=lambda c:-c["score"])
    best = ranked[0] if ranked else None
    good = bool(best) and best["score"]>=GOOD
    if good and (starter or best["score"]>(mine or 0)+MARGIN and (mine or 0)<GOOD):
        verdict = "switch"
    elif starter or (mine or 0)<WEAK:
        verdict = "design"
    else:
        verdict = "fits"
    return {"verdict":verdict,"current":mine,"starter":starter,"current_name":current.get("name",""),
            "ranked":[{k:c[k] for k in ("source","label","name","score")} for c in ranked[:4]]}


def explain(result):
    """One sentence for the brief preview."""
    best = result["ranked"][0] if result["ranked"] else None
    if result["verdict"]=="switch":
        why = "本任务组的流程还没定（只有占位的制作 → 人工签收）" if result["starter"] else f"当前流程匹配度 {result['current']:.0%}"
        return f"{why}，这份任务书更像「{best['name']}」（匹配度 {best['score']:.0%}）"
    if result["verdict"]=="design":
        top = f"最接近的是「{best['name']}」，匹配度只有 {best['score']:.0%}" if best else "没有可参考的流程"
        lead = "本任务组的流程还没定" if result["starter"] else f"当前流程匹配度只有 {(result['current'] or 0):.0%}"
        return f"{lead}，{top}。可以让 Loop 助手按任务书设计一套流程"
    return f"当前流程「{result['current_name']}」与任务书相符（匹配度 {result['current']:.0%}）"


def encode(result):
    return json.dumps(result,ensure_ascii=False)

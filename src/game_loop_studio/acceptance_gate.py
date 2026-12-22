"""开工闸门：有复核阶段的流程，工作项必须先有验收标准才能派出去。

复核工人只能拿验收标准判断「做得对不对」。没有标准时，它们只能每个阶段都来问人。
所以标准要在开工前就齐：任务书确认时缺标准不能入队；从清单同步、手工新建进来的工作项缺标准时不派单，任务板提示「补齐验收标准」，
由 Loop 助手按工单和原稿批量起草，人一次确认。"""
import json
import re

from .assignments import is_review

REASON = "缺少验收标准：复核没有判断依据。在任务板「待我处理」点「补齐验收标准」，可让 Loop 助手批量起草后一次确认"


def required(flow):
    """Flows with an agent review stage judge work against acceptance criteria, so they need them up front."""
    return any(is_review(stage) for stage in flow.get("stages",[]))


def criteria(metadata):
    if isinstance(metadata,str):
        metadata = json.loads(metadata or "{}")
    value = (metadata or {}).get("acceptance")
    if isinstance(value,str):
        value = [part.strip() for part in re.split(r"[\n；;]",value) if part.strip()]
    if not isinstance(value,list):
        return []
    return [str(v).strip() for v in value if str(v).strip()]


def blocked(item, stage, flow):
    """The reason this item may not start this stage yet, or ''."""
    if stage.get("kind") not in ("agent","human_gate") or not required(flow):
        return ""
    return "" if criteria(item["metadata"]) else REASON


def missing(db, pid):
    """Unfinished work items of a task group that still need acceptance criteria."""
    from .flows import project_flow
    if not required(project_flow(db,pid)):
        return []
    return [row for row in db.execute("""SELECT * FROM work_items WHERE project=? AND status NOT IN ('DONE','FROZEN')
                                         ORDER BY priority,id""",(pid,)).fetchall() if not criteria(row["metadata"])]


def save(db, pid, values):
    """values: {item id: [criteria lines]}; empty lists are skipped. Returns how many items got criteria."""
    from .store import event, transaction
    saved = 0
    with transaction(db):
        for iid,lines in values.items():
            lines = [line.strip().lstrip("·-•").strip() for line in lines if line.strip()]
            if not lines:
                continue
            row = db.execute("SELECT metadata FROM work_items WHERE id=? AND project=?",(iid,pid)).fetchone()
            if row is None:
                continue
            metadata = json.loads(row["metadata"] or "{}")
            metadata["acceptance"] = lines
            db.execute("UPDATE work_items SET metadata=? WHERE id=?",(json.dumps(metadata,ensure_ascii=False),iid))
            saved += 1
        if saved:
            event(db,"ACCEPTANCE",f"补齐了 {saved} 项的验收标准",pid)
    return saved


DRAFT_FIELDS = ("instruction","ruling","work_order","delivery","package","reference_views","concept","budget","group")


def draft_request(rows, standard="", evidence=""):
    """The question Loop 助手 answers with draft criteria for these items, as strict JSON."""
    items = []
    for row in rows:
        metadata = json.loads(row["metadata"] or "{}")
        brief = {k:metadata[k] for k in DRAFT_FIELDS if metadata.get(k) not in (None,"",[],{})}
        if isinstance(brief.get("instruction"),str):
            brief["instruction"] = brief["instruction"][:800]
        items.append({"id":row["external_id"],"title":row["title"],"group":row["group_name"],**brief})
    return ("请为下面这些工作项起草验收标准。复核工人会逐条对照这些标准判断交付是否合格，所以每条都要能直接检查。\n"
            "要求：\n- 每项 3 到 6 条，依据工单、原稿、制作单和本组完成标准写，可以打开 work_order、reference_views 等路径核对；\n"
            "- 写清楚要看什么、合格的界线（尺寸、面数、文件、视角、颜色、比例等），不要编造工单里没有的数值；工单没写清的地方，写成「与原稿一致：……」这样的可核对条目；\n"
            "- 只写复核能检查到的东西"+(f"，复核认可的证据范围：{evidence}" if evidence else "")+"；\n"
            +(f"- 本组完成标准：{standard}\n" if standard else "")+
            "- 只输出 JSON，不要其他文字：{\"items\":[{\"id\":\"编号\",\"acceptance\":[\"标准 1\",\"标准 2\"]}]}\n\n工作项：\n"
            +json.dumps(items,ensure_ascii=False,indent=1))


def parse_draft(text):
    """{external id: [criteria]} from the assistant's answer; tolerant of code fences and surrounding words."""
    match = re.search(r"\{[\s\S]*\}",text or "")
    if not match:
        raise ValueError("Loop 助手没有返回可读的 JSON，可以再试一次或手工填写")
    try:
        data = json.loads(match.group(0))
    except ValueError as exc:
        raise ValueError(f"Loop 助手返回的 JSON 有误：{exc}") from exc
    found = {}
    for entry in data.get("items",[]) if isinstance(data,dict) else []:
        if isinstance(entry,dict) and entry.get("id"):
            found[str(entry["id"])] = [str(c).strip() for c in entry.get("acceptance") or [] if str(c).strip()]
    return found

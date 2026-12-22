"""工作室档案：整个工作台一份，开通时填一次，以后每一批都从这里取，不再逐项问。

内容是一个嵌套字典，用点号写键，例如：
- company.name、company.rights_holder、company.contact  公司主体与授权信息
- audio.sample_rate、audio.naming                       技术规格（模板字段的 profile 指向这里）
- style.notes                                           风格偏好与参考

用在两处：类型化模板的字段缺值时先取档案（见 work_order.resolve）；每个工人的交接说明里附上档案全文，
让授权主体、命名规范这类信息不必再问。"""
import json

from .store import event, transaction
from .work_order import FIELD_ID, assign, lookup

KEY = "studio_profile"
COMMENTS = "customer_feedback"   # what customers said about finished work (see customer.feedback)


def load(db):
    row = db.execute("SELECT value FROM settings WHERE key=?",(KEY,)).fetchone()
    try:
        data = json.loads(row[0]) if row else {}
    except ValueError:
        data = {}
    return data if isinstance(data,dict) else {}


def save(db, data):
    db.execute("INSERT INTO settings(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
               (KEY,json.dumps(data,ensure_ascii=False)))


def parse_value(text):
    """Numbers, true/false and JSON lists stay typed; everything else is text."""
    text = text.strip()
    try:
        value = json.loads(text)
        if isinstance(value,(int,float,bool,list)):
            return value
    except ValueError:
        pass
    return text


def set_value(db, key, value):
    if not FIELD_ID.fullmatch(key or ""):
        raise ValueError("键需要是字母、数字、下划线，用点号分层，例如 company.rights_holder")
    with transaction(db):
        data = load(db)
        node = lookup(data,key.rsplit(".",1)[0]) if "." in key else data
        if node is not None and not isinstance(node,dict):
            raise ValueError(f"{key.rsplit('.',1)[0]} 已经是一个值，不能再往下分层")
        assign(data,key,value)
        save(db,data)
        event(db,"STUDIO",f"工作室档案已更新：{key}")
    return data


def unset(db, key):
    with transaction(db):
        data = load(db)
        parts = key.split(".")
        node = data
        for part in parts[:-1]:
            node = node.get(part) if isinstance(node,dict) else None
        if not isinstance(node,dict) or parts[-1] not in node:
            raise ValueError(f"档案里没有 {key}")
        del node[parts[-1]]
        save(db,data)
        event(db,"STUDIO",f"工作室档案已删除：{key}")
    return data


def flatten(data, prefix=""):
    for key,value in data.items():
        path = f"{prefix}.{key}" if prefix else key
        if isinstance(value,dict):
            yield from flatten(value,path)
        else:
            yield path,value


def template_of(flow_key):
    """The template a batch runs (`<template>_<8 hex>` copies), or the flow key itself."""
    import re
    return re.sub(r"_[0-9a-f]{8}$","",flow_key or "")


def comment_text(entry):
    return entry.get("text","") if isinstance(entry,dict) else str(entry)


def for_template(data, template):
    """The profile as one kind of work sees it: a customer's comment on sound effects is about sound effects, so
    comments recorded for another template are left out. Comments recorded without a template apply everywhere."""
    comments = data.get(COMMENTS)
    if not isinstance(comments,list):
        return data
    kept = [c for c in comments if not isinstance(c,dict) or not c.get("template") or c["template"]==template]
    return {**data,COMMENTS:kept}


def prompt_block(data):
    """The profile as lines for a worker's handoff; '' when empty."""
    comments = data.get(COMMENTS) if isinstance(data.get(COMMENTS),list) else []
    rest = {k:v for k,v in data.items() if k!=COMMENTS}
    lines = [f"- {k}：{json.dumps(v,ensure_ascii=False) if not isinstance(v,str) else v}" for k,v in flatten(rest)]
    blocks = []
    if lines:
        blocks.append("工作室档案（客户开通时填写，所有任务都遵守；授权主体、规格、命名这类信息以这里为准，不要再向人询问）：\n"
                      +"\n".join(lines))
    if comments:
        blocks.append("客户以前对成品提过的意见（这一批也照做，除非本批需求另有说明）：\n"
                      +"\n".join(f"- {comment_text(c)}" for c in comments))
    return "\n\n".join(blocks)

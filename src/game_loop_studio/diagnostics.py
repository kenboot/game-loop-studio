"""缺陷回传：把「哪个模板、哪个阶段、哪类故障、出现几次」汇总成一份不含客户内容的诊断数据。

产品自己消化系统问题的第 3 层：每一次换人、换路、自动恢复都已经按类别记在运行记录里（metrics.defects）。
这里把它们去掉一切客户信息后汇总：不含任务组名称、工作项标题、需求文字、文件路径、账号和 API Key。
只有客户同意（设置 share_diagnostics=1）时才会发出；没有设置发送地址时，只生成文件，由客户自己决定交给谁。"""
import json
import platform
import time
import urllib.request
from collections import Counter

from . import metrics
from .store import event, get_setting as setting, transaction
from .studio import template_of as _raw_template_of

CONSENT = "share_diagnostics"
URL = "diagnostics_url"
SYSTEM = {"运行环境","工作台内部错误","启动失败","调度内部错误","工具权限受限","超时"}


CUSTOM = "自定义流程"


def template_of(flow_key):
    """A batch runs a copy of a template under `<template>_<8 hex>`; report the template, never the batch. A flow
    the studio wrote or named itself may carry a project code name, so it is reported only as a custom flow."""
    from .projects import templates
    if not flow_key:
        return None
    key = _raw_template_of(flow_key)
    return key if key in {t["key"] for t in templates()} else CUSTOM


def consented(db):
    return setting(db,CONSENT)=="1"


def collect(db, days=30, now=None):
    """The anonymous summary for the last `days`: defect classes by template and stage, how often the product asked
    a person, and the quality figures per template."""
    from . import version as product_version
    now = time.time() if now is None else now
    start = now-days*86400
    defects = Counter()
    for d in metrics.defects(db,None,start,now):
        cause = d["cause"] if d["category"] in SYSTEM else ""      # a work failure's text is the customer's content
        defects[(template_of(d["flow"]),d["stage"],d["category"],cause)] += d["count"]
    templates = {}
    for row in db.execute("SELECT id,flow_key FROM projects"):
        key = template_of(row["flow_key"])
        q = metrics.quality(db,row["id"],start,now)
        acts = metrics.interventions(db,row["id"],start,now)
        entry = templates.setdefault(key,{"items":0,"first_pass_items":0.0,"returned_items":0.0,
                                          "asked_business":0,"asked_needless":0,"auto":0})
        if q.get("items"):
            entry["items"] += q["items"]
            entry["first_pass_items"] += q["first_pass"]*q["items"]
            entry["returned_items"] += q["returned"]*q["items"]
        entry["asked_business"] += acts["business"]
        entry["asked_needless"] += acts["needless"]
        entry["auto"] += acts["auto"]
    quality = {}
    for key,e in templates.items():
        if not (e["items"] or e["asked_business"] or e["asked_needless"] or e["auto"]):
            continue
        quality[key] = {"items":e["items"],
                        "first_pass":round(e["first_pass_items"]/e["items"],3) if e["items"] else None,
                        "returned":round(e["returned_items"]/e["items"],3) if e["items"] else None,
                        "asked_business":e["asked_business"],"asked_needless":e["asked_needless"],"auto":e["auto"]}
    return {"schema":1,"product_version":product_version(),"generated":int(now),"days":days,
            "platform":f"{platform.system()} {platform.release()} {platform.machine()}",
            "defects":[{"template":t,"stage":s,"category":c,"cause":cause,"count":n}
                       for (t,s,c,cause),n in sorted(defects.items(),key=lambda kv:-kv[1])],
            "templates":quality}


def export(db, path, days=30):
    data = collect(db,days)
    from pathlib import Path
    target = Path(path)
    target.parent.mkdir(parents=True,exist_ok=True)
    target.write_text(json.dumps(data,ensure_ascii=False,indent=2),"utf-8")
    return target


def send(db, days=30):
    """Send the summary to the configured address, only with consent. Returns a one-line result."""
    if not consented(db):
        raise ValueError("没有同意回传诊断数据（设置 share_diagnostics=1 后才会发送）")
    url = setting(db,URL)
    if not url.startswith("https://"):
        raise ValueError("没有设置诊断数据的发送地址（diagnostics_url，须为 https）；可以用 diagnostics --out 生成文件后自行提交")
    body = json.dumps(collect(db,days),ensure_ascii=False).encode("utf-8")
    request = urllib.request.Request(url,data=body,headers={"Content-Type":"application/json",
                                                            "User-Agent":"GameLoopStudio-diagnostics"})
    with urllib.request.urlopen(request,timeout=30) as response:
        status = response.status
    with transaction(db):
        event(db,"DIAGNOSTICS",f"已回传最近 {days} 天的诊断汇总（{len(body)} 字节）")
    return f"已发送，服务器返回 {status}"

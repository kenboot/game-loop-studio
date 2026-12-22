"""同批一致性：一批成品放在一起比一比，挑出明显离群的那几件，自动返修。

每一件单独看都可能合格（响度在范围内、时长没超），但放在一批里，一件比其他件响 8 dB、长一倍，客户一听就知道不对。
模板在 workflow.yaml 里声明比哪些数字：

consistency:
  after: audio_check            # 这个阶段通过时产出的 metrics
  min_items: 4                  # 少于这么多件不比（中位数不稳）
  spread: 3.0                   # 偏离中位数超过 3 倍「中位绝对偏差」算离群
  metrics:
    rms_db: {label: 平均响度, unit: dBFS, gap: 3.0}   # 偏差至少要大于 gap 才算，避免一批非常整齐时小数点也被挑出来

整批每一件都过了 after 阶段才比一次；离群的那几件带着具体数字退回制作阶段，每件最多因此返修一次，不会来回拉锯。"""
import json
import statistics

from .store import event, set_setting, transaction
from .workflow import maker_stage

KEY = "consistency:{}"


def spec(flow):
    value = flow.get("consistency")
    return value if isinstance(value,dict) and value.get("after") and isinstance(value.get("metrics"),dict) else None


def validate(flow):
    value = flow.get("consistency")
    if value is None:
        return
    if not isinstance(value,dict) or not isinstance(value.get("after"),str):
        raise ValueError("consistency 需要 after（产出比对数字的阶段 id）")
    if value["after"] not in {s.get("id") for s in flow.get("stages",[])}:
        raise ValueError(f"consistency.after 指向不存在的阶段 {value['after']}")
    metrics = value.get("metrics")
    if not isinstance(metrics,dict) or not metrics:
        raise ValueError("consistency.metrics 需要列出要比对的数字，例如 rms_db: {label: 平均响度}")
    for name,conf in metrics.items():
        if not isinstance(conf,dict):
            raise ValueError(f"consistency.metrics.{name} 需要是 {{label, unit, gap}}")
        if not isinstance(conf.get("gap",0),(int,float)):
            raise ValueError(f"consistency.metrics.{name}.gap 需要是数字")
    for key in ("min_items","spread"):
        if key in value and (not isinstance(value[key],(int,float)) or value[key]<=0):
            raise ValueError(f"consistency.{key} 需要是正数")


def measured(db, pid, stage):
    """{item id: metrics} from each item's latest pass of `stage`; None when some item that is still moving has not
    reached it yet (the batch is compared once, as a whole). An item that stopped before it (held for a reason the
    delivery report names) does not keep the rest from being compared."""
    items = db.execute("SELECT id,status FROM work_items WHERE project=? AND status!='FROZEN'",(pid,)).fetchall()
    found = {}
    for iid,status in items:
        row = db.execute("""SELECT id,result FROM stage_runs WHERE item=? AND stage=? AND verdict='PASS'
                            ORDER BY id DESC LIMIT 1""",(iid,stage)).fetchone()
        if row is None:
            if status in ("NEED_HUMAN","BLOCKED"):
                continue
            return None
        try:
            metrics = json.loads(row["result"] or "{}").get("metrics") or {}
        except ValueError:
            metrics = {}
        found[iid] = {"run":row["id"],**{k:v for k,v in metrics.items() if isinstance(v,(int,float)) and not isinstance(v,bool)}}
    return found


def outliers(values, spread=3.0, gap=0.0):
    """Items whose value is far from the batch median: [(item, value, median)]."""
    if len(values)<3:
        return []
    median = statistics.median(values.values())
    mad = statistics.median(abs(v-median) for v in values.values())
    limit = max(spread*1.4826*mad,float(gap))
    return [(iid,v,median) for iid,v in values.items() if abs(v-median)>limit]


def check(db, pid):
    """Compare the batch once every item has been measured; send the outliers back with the numbers.
    Returns the external ids sent back."""
    from .flows import project_flow
    from .item_control import control
    flow = project_flow(db,pid)
    conf = spec(flow)
    if not conf:
        return []
    data = measured(db,pid,conf["after"])
    if not data or len(data)<conf.get("min_items",4):
        return []
    reasons = {}
    for name,metric in conf["metrics"].items():
        values = {iid:m[name] for iid,m in data.items() if name in m}
        if len(values)<conf.get("min_items",4):
            continue
        for iid,value,median in outliers(values,conf.get("spread",3.0),metric.get("gap",0)):
            unit = metric.get("unit","")
            direction = "偏高" if value>median else "偏低"
            reasons.setdefault(iid,[]).append(
                f"{metric.get('label',name)} {value:g}{unit}，同批中位数 {median:g}{unit}，{direction} {abs(value-median):.2f}{unit}")
    sent = []
    try:
        target = maker_stage(flow)
    except ValueError:
        return []
    for iid,why in reasons.items():
        key = KEY.format(iid)
        if db.execute("SELECT 1 FROM settings WHERE key=?",(key,)).fetchone():
            continue                                    # once per item: no tug of war with the rest of the batch
        item = db.execute("SELECT * FROM work_items WHERE id=?",(iid,)).fetchone()
        if item["status"]=="RUNNING" or db.execute("SELECT 1 FROM decisions WHERE item=? AND resolved IS NULL",(iid,)).fetchone():
            continue
        note = "与同批其他件不一致："+"；".join(why)+"。请向同批靠拢，其他已认可的部分保持不变。"
        with transaction(db):
            control(db,iid,"return",target=target,notes=note)
            set_setting(db,key,data[iid]["run"])
            event(db,"CONSISTENCY",f"{item['external_id']} 与同批离群，已自动返修：{'；'.join(why)}",pid,iid)
        sent.append(item["external_id"])
    return sent

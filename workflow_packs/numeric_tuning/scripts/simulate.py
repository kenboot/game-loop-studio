"""零额度数值模拟：按 curve.json 计算每级耗时与累计时长，对照 targets.json 检查区段节奏、相邻跳变与总时长。"""
import argparse
import json
import math
from pathlib import Path


def attachment(item, name, stages):
    results = item.get("stage_results") or {}
    sources = [results.get(s,{}) for s in stages]+[item.get("previous_result") or {}]
    for source in sources:
        for path in source.get("attachments",[]):
            if Path(path).name==name and Path(path).is_file():
                return json.loads(Path(path).read_text("utf-8-sig"))
    return None


def valid_targets(targets):
    def positive(value):
        return type(value) in (float,int) and math.isfinite(value) and value>0

    def interval(value):
        return (isinstance(value,list) and len(value)==2 and
                all(type(n) in (int,float) and math.isfinite(n) for n in value) and 0<=value[0]<=value[1])

    if not isinstance(targets,dict) or not any(targets.get(k) for k in ("bands","total_hours","max_step_ratio","min_step_ratio")):
        return False
    if "total_hours" in targets and not interval(targets["total_hours"]):
        return False
    for key in ("min_step_ratio","max_step_ratio"):
        if key in targets and not positive(targets[key]):
            return False
    if targets.get("min_step_ratio",0)>targets.get("max_step_ratio",math.inf):
        return False
    bands = targets.get("bands",[])
    return isinstance(bands,list) and all(
        isinstance(b,dict) and type(b.get("from",0)) is int and type(b.get("to",0)) is int
        and type(b.get("check_each",False)) is bool
        and b.get("from",0)<=b.get("to",math.inf) and interval(b.get("minutes")) for b in bands)


def check(item):
    try:
        curve = attachment(item,"curve.json",("model_tables",))
    except (OSError,ValueError) as exc:
        return {"verdict":"REWORK","summary":"无法读取 curve.json","feedback":str(exc)}
    if not isinstance(curve,dict) or not isinstance(curve.get("levels"),list) or not curve["levels"]:
        return {"verdict":"REWORK","summary":"找不到可用的 curve.json","feedback":"建模回件需附 curve.json，包含 levels 列表（level、need、rate）。"}
    try:
        targets = attachment(item,"targets.json",("experience_target",))
        explicit = item.get("metadata",{}).get("targets")
        if explicit is not None:
            if not isinstance(explicit,dict) or (targets is not None and not isinstance(targets,dict)):
                raise ValueError("targets 需要填写为目标映射。")
            targets = {**(targets or {}),**explicit}
        if not valid_targets(targets):
            raise ValueError("请提供有效的目标区段、总时长或相邻耗时比；范围需为正数且下限不超过上限。")
    except (OSError,ValueError,OverflowError) as exc:
        return {"verdict":"NEED_HUMAN","summary":"缺少可用于比较的数值目标","feedback":str(exc)}
    hard, rows = [], []
    total = 0.0
    for entry in curve["levels"]:
        try:
            level,need,rate = int(entry["level"]),float(entry["need"]),float(entry["rate"])
        except (KeyError,TypeError,ValueError,OverflowError):
            hard.append(f"无法读取等级条目 {entry}")
            continue
        if not (math.isfinite(need) and math.isfinite(rate) and need>0 and rate>0):
            hard.append(f"{level} 级 need/rate 必须为正数")
            continue
        minutes = need/rate
        if not math.isfinite(total+minutes) or minutes<=0:
            hard.append(f"{level} 级耗时超出可计算范围")
            continue
        total += minutes
        rows.append({"level":level,"need":need,"rate":rate,"minutes":minutes,"total_hours":total/60})
    levels = [r["level"] for r in rows]
    if levels!=sorted(levels) or len(set(levels))!=len(levels):
        hard.append("等级需要按升序且不重复")
    high,low = targets.get("max_step_ratio"),targets.get("min_step_ratio")
    jumps = []
    for prev,cur in zip(rows,rows[1:]):
        ratio = cur["minutes"]/prev["minutes"]
        cur["step"] = ratio
        if high and ratio>high:
            jumps.append(f"{prev['level']}→{cur['level']} 级耗时 ×{ratio:.2f}（上限 ×{high}）")
        if low and ratio<low:
            jumps.append(f"{prev['level']}→{cur['level']} 级耗时 ×{ratio:.2f}（下限 ×{low}，后期反而变快）")
    hard += jumps[:12]+([f"另有 {len(jumps)-12} 处跳变超标"] if len(jumps)>12 else [])
    for band in targets.get("bands",[]):
        inside = [r["minutes"] for r in rows if band.get("from",0)<=r["level"]<=band.get("to",10**9)]
        if not inside or ("from" in band and "to" in band and len(inside)!=band["to"]-band["from"]+1):
            hard.append(f"区段 {band.get('from','起点')}–{band.get('to','终点')} 级数据不齐")
            continue
        average = sum(inside)/len(inside)
        lo,hi = band["minutes"]
        band["average"] = average
        if band.get("check_each"):
            for row in rows:
                if band.get("from",0)<=row["level"]<=band.get("to",math.inf) and not lo<=row["minutes"]<=hi:
                    hard.append(f"{row['level']} 级需 {row['minutes']:.2f} 分钟，逐级目标 {lo}–{hi}")
        if not lo<=average<=hi:
            hard.append(f"{band.get('from')}–{band.get('to')} 级平均每级 {average:.1f} 分钟，目标 {lo}–{hi}"
                        +(f"（{band['note']}）" if band.get("note") else ""))
    hours = total/60
    if targets.get("total_hours"):
        lo,hi = targets["total_hours"]
        if not lo<=hours<=hi:
            hard.append(f"总时长 {hours:.1f} 小时，目标 {lo}–{hi} 小时")
    report = Path(item["run_dir"])/"sim-report.md"
    lines = [f"# 数值模拟 · {item['title']}","",f"总时长 {hours:.2f} 小时 · {len(rows)} 级","",
             "| 等级 | 需求 | 每分钟获得 | 本级分钟 | 相邻比 | 累计小时 |","|---|---|---|---|---|---|"]
    lines += [f"| {r['level']} | {r['need']:g} | {r['rate']:g} | {r['minutes']:.2f} | {r.get('step',1):.2f} | {r['total_hours']:.2f} |" for r in rows]
    if targets.get("bands"):
        lines += ["","## 区段","",*(f"- {b.get('from','起点')}–{b.get('to','终点')} 级：平均 {b.get('average',0):.1f} 分钟，{'逐级' if b.get('check_each') else '区段平均'}目标 {b['minutes'][0]}–{b['minutes'][1]}"
                                    for b in targets["bands"])]
    lines += ["","## 不符合目标",""]+(["- "+h for h in hard] or ["无"])
    report.write_text("\n".join(lines)+"\n","utf-8")
    result = {"attachments":[str(report)],"metrics":{"total_hours":round(hours,2),"levels":len(rows)}}
    if hard:
        return {**result,"verdict":"REWORK","summary":f"{len(hard)} 项数值目标未达成，总时长 {hours:.1f} 小时","feedback":"；".join(hard)}
    return {**result,"verdict":"PASS","summary":f"模拟通过：{len(rows)} 级，总时长 {hours:.1f} 小时"}


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--input",type=Path,required=True)
    parser.add_argument("--result-out",type=Path,required=True)
    args = parser.parse_args()
    args.result_out.write_text(json.dumps(check(json.loads(args.input.read_text("utf-8"))),ensure_ascii=False),"utf-8")

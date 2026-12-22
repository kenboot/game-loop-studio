"""零额度界面资源校验：按 ui_spec.json 核对 PNG 是否齐全、尺寸、透明通道、命名、体积、九宫格与交互态。"""
import argparse
import json
import re
import struct
import zlib
from pathlib import Path


def png_info(path):
    with path.open("rb") as f:
        data = f.read()
    if data[:8]!=b"\x89PNG\r\n\x1a\n":
        raise ValueError("不是 PNG 文件")
    pos = 8
    chunks = []
    while pos+12<=len(data):
        length = int.from_bytes(data[pos:pos+4],"big")
        kind = data[pos+4:pos+8]
        end = pos+8+length
        if end+4>len(data) or zlib.crc32(data[pos+4:end])!=int.from_bytes(data[end:end+4],"big"):
            raise ValueError("PNG 数据块损坏或未写完整")
        chunks.append(kind)
        pos = end+4
        if kind==b"IEND":
            break
    if (not chunks or chunks[0]!=b"IHDR" or int.from_bytes(data[8:12],"big")!=13
            or b"IDAT" not in chunks or chunks[-1]!=b"IEND"):
        raise ValueError("PNG 缺少完整的图像数据")
    width,height,depth,color = struct.unpack(">IIBB",data[16:26])
    alpha = color in (4,6) or b"tRNS" in chunks
    return {"width":width,"height":height,"depth":depth,"alpha":alpha,"bytes":len(data)}


def find_spec(item):
    sources = [(item.get("stage_results") or {}).get("spec_breakdown",{}),item.get("previous_result") or {}]
    for source in sources:
        for path in source.get("attachments",[]):
            if Path(path).name=="ui_spec.json" and Path(path).is_file():
                return json.loads(Path(path).read_text("utf-8-sig"))
    return None


def check(item):
    try:
        spec = find_spec(item)
        if not isinstance(spec,dict) or not isinstance(spec.get("assets"),list) or not spec["assets"]:
            raise ValueError("assets 需要列出至少一个应交付的 PNG")
        names = set()
        for asset in spec["assets"]:
            name = asset.get("name") if isinstance(asset,dict) else None
            if not isinstance(name,str) or not name.lower().endswith(".png") or name in names:
                raise ValueError(f"切图文件名缺失、重复或不是 PNG：{name!r}")
            names.add(name)
            if "width" in asset or "height" in asset:
                for field in ("width","height"):
                    if type(asset.get(field)) is not int or asset[field]<=0:
                        raise ValueError(f"{name} 的 {field} 需要正整数像素")
            nine = asset.get("nine_slice")
            if nine is not None and (not isinstance(nine,list) or len(nine)!=4
                                     or any(type(n) is not int or n<0 for n in nine)):
                raise ValueError(f"{name} 的 nine_slice 需要四个非负整数边距")
        if type(spec.get("scale",1)) not in (int,float) or not 0<spec.get("scale",1)<float("inf"):
            raise ValueError("scale 需要正数")
        if "max_bytes" in spec and (type(spec["max_bytes"]) is not int or spec["max_bytes"]<=0):
            raise ValueError("max_bytes 需要正整数")
        states = spec.get("states",{})
        if not isinstance(states,dict) or any(not isinstance(v,list) or not all(isinstance(s,str) for s in v) for v in states.values()):
            raise ValueError("states 需要按控件名称提供状态列表")
        if spec.get("naming"):
            re.compile(spec["naming"])
    except (OSError,ValueError,TypeError,re.error) as exc:
        return {"verdict":"NEED_HUMAN","summary":"切图规范需要修订","feedback":f"请修正设计稿拆解阶段的 ui_spec.json：{exc}"}
    files = {Path(p).name:Path(p) for p in (item.get("previous_result") or {}).get("attachments",[])
             if Path(p).suffix.lower()==".png" and Path(p).is_file()}
    scale = spec.get("scale",1) or 1
    naming = spec.get("naming")
    limit = spec.get("max_bytes")
    hard, soft, rows = [], [], []
    for asset in spec["assets"]:
        name = asset.get("name","")
        path = files.get(name)
        if not path:
            hard.append(f"缺少 {name}")
            continue
        try:
            info = png_info(path)
        except (OSError,ValueError,struct.error) as exc:
            hard.append(f"{name} 无法读取：{exc}")
            continue
        rows.append((name,info))
        want = (round(asset.get("width",0)*scale),round(asset.get("height",0)*scale))
        if asset.get("width") and (info["width"],info["height"])!=want:
            hard.append(f"{name} 尺寸 {info['width']}×{info['height']}，规范 {want[0]}×{want[1]}")
        if asset.get("alpha") and not info["alpha"]:
            hard.append(f"{name} 需要透明通道")
        if limit and info["bytes"]>limit:
            hard.append(f"{name} 体积 {info['bytes']//1024} KiB，上限 {limit//1024} KiB")
        nine = asset.get("nine_slice")
        if nine and (len(nine)!=4 or nine[0]+nine[2]>=info["width"] or nine[1]+nine[3]>=info["height"]):
            hard.append(f"{name} 九宫格边距 {nine} 超出图片尺寸")
    for name in files:
        if naming and not re.fullmatch(naming,name):
            hard.append(f"{name} 不符合命名规则 {naming}")
        if name not in {a.get("name") for a in spec["assets"]}:
            soft.append(f"{name} 不在规范中")
    for control,states in (spec.get("states") or {}).items():
        for state in states:
            if not any(n==f"{control}_{state}.png" or n.endswith(f"_{state}.png") and a.get("state_of")==control
                       for a in spec["assets"] for n in [a.get("name","")] if n in files):
                hard.append(f"{control} 缺少 {state} 态资源")
    report = Path(item["run_dir"])/"asset-check.md"
    lines = ["# 界面资源校验","","| 文件 | 尺寸 | 透明 | 体积 KiB |","|---|---|---|---|"]
    lines += [f"| {n} | {i['width']}×{i['height']} | {'是' if i['alpha'] else '否'} | {i['bytes']//1024} |" for n,i in rows]
    lines += ["","## 必须修正",""]+(["- "+h for h in hard] or ["无"])+["","## 提醒",""]+(["- "+s for s in soft] or ["无"])
    report.write_text("\n".join(lines)+"\n","utf-8")
    result = {"attachments":[str(report)]+[str(p) for p in files.values()],"metrics":{"assets":len(rows)}}
    if hard:
        return {**result,"verdict":"REWORK","summary":f"{len(hard)} 项资源规格不符","feedback":"；".join(hard)}
    return {**result,"verdict":"PASS","summary":f"{len(rows)} 个资源符合切图规范","feedback":"；".join(soft)}


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--input",type=Path,required=True)
    parser.add_argument("--result-out",type=Path,required=True)
    args = parser.parse_args()
    args.result_out.write_text(json.dumps(check(json.loads(args.input.read_text("utf-8"))),ensure_ascii=False),"utf-8")

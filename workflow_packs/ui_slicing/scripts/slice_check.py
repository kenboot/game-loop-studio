"""切图规格校验（零额度）：读切图导出阶段登记的 PNG 和 slices.json，逐张核对。

只用标准库解析 PNG 头（IHDR / tRNS），不依赖图像库：
- slices.json 是列表，每项 {name, file, width, height, nine_slice?: [左, 上, 右, 下], states?: [...]}；
- 每张 PNG 真的是 PNG，宽高与清单一致，倍率导出时宽高能被倍率整除；
- 需要透明通道时，PNG 带 alpha（色彩类型 4/6，或调色板带 tRNS）；
- 体积不超过 max_kb，文件名符合命名规则，需要时宽高为 2 的幂；
- 九宫格边距在图内：左+右 < 宽，上+下 < 高；
- 张数与工单的 ui.slices 一致，清单与文件一一对应，没有多出或缺少的。"""
import argparse
import json
import re
import struct
import zlib
from pathlib import Path

DEFAULTS = {"scale":2,"slices":None,"max_kb":256,"alpha":True,"power_of_two":False,"name_pattern":r"[a-z][a-z0-9_]*\.png"}
SIGNATURE = b"\x89PNG\r\n\x1a\n"


def png_info(path):
    """(width, height, has_alpha) from the PNG header, or raise ValueError."""
    data = path.read_bytes()
    if not data.startswith(SIGNATURE):
        raise ValueError("不是 PNG 文件")
    offset = len(SIGNATURE)
    width = height = None
    color = None
    transparent = False
    kinds = []
    while offset+12<=len(data):
        length,kind = struct.unpack(">I4s",data[offset:offset+8])
        end = offset+8+length
        if end+4>len(data) or zlib.crc32(data[offset+4:end])!=int.from_bytes(data[end:end+4],"big"):
            raise ValueError("PNG 数据块损坏或未写完整")
        body = data[offset+8:end]
        kinds.append(kind)
        if kind==b"IHDR":
            width,height,_,color = struct.unpack(">IIBB",body[:10])
        elif kind==b"tRNS":
            transparent = True
        elif kind==b"IEND":
            break
        offset = end+4
    if width is None or kinds[0]!=b"IHDR" or b"IDAT" not in kinds or kinds[-1]!=b"IEND":
        raise ValueError("PNG 缺少完整的图像数据")
    return width,height,color in (4,6) or transparent


def power_of_two(n):
    return n>0 and n&(n-1)==0


def check(item):
    spec = {**DEFAULTS,**(item.get("metadata",{}).get("ui") or {})}
    attachments = [Path(p) for p in (item.get("previous_result") or {}).get("attachments",[])]
    manifest_path = next((p for p in attachments if p.name=="slices.json"),None)
    pngs = {p.name:p for p in attachments if p.suffix.lower()==".png"}
    hard = []
    if manifest_path is None or not manifest_path.is_file():
        return {"verdict":"REWORK","summary":"没有找到 slices.json","feedback":"请把切图清单 slices.json 写入交付目录，并在 attachments 给出绝对路径。"}
    try:
        entries = json.loads(manifest_path.read_text("utf-8-sig"))
    except ValueError as exc:
        return {"verdict":"REWORK","summary":"slices.json 不是有效 JSON","feedback":str(exc)}
    if not isinstance(entries,list) or not entries:
        return {"verdict":"REWORK","summary":"slices.json 需要是非空列表","feedback":"每项写 name、file、width、height，需要拉伸的写 nine_slice。"}
    listed = set()
    rows = []
    scale = int(spec["scale"] or 1)
    for entry in entries:
        if not isinstance(entry,dict) or not entry.get("file"):
            hard.append("slices.json 有一项缺少 file")
            continue
        name = Path(str(entry["file"])).name
        listed.add(name)
        path = pngs.get(name) or (manifest_path.parent/name)
        if not path.is_file():
            hard.append(f"{name} 在清单里，但没有这个文件")
            continue
        try:
            width,height,alpha = png_info(path)
        except (OSError,ValueError,struct.error) as exc:
            hard.append(f"{name} 无法按 PNG 读取：{exc}")
            continue
        kb = path.stat().st_size/1024
        rows.append({"file":name,"width":width,"height":height,"alpha":alpha,"kb":round(kb,1)})
        if (entry.get("width"),entry.get("height"))!=(width,height):
            hard.append(f"{name} 实际 {width}×{height}，清单写的是 {entry.get('width')}×{entry.get('height')}")
        if scale>1 and (width%scale or height%scale):
            hard.append(f"{name} {width}×{height} 不能被导出倍率 {scale} 整除，@{scale}x 切图会有半像素")
        if spec["alpha"] and not alpha:
            hard.append(f"{name} 没有透明通道")
        if kb>spec["max_kb"]:
            hard.append(f"{name} {kb:.0f} KB，上限 {spec['max_kb']} KB")
        if spec["name_pattern"] and not re.fullmatch(spec["name_pattern"],name):
            hard.append(f"{name} 不符合命名规则 {spec['name_pattern']}")
        if spec["power_of_two"] and not (power_of_two(width) and power_of_two(height)):
            hard.append(f"{name} {width}×{height} 不是 2 的幂")
        border = entry.get("nine_slice")
        if border is not None:
            if not (isinstance(border,list) and len(border)==4 and all(isinstance(b,int) and b>=0 for b in border)):
                hard.append(f"{name} 的 nine_slice 需要是 [左, 上, 右, 下] 四个非负整数")
            elif border[0]+border[2]>=width or border[1]+border[3]>=height:
                hard.append(f"{name} 的九宫格边距 {border} 超出了 {width}×{height}，中间没有可拉伸区域")
    extra = sorted(set(pngs)-listed)
    if extra:
        hard.append("这些 PNG 没写进 slices.json："+"、".join(extra))
    if spec["slices"] and len(entries)!=int(spec["slices"]):
        hard.append(f"切图 {len(entries)} 张，工单要求 {spec['slices']} 张")
    report = Path(item["run_dir"])/"slice-check.md"
    lines = ["# 切图规格校验","","| 文件 | 宽 | 高 | 透明 | KB |","|---|---|---|---|---|"]
    lines += [f"| {r['file']} | {r['width']} | {r['height']} | {'是' if r['alpha'] else '否'} | {r['kb']} |" for r in rows]
    lines += ["","## 问题",""]+(["- "+h for h in hard] or ["无"])
    report.write_text("\n".join(lines)+"\n","utf-8")
    metrics = {"files":len(rows),"total_kb":round(sum(r["kb"] for r in rows),1)}
    result = {"attachments":[str(report),str(manifest_path)]+[str(manifest_path.parent/r["file"]) for r in rows],"metrics":metrics}
    if hard:
        return {**result,"verdict":"REWORK","summary":f"{len(hard)} 项切图规格不符","feedback":"；".join(hard)}
    return {**result,"verdict":"PASS","summary":f"{len(rows)} 张切图规格全部符合"}


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--input",type=Path,required=True)
    parser.add_argument("--result-out",type=Path,required=True)
    args = parser.parse_args()
    args.result_out.write_text(json.dumps(check(json.loads(args.input.read_text("utf-8"))),ensure_ascii=False),"utf-8")

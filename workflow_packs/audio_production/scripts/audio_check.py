"""零额度音频技术校验：读 WAV（PCM 8/16/24/32 位），核对采样率、声道、时长、峰值、RMS 响度近似、头尾静音与循环接缝。

RMS 是响度的近似值，不等同 LUFS；精确响度请在听感审查阶段用专业工具测量。"""
import argparse
import hashlib
import json
import math
import re
import wave
from pathlib import Path

DEFAULTS = {"sample_rate":48000,"channels":None,"min_sec":0.05,"max_sec":600,"peak_max_db":-1.0,
            "rms_range_db":None,"loop":False,"variants":None,"name_pattern":None,"head_silence_ms":20}


def db(value):
    return 20*math.log10(value) if value>0 else -120.0


def analyse(path, spec):
    with wave.open(str(path),"rb") as wav:
        rate,channels,width,frames = wav.getframerate(),wav.getnchannels(),wav.getsampwidth(),wav.getnframes()
        full = 2**(8*width-1)
        frame_bytes = channels*width
        seen = peak_int = sum_squares = 0
        first_sound = None
        first, last = [], []
        digest = hashlib.sha256()
        while raw := wav.readframes(16384):
            if len(raw)%frame_bytes:
                raise ValueError("音频数据不完整，请重新导出 WAV")
            digest.update(raw)
            if width==1:
                values = [b-128 for b in raw]
            else:
                values = [int.from_bytes(raw[i:i+width],"little",signed=True) for i in range(0,len(raw),width)]
            if not first:
                first = values[:channels]
            last = values[-channels:]
            if first_sound is None:
                first_sound = next((seen+i for i,v in enumerate(values) if abs(v)>full*0.001),None)
            peak_int = max(peak_int,max(map(abs,values)))
            sum_squares += sum(v*v for v in values)
            seen += len(values)
        if seen!=frames*channels:
            raise ValueError("音频数据不完整，请重新导出 WAV")
    seconds = frames/rate if rate else 0
    peak = peak_int/full
    rms = math.sqrt(sum_squares/seen)/full if seen else 0
    head = (seen if first_sound is None else first_sound)//channels
    info = {"file":path.name,"rate":rate,"channels":channels,"bits":width*8,"seconds":round(seconds,3),
            "peak_db":round(db(peak),2),"rms_db":round(db(rms),2),"head_ms":round(head/rate*1000,1) if rate else 0}
    hard = []
    if spec["sample_rate"] and rate!=spec["sample_rate"]:
        hard.append(f"{path.name} 采样率 {rate}，要求 {spec['sample_rate']}")
    expected_channels = spec["channels"]
    allowed_channels = expected_channels if isinstance(expected_channels, list) else [expected_channels]
    if expected_channels and channels not in allowed_channels:
        hard.append(f"{path.name} 声道 {channels}，要求 {spec['channels']}")
    if not spec["min_sec"]<=seconds<=spec["max_sec"]:
        hard.append(f"{path.name} 时长 {seconds:.2f}s，要求 {spec['min_sec']}–{spec['max_sec']}s")
    if info["peak_db"]>spec["peak_max_db"]:
        hard.append(f"{path.name} 峰值 {info['peak_db']} dBFS，上限 {spec['peak_max_db']}")
    if spec["rms_range_db"]:
        low,high = spec["rms_range_db"]
        if not low<=info["rms_db"]<=high:
            hard.append(f"{path.name} RMS {info['rms_db']} dBFS，要求 {low}–{high}")
    if peak==0:
        hard.append(f"{path.name} 是静音文件")
    if spec["loop"]:
        if frames>=2:
            jump = max(abs(a-b) for a,b in zip(first,last))/full
            info["loop_jump"] = round(jump,4)
            if jump>0.05:
                hard.append(f"{path.name} 循环接缝跳变 {jump:.3f}，首尾样本不连续，会有爆音")
    elif info["head_ms"]>spec["head_silence_ms"]:
        hard.append(f"{path.name} 头部静音 {info['head_ms']} ms，上限 {spec['head_silence_ms']} ms")
    if spec["name_pattern"] and not re.fullmatch(spec["name_pattern"],path.name):
        hard.append(f"{path.name} 不符合命名规则 {spec['name_pattern']}")
    return info,hard,digest.digest()


def check(item):
    spec = {**DEFAULTS,**(item.get("metadata",{}).get("audio") or {})}
    files = set()
    hard = []
    for receipt in (item.get("previous_result") or {}).get("attachments",[]):
        path = Path(receipt)
        if path.suffix.lower()==".wav":
            if path.is_file():
                files.add(path.resolve())
            else:
                hard.append(f"登记的 WAV 不存在：{path.name}")
    files = sorted(files)
    if not files:
        return {"verdict":"REWORK","summary":"没有找到 WAV 交付","feedback":"请把 PCM WAV 文件写入 run_dir，并在 attachments 给出绝对路径。"}
    rows = []
    unique_audio = set()
    for path in files:
        try:
            info,problems,signature = analyse(path,spec)
        except (wave.Error,EOFError,OSError,ValueError) as exc:
            hard.append(f"{path.name} 无法按 PCM WAV 读取：{exc}")
            continue
        rows.append(info)
        hard += problems
        unique_audio.add(signature)
    if spec["variants"] and len(unique_audio)<spec["variants"]:
        hard.append(f"不同音频内容的变体 {len(unique_audio)} 个，要求 {spec['variants']} 个")
    report = Path(item["run_dir"])/"audio-check.md"
    lines = ["# 音频技术校验","","| 文件 | 采样率 | 声道 | 位深 | 时长 s | 峰值 dBFS | RMS dBFS | 头部静音 ms |","|---|---|---|---|---|---|---|---|"]
    lines += [f"| {r['file']} | {r['rate']} | {r['channels']} | {r['bits']} | {r['seconds']} | {r['peak_db']} | {r['rms_db']} | {r['head_ms']} |" for r in rows]
    lines += ["","## 问题",""]+(["- "+h for h in hard] or ["无"])+["","RMS 为响度近似值，非 LUFS。"]
    report.write_text("\n".join(lines)+"\n","utf-8")
    metrics = {"files":len(files)}
    if rows:
        # Per-item figures the workbench compares across the batch (see `consistency` in workflow.yaml).
        metrics.update(rms_db=round(sum(r["rms_db"] for r in rows)/len(rows),2),
                       peak_db=max(r["peak_db"] for r in rows),
                       seconds=round(sum(r["seconds"] for r in rows)/len(rows),3))
    result = {"attachments":[str(report)]+[str(p) for p in files],"metrics":metrics}
    if hard:
        return {**result,"verdict":"REWORK","summary":f"{len(hard)} 项技术规格不符","feedback":"；".join(hard)}
    return {**result,"verdict":"PASS","summary":f"{len(files)} 个文件技术规格全部符合"}


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--input",type=Path,required=True)
    parser.add_argument("--result-out",type=Path,required=True)
    args = parser.parse_args()
    args.result_out.write_text(json.dumps(check(json.loads(args.input.read_text("utf-8"))),ensure_ascii=False),"utf-8")

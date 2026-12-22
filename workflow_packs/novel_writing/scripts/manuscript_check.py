"""零额度稿件检查：字数、占位符、引号配对、重复短语和超长段落。硬问题打回，软问题写进报告交给审读。"""
import argparse
import json
import re
from collections import Counter
from pathlib import Path

PLACEHOLDERS = re.compile(r"TODO|TBD|XXX|【待[补定写]】|\[待[补定写]\]|（此处[^）]{0,20}）|<待[补定写]>",re.I)
PAIRS = (("“","”"),("「","」"),("『","』"),("（","）"))
PUNCT = re.compile(r"[\s，。！？、；：“”‘’「」『』（）《》…—\-,.!?;:\"'()\[\]]")


def manuscript(item):
    producer = {"chapter_lint":"chapter_draft", "polish_lint":"polish_voice"}.get(item.get("stage"))
    source = (item.get("stage_results") or {}).get(producer, item.get("previous_result") or {})
    for path in source.get("attachments",[]):
        if Path(path).name=="chapter.md" and Path(path).is_file():
            return Path(path)
    return None


def check(item):
    path = manuscript(item)
    if not path:
        return {"verdict":"REWORK","summary":"没有找到 chapter.md","feedback":"请把正文写入 run_dir/chapter.md 并在 attachments 中给出绝对路径。"}
    try:
        text = path.read_text("utf-8-sig")
    except (OSError, UnicodeError) as exc:
        return {"verdict":"REWORK","summary":"无法读取 chapter.md","feedback":f"请重新交付 UTF-8 正文：{exc}"}
    if not text.strip():
        return {"verdict":"REWORK","summary":"chapter.md 为空","feedback":"请提交带章节标题和正文的稿件。"}
    body = text.split("\n",1)[1] if "\n" in text else ""
    hard, soft = [], []
    chars = len(PUNCT.sub("",body))
    target = item.get("metadata",{}).get("target_words")
    if isinstance(target,(int,float)) and target>0:
        low, high = int(target*0.7), int(target*1.3)
        if not low<=chars<=high:
            hard.append(f"正文约 {chars} 字，目标 {int(target)} 字（允许 {low}–{high}）")
    elif chars<500:
        hard.append(f"正文只有约 {chars} 字，像是未完成的稿件")
    found = sorted(set(PLACEHOLDERS.findall(text)))
    if found:
        hard.append("残留占位符："+"、".join(found))
    for left,right in PAIRS:
        if text.count(left)!=text.count(right):
            hard.append(f"{left}{right} 不配对（{text.count(left)} 对 {text.count(right)}）")
    if not text.splitlines()[0].strip():
        soft.append("第一行应为章节标题")
    plain = PUNCT.sub("",body)
    grams = Counter(plain[i:i+6] for i in range(max(0,len(plain)-5)))
    repeated = [(g,n) for g,n in grams.most_common(8) if n>=4]
    if repeated:
        soft.append("高频重复短语："+"、".join(f"「{g}」×{n}" for g,n in repeated))
    long = [n for n,p in enumerate(body.split("\n"),2) if len(p.strip())>600]
    if long:
        soft.append("超长段落（>600 字）位于第 "+"、".join(map(str,long[:8]))+" 行")
    report = Path(item["run_dir"])/"manuscript-check.md"
    report.write_text(f"# 稿件检查 · {item['title']}\n\n文件：{path}\n\n约 {chars} 字\n\n"
                      +"## 必须修正\n\n"+("\n".join("- "+h for h in hard) or "无")+"\n\n"
                      +"## 提醒审读关注\n\n"+("\n".join("- "+s for s in soft) or "无")+"\n","utf-8")
    attachments = [str(path),str(report)]
    if hard:
        return {"verdict":"REWORK","summary":"稿件有 %d 处硬问题"%len(hard),"feedback":"；".join(hard),
                "attachments":attachments,"metrics":{"chars":chars}}
    return {"verdict":"PASS","summary":f"约 {chars} 字，机械检查通过"+(f"，{len(soft)} 条提醒" if soft else ""),
            "feedback":"；".join(soft),"attachments":attachments,"metrics":{"chars":chars}}


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--input",type=Path,required=True)
    parser.add_argument("--result-out",type=Path,required=True)
    args = parser.parse_args()
    args.result_out.write_text(json.dumps(check(json.loads(args.input.read_text("utf-8"))),ensure_ascii=False),"utf-8")

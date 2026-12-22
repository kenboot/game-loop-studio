"""零额度基础核验：制作工人说「做完了」，先看交付是不是真的在、真的有内容，再花额度请模型复核。

挡下的都是「假完成」：没有登记交付文件、文件不存在或是空的、残留 TODO/待补 等占位、JSON 读不出来、
工作项 metadata.outputs 要求的文件没有交。判定只看事实，不评价质量——质量交给后面的复核阶段。

由 Loop 助手设计的流程在每个制作阶段后放一个本脚本；check_sources.json 写明每个核验阶段核对哪个制作阶段。"""
import argparse
import json
import re
from pathlib import Path

PLACEHOLDER = re.compile(r"\bTODO\b|\bTBD\b|\bFIXME\b|lorem ipsum|【待[补定写填]】|\[待[补定写填]\]|<待[补定写填]>|（此处[^）]{0,20}）",re.I)
TEXT = {".md",".txt",".json",".yaml",".yml",".csv",".tsv",".xml",".html",".lua",".cs",".gd",".py",".js",".ts",".ini",".cfg"}
SCAN_LIMIT = 2_000_000


def producer_of(item):
    """The producing stage this check reviews: from check_sources.json, else whoever ran just before."""
    try:
        mapping = json.loads((Path(__file__).with_name("check_sources.json")).read_text("utf-8"))
    except (OSError,ValueError):
        mapping = {}
    stage = mapping.get(item.get("stage"))
    results = item.get("stage_results") or {}
    if stage and stage in results:
        return stage,results[stage]
    return stage or "上一阶段",item.get("previous_result") or {}


def has_content(path):
    """Accept a directory receipt only if it actually contains a readable, non-empty delivery."""
    path = path.resolve()
    if path.is_dir():
        return any(candidate.is_file() and candidate.resolve().is_relative_to(path)
                   and not any(part.startswith(".") for part in candidate.relative_to(path).parts)
                   and has_content(candidate) for candidate in path.rglob("*"))
    try:
        if path.is_file():
            with path.open("rb") as stream:
                return bool(stream.read(1))
    except OSError:
        pass
    return False


def inspect(path):
    """Problems with one delivered file, or []."""
    if not path.exists():
        return [f"{path} 不存在"]
    if path.is_dir():
        return [] if has_content(path) else [f"{path} 没有可读的非空交付文件"]
    if path.stat().st_size==0:
        return [f"{path.name} 是空文件"]
    if not has_content(path):
        return [f"无法读取 {path.name}"]
    if path.suffix.lower() not in TEXT or path.stat().st_size>SCAN_LIMIT:
        return []
    try:
        text = path.read_text("utf-8-sig")
    except OSError:
        return [f"无法读取 {path.name}"]
    except UnicodeError:
        return []
    problems = []
    if not text.strip():
        problems.append(f"{path.name} 只有空白")
    found = sorted({m.group(0) for m in PLACEHOLDER.finditer(text)})
    if found:
        problems.append(f"{path.name} 残留占位：{'、'.join(found[:5])}")
    if path.suffix.lower()==".json":
        try:
            json.loads(text)
        except ValueError as exc:
            problems.append(f"{path.name} 不是有效 JSON：{exc}")
    return problems


def check(item):
    stage,result = producer_of(item)
    metadata = item.get("metadata") or {}
    files = [Path(p) for p in result.get("attachments") or [] if isinstance(p,str) and p.strip()]
    problems = []
    if not files:
        problems.append(f"「{stage}」没有在 attachments 登记任何交付文件")
    for path in files:
        problems.extend(inspect(path))
    wanted = metadata.get("outputs") or []
    if isinstance(wanted,str):
        wanted = [wanted]
    roots = [Path(metadata["delivery"])] if metadata.get("delivery") else []
    if not roots:
        roots = sorted({p if p.is_dir() else p.parent for p in files})
    if not isinstance(wanted,list):
        return stage,files,problems+["工作项 outputs 应为文件名或相对路径列表"]
    for pattern in wanted:
        if not isinstance(pattern,str) or not pattern.strip() or Path(pattern).anchor or ".." in Path(pattern).parts:
            problems.append(f"无效的交付相对路径：{pattern}")
            continue
        try:
            found = any(path.is_file() and path.resolve().is_relative_to(root.resolve()) and has_content(path)
                        for root in roots if root.is_dir() for path in root.glob(pattern))
        except (OSError,ValueError) as exc:
            problems.append(f"无法核对交付路径 {pattern}：{exc}")
            continue
        if not found:
            problems.append(f"缺少工作项要求的交付：{pattern}")
    return stage,files,problems


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--input",type=Path,required=True)
    parser.add_argument("--result-out",type=Path,required=True)
    args = parser.parse_args()
    item = json.loads(args.input.read_text("utf-8-sig"))
    stage,files,problems = check(item)
    report = args.result_out.with_name("basic-check.md")
    report.write_text(f"# 基础核验 · {item.get('title','')}\n\n核对「{stage}」登记的 {len(files)} 个交付\n\n"
                      +("\n".join("- [ ] "+p for p in problems) if problems else "- [x] 交付文件都在、都有内容，没有残留占位")+"\n","utf-8")
    result = {"verdict":"REWORK" if problems else "PASS",
              "summary":f"基础核验发现 {len(problems)} 个问题" if problems else f"基础核验通过：{len(files)} 个交付文件齐全",
              "feedback":"；".join(problems[:12]),"attachments":[str(report)],"metrics":{"files":len(files),"problems":len(problems)}}
    args.result_out.write_text(json.dumps(result,ensure_ascii=False),"utf-8")


if __name__ == "__main__":
    main()

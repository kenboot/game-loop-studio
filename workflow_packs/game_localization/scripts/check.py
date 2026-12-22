import argparse
import json
import re
from collections import Counter
from pathlib import Path


PLACEHOLDER = re.compile(r"(?<!\{)\{([A-Za-z_]\w*)\}(?!\})")


def unique_keys(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"strings.json 包含重复的键 {key}。")
        result[key] = value
    return result


def inspect_strings(path, item):
    meta = item.get("metadata", {})
    source, locale, limits = meta.get("source_strings"), meta.get("target_locale"), meta.get("max_chars", {})
    if (not isinstance(locale, str) or not locale.strip() or not isinstance(source, dict) or not source
            or any(not k.strip() or not isinstance(v, str) or not v.strip() for k, v in source.items())):
        return {"verdict": "NEED_HUMAN", "summary": "请在任务书提供 target_locale 和逐键原文 source_strings。"}
    if not isinstance(limits, dict) or any(k not in source or type(n) is not int or n < 1 for k, n in limits.items()):
        return {"verdict": "NEED_HUMAN", "summary": "请按原文键在 max_chars 填写正整数长度上限。"}
    data = json.loads(path.read_text("utf-8-sig"), object_pairs_hook=unique_keys)
    if not isinstance(data, dict) or data.get("locale") != locale or not isinstance(data.get("strings"), dict):
        raise ValueError(f"请将 locale 设为 {locale}，并提供 strings 映射。")
    strings = data["strings"]
    issues = ["漏掉文本键 " + k for k in sorted(source.keys() - strings.keys())]
    issues += ["多出文本键 " + k for k in sorted(strings.keys() - source.keys())]
    for key in source.keys() & strings.keys():
        value = strings[key]
        if not isinstance(value, str) or not value.strip():
            issues.append(f"{key} 的译文为空")
            continue
        if Counter(PLACEHOLDER.findall(value)) != Counter(PLACEHOLDER.findall(source[key])):
            issues.append(f"{key} 的命名占位符与原文不一致")
        if key in limits and len(value) > limits[key]:
            issues.append(f"{key} 共 {len(value)} 字符，上限 {limits[key]}")
    if issues:
        raise ValueError("；".join(sorted(issues)))
    return {"verdict": "PASS", "summary": f"{locale} 共 {len(strings)} 条，键名、命名占位符和长度校验通过",
            "metrics": {"strings": len(strings)}}


def check(item):
    producer = (item.get("stage_results") or {}).get("produce", item.get("previous_result") or {})
    paths = producer.get("attachments", [])
    artifact = next((Path(p) for p in paths if Path(p).name == "strings.json" and Path(p).is_file()), None)
    if artifact is None:
        return {"verdict": "REWORK", "summary": "未收到 strings.json", "feedback": "请在制作回件中附上该文件的绝对路径。"}
    try:
        result = inspect_strings(artifact, item)
    except (ValueError, OSError) as exc:
        result = {"verdict": "REWORK", "summary": "strings.json 未通过检查", "feedback": str(exc)}
    result["attachments"] = [str(artifact)]
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--input", type=Path, required=True)
    parser.add_argument("--result-out", type=Path, required=True)
    args = parser.parse_args()
    result = check(json.loads(args.input.read_text("utf-8-sig")))
    args.result_out.write_text(json.dumps(result, ensure_ascii=False), "utf-8")

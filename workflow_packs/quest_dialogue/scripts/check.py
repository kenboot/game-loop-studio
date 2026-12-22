import argparse
import json
from collections import defaultdict
from pathlib import Path


def reachable(start, edges):
    seen = set(start)
    pending = list(seen)
    while pending:
        for target in edges[pending.pop()]:
            if target not in seen:
                seen.add(target)
                pending.append(target)
    return seen


def inspect_dialogue(path, item):
    document = json.loads(path.read_text("utf-8-sig"))
    if not isinstance(document, dict) or not isinstance(document.get("nodes"), list) or not document["nodes"]:
        raise ValueError("dialogue.json 需要非空的 nodes 列表。")
    graph = {}
    incoming = defaultdict(list)
    endings = []
    for node in document["nodes"]:
        if not isinstance(node, dict):
            raise ValueError("每个节点都应包含 id 和 text。")
        key = node.get("id")
        if not isinstance(key, str) or not key.strip() or key in graph:
            raise ValueError(f"节点 ID 为空或重复：{key!r}")
        if not isinstance(node.get("text"), str) or not node["text"].strip():
            raise ValueError(f"{key} 缺少显示给玩家的文本。")
        ending = node.get("ending", False)
        choices = node.get("choices", [])
        if type(ending) is not bool or not isinstance(choices, list) or bool(choices) == ending:
            raise ValueError(f"{key} 应有选择出口；结局需标记 ending 为 true 并移除出口。")
        graph[key] = []
        if ending:
            endings.append(key)
        labels = set()
        for choice in choices:
            if not isinstance(choice, dict):
                raise ValueError(f"{key} 的每个选择都需要 label 和 next。")
            label, target = choice.get("label"), choice.get("next")
            if not isinstance(label, str) or not label.strip() or label.strip() in labels:
                raise ValueError(f"{key} 的选项文案为空或重复。")
            if not isinstance(target, str) or not target.strip():
                raise ValueError(f"{key} 的选项 {label} 缺少目标节点。")
            labels.add(label.strip())
            graph[key].append(target)
            incoming[target].append(key)
    entry = document.get("entry")
    if not isinstance(entry, str) or entry not in graph:
        raise ValueError("entry 必须指向存在的入口节点。")
    for target, sources in incoming.items():
        if target not in graph:
            raise ValueError(f"{sources[0]} 指向不存在的节点 {target}。")
    isolated = graph.keys() - reachable([entry], graph)
    if isolated:
        raise ValueError("从入口无法到达：" + "、".join(sorted(isolated)))
    trapped = graph.keys() - reachable(endings, incoming)
    if trapped:
        raise ValueError("这些节点找不到通向结局的路线：" + "、".join(sorted(trapped)))
    minimum = item.get("metadata", {}).get("min_endings", 1)
    if type(minimum) is not int or minimum < 1:
        return {"verdict": "NEED_HUMAN", "summary": "请将任务书 min_endings 设为正整数。"}
    if len(endings) < minimum:
        raise ValueError(f"任务要求至少 {minimum} 个结局，当前只有 {len(endings)} 个。")
    return {"verdict": "PASS", "summary": f"{len(graph)} 个节点均可达，可走到 {len(endings)} 个结局",
            "metrics": {"nodes": len(graph), "endings": len(endings)}}


def check(item):
    producer = (item.get("stage_results") or {}).get("produce", item.get("previous_result") or {})
    paths = producer.get("attachments", [])
    artifact = next((Path(p) for p in paths if Path(p).name == "dialogue.json" and Path(p).is_file()), None)
    if artifact is None:
        return {"verdict": "REWORK", "summary": "未收到 dialogue.json", "feedback": "请在制作回件中附上该文件的绝对路径。"}
    try:
        result = inspect_dialogue(artifact, item)
    except (ValueError, OSError) as exc:
        result = {"verdict": "REWORK", "summary": "dialogue.json 未通过检查", "feedback": str(exc)}
    result["attachments"] = [str(artifact)]
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--input", type=Path, required=True)
    parser.add_argument("--result-out", type=Path, required=True)
    args = parser.parse_args()
    result = check(json.loads(args.input.read_text("utf-8-sig")))
    args.result_out.write_text(json.dumps(result, ensure_ascii=False), "utf-8")

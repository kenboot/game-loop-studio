import argparse
import json
from collections import deque
from pathlib import Path


def inspect_layout(path, item):
    rows = path.read_text("utf-8-sig").splitlines()
    if not rows or not rows[0] or any(len(row) != len(rows[0]) for row in rows):
        raise ValueError("地图必须是非空矩形，每一行的格数应相同。")
    markers = {"S": [], "E": [], "*": []}
    for y, row in enumerate(rows):
        for x, tile in enumerate(row):
            if tile in markers:
                markers[tile].append((x, y))
            elif tile not in "#.":
                raise ValueError(f"第 {y+1} 行第 {x+1} 列出现未知地块 {tile!r}。")
    if len(markers["S"]) != 1 or len(markers["E"]) != 1:
        raise ValueError("请设置恰好一个入口 S 和一个出口 E。")
    minimum = item.get("metadata", {}).get("min_objectives", 0)
    if type(minimum) is not int or minimum < 0:
        return {"verdict": "NEED_HUMAN", "summary": "任务书的 min_objectives 必须为非负整数"}
    if len(markers["*"]) < minimum:
        raise ValueError(f"任务要求 {minimum} 个目标点，地图只有 {len(markers['*'])} 个。")

    start = markers["S"][0]
    queue = deque([start])
    distance = {start: 0}
    while queue:
        x, y = queue.popleft()
        for nx, ny in ((x+1, y), (x-1, y), (x, y+1), (x, y-1)):
            if (0 <= ny < len(rows) and 0 <= nx < len(rows[ny])
                    and rows[ny][nx] != "#" and (nx, ny) not in distance):
                distance[nx, ny] = distance[x, y] + 1
                queue.append((nx, ny))
    for x, y in markers["E"] + markers["*"]:
        if (x, y) not in distance:
            raise ValueError(f"从入口到不了 {rows[y][x]}（第 {y+1} 行第 {x+1} 列），请检查连续的通路。")
    steps = distance[markers["E"][0]]
    return {"verdict": "PASS", "summary": f"入口到出口最短 {steps} 步，{len(markers['*'])} 个目标均可达",
            "metrics": {"exit_steps": steps, "reachable_tiles": len(distance)}}


def check(item):
    producer = (item.get("stage_results") or {}).get("produce", item.get("previous_result") or {})
    paths = producer.get("attachments", [])
    artifact = next((Path(p) for p in paths if Path(p).name == "layout.txt" and Path(p).is_file()), None)
    if artifact is None:
        return {"verdict": "REWORK", "summary": "未收到 layout.txt", "feedback": "请在制作回件中附上该文件的绝对路径。"}
    try:
        result = inspect_layout(artifact, item)
    except (ValueError, OSError) as exc:
        result = {"verdict": "REWORK", "summary": "layout.txt 未通过检查", "feedback": str(exc)}
    result["attachments"] = [str(artifact)]
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--input", type=Path, required=True)
    parser.add_argument("--result-out", type=Path, required=True)
    args = parser.parse_args()
    result = check(json.loads(args.input.read_text("utf-8-sig")))
    args.result_out.write_text(json.dumps(result, ensure_ascii=False), "utf-8")

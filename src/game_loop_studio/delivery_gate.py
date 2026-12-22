"""Check the files promised at the boundary between work items."""
import json
from pathlib import Path
import re

from .workflow import absolute_delivery, entry, pass_path, skip, stages

RECORD_NAME = re.compile(r"sign-?off|approval|签收|定调",re.I)


def readable_file(path, root, implicit):
    if implicit and any(part.startswith(".") for part in path.relative_to(root).parts):
        return False
    if not path.is_file() or not path.resolve().is_relative_to(root):
        return False
    try:
        with path.open("rb") as stream:
            return bool(stream.read(1))
    except OSError:
        return False


def external_delivery(flow, metadata):
    """A file-producing flow whose executable stages this item's route skips entirely."""
    if not metadata.get("delivery") or metadata.get("outputs") == []:
        return False
    nodes = stages(flow)
    file_check = False
    for stage in pass_path(nodes[entry(flow)],nodes):
        if stage["kind"] in ("agent", "script"):
            if not skip(stage, metadata):
                return False
            file_check |= stage.get("script") == "scripts/deliverables_check.py"
    return file_check


def inspect(flow, metadata, *, all_matches=False):
    """Read one match per pattern during polling and include every match in a worker's handoff."""
    if isinstance(metadata, str):
        metadata = json.loads(metadata)
    try:
        directory = absolute_delivery(flow,metadata).get("delivery")
    except (ValueError,OSError,RuntimeError) as exc:
        return [],f"等待交付：{exc}"
    if not isinstance(directory, str) or not directory.strip():
        return [], ""
    wanted = metadata.get("outputs")
    implicit = not wanted
    if not wanted:
        if not external_delivery(flow, metadata):
            return [], ""
        wanted = ["**/*"]
    return listed_files(directory,wanted,all_matches=all_matches,implicit=implicit)


def listed_files(directory, wanted, *, all_matches=False, implicit=False):
    """Resolve declared names and relative globs to readable files in the delivery directory."""
    if isinstance(wanted, str):
        wanted = [wanted]
    if not isinstance(wanted, list):
        return [], "交付清单 outputs 应为文件名或相对路径列表"
    files, missing = [], []
    try:
        root = Path(directory).resolve()
        for pattern in wanted:
            if not isinstance(pattern, str) or not pattern.strip() or Path(pattern).anchor or ".." in Path(pattern).parts:
                return [], f"交付清单含无效的相对路径：{pattern}"
            matches = (p for p in root.glob(pattern) if readable_file(p, root, implicit))
            if all_matches:
                paths = sorted(matches)
            else:
                first = next(matches, None)
                paths = [first] if first else []
            if not paths:
                missing.append("非空交付文件" if pattern == "**/*" else pattern)
            else:
                files.extend(str(path) for path in paths)
    except (OSError, ValueError, RuntimeError) as exc:
        return [], f"等待交付：无法核对 {directory}（{exc}）"
    return list(dict.fromkeys(files)), ("等待交付：" + str(root) + " 缺少可读的非空文件 " + "、".join(missing) if missing else "")


def listed_signoffs(metadata):
    outputs = metadata.get("outputs")
    if not isinstance(outputs,list):
        return {}
    records = {}
    for output in outputs:
        if not isinstance(output,str):
            continue
        rel = output.replace("\\","/")
        path = Path(rel)
        if path.suffix.lower() == ".md" and not path.anchor and ".." not in path.parts and not any(c in rel for c in "*?[]"):
            if "project-review" in path.parts[:-1] or RECORD_NAME.search(path.name):
                records[output] = rel
    return records


def before_gate(flow, stage, metadata, *, pending_signoff=False):
    """Later production may still be responsible for the final outputs."""
    nodes = stages(flow)
    for upcoming in pass_path(stage,nodes):
        if upcoming["kind"] in ("agent", "script") and not skip(upcoming, metadata):
            return ""
    if pending_signoff and (records := listed_signoffs(metadata)):
        # The human decision supplies these records. Everything else must already be present.
        delivery = absolute_delivery(flow,metadata).get("delivery")
        if isinstance(delivery,str) and delivery.strip():
            root = Path(delivery).resolve()
            def awaits_signature(output):
                if not isinstance(output,str) or output not in records:
                    return False
                path = (root/records[output]).resolve()
                return path.is_relative_to(root) and not path.exists()
            metadata = {**metadata, "outputs": [out for out in metadata["outputs"] if not awaits_signature(out)]}
    from .production_boundary import delivery_problem
    return delivery_problem(flow,metadata) or inspect(flow, metadata)[1]


CHECKPOINT = "首样确认"


def awaiting_confirmation(db, item, metadata):
    """The confirmation a work order asks of the project side before it counts as done (metadata.confirm, e.g. 「先交
    .1 定调，项目方实机确认方向后再做其余各张」), while nobody has given it; else ''.

    A flow with a sign-off stage gets it there. A flow without one (e.g. a custom flow)
    still stops the sample at its end for a person to approve, so the rest does not start on an unconfirmed sample."""
    if isinstance(metadata, str):
        metadata = json.loads(metadata or "{}")
    asked = str(metadata.get("confirm") or "").strip()
    if not asked:
        return ""
    last = db.execute("""SELECT action FROM decisions WHERE item=? AND reason='STAGE_NEED_HUMAN' AND resolved IS NOT NULL
                         ORDER BY resolved DESC,id DESC LIMIT 1""",(item,)).fetchone()
    return "" if last and last[0]=="approve" else asked


def checkpoint_question(asked):
    return (f"{CHECKPOINT}：{asked}\n请查看本项交付后批准，批准时写下的意见会交给依赖本项的工作项；"
            "不满意就附意见打回制作阶段。")


def arrival_status(flow, target, metadata):
    if stages(flow)[target]["kind"] == "terminal" and not inspect(flow, metadata)[1]:
        return "DONE"
    return "QUEUED"

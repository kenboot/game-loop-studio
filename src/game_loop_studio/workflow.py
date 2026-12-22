"""Validation shared by the designer, importer and scheduler."""
import json
import re
from functools import lru_cache
from pathlib import Path

import yaml

VERDICTS = ("PASS", "REWORK", "NEED_HUMAN", "BLOCKED")
MODEL_BACKENDS = ("codex", "agy", "kimi")
def _adapter(backend):
    from .adapters import get
    return get(backend) is not None


SKIP = re.compile(r"item\.metadata\.([A-Za-z_]\w*)\s*(==|!=)\s*(['\"])(.*?)\3")


class UniqueLoader(yaml.SafeLoader):
    def construct_mapping(self, node, deep=False):
        pairs = self.construct_pairs(node, deep=deep)
        try:
            mapping = dict(pairs)
        except TypeError as exc:
            raise ValueError("YAML 键必须是标量") from exc
        if len(mapping) != len(pairs):
            raise ValueError("YAML 有重复的键")
        return mapping


@lru_cache(maxsize=32)
def parse(source):
    try:
        return yaml.load(source, Loader=UniqueLoader)
    except yaml.YAMLError as exc:
        raise ValueError(str(exc)) from exc


def pack_file(base, relative):
    if not isinstance(relative, str) or not relative:
        raise ValueError("缺少工作流包文件路径")
    path = (base / relative).resolve()
    if not path.is_relative_to(base.resolve()) or not path.is_file():
        raise ValueError(f"包内文件不存在或路径越界：{relative}")
    return path


def stages(flow):
    return {s["id"]: s for s in flow["stages"]}


def pass_path(stage, by_id):
    """Follow PASS through current or historical stages until a terminal or a repeated stage."""
    visited = set()
    while stage["id"] not in visited:
        yield stage
        if stage["kind"]=="terminal":
            return
        visited.add(stage["id"])
        stage = by_id[stage["transitions"]["PASS"]]
    raise ValueError(f"阶段 {stage['id']} 的 PASS 路径形成无上限循环，请使用 REWORK 回路")


def strings(value):
    return isinstance(value, list) and all(isinstance(v, str) and v for v in value)


def validate(source, base):
    flow = parse(source)
    if not isinstance(flow, dict) or flow.get("schema_version") != 1:
        raise ValueError("工作流需要 schema_version: 1")
    for field in ("id", "name"):
        if not isinstance(flow.get(field), str) or not flow[field].strip():
            raise ValueError(f"工作流缺少 {field}")
    nodes = flow.get("stages")
    if not isinstance(nodes, list) or not nodes:
        raise ValueError("工作流至少需要一个阶段")
    for s in nodes:
        if not isinstance(s, dict) or not isinstance(s.get("id"),str) or not re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]*",s["id"]):
            raise ValueError("阶段 ID 必须以字母开头，只能包含字母、数字、下划线或短横线")
        if not isinstance(s.get("name"), str) or not s["name"].strip():
            raise ValueError(f"{s['id']} 缺少名称")
    by_id = stages(flow)
    if len(by_id) != len(nodes):
        raise ValueError("阶段 ID 重复")
    defaults = flow.get("defaults", {})
    caps = flow.get("capabilities", {})
    spaces = flow.get("workspaces", {})
    if not all(isinstance(v, dict) for v in (defaults, caps, spaces)):
        raise ValueError("defaults、capabilities 和 workspaces 必须是映射")
    produce = defaults.get("produce_timeout_sec", 1)
    if type(produce) is not int or produce < 1:
        raise ValueError("defaults.produce_timeout_sec 的数值无效")
    for key, ws in spaces.items():
        if not isinstance(ws, dict) or not isinstance(ws.get("path"), str):
            raise ValueError(f"工作区 {key} 缺少路径")
        if ws.get("git_write") and ws.get("worktree_mode","dedicated_worktree") not in ("dedicated_worktree","in_place_if_clean"):
            raise ValueError(f"{key}：Git 写入策略无效")
    contexts = flow.get("context_files",[])
    if not isinstance(contexts,list) or any(not isinstance(c,dict) or not isinstance(c.get("id"),str) or
           c.get("workspace") not in spaces or not isinstance(c.get("rel_path"),str) or
           c.get("mode","read") not in ("read","append_note") for c in contexts):
        raise ValueError("上下文文件定义无效")
    importer = flow.get("importer")
    if importer is not None:
        if not isinstance(importer,dict) or not isinstance(importer.get("label","同步任务清单"),str):
            raise ValueError("importer 需要包含 script，可选 label")
        pack_file(base,importer.get("script"))
    planning = flow.get("planning")
    if planning is not None:
        if not isinstance(planning,dict):
            raise ValueError("planning 需要包含 prompt_file")
        pack_file(base,planning.get("prompt_file"))
    if not isinstance(flow.get("description",""),str):
        raise ValueError("description 需要是文本")
    refs = {c["id"]:c for c in contexts}
    if len(refs)!=len(contexts):
        raise ValueError("上下文文件 ID 重复")
    edges = {}
    for s in nodes:
        sid, kind = s["id"], s.get("kind")
        if kind not in ("agent", "script", "human_gate", "terminal"):
            raise ValueError(f"{sid}：未知阶段类型")
        game_role = s.get("game_project")
        if game_role is not None and (game_role not in ("write","test","evidence") or kind not in ("agent","script")):
            raise ValueError(f"{sid}：游戏工程阶段需要注明 write、test 或 evidence")
        if "files_rework" in s and s["files_rework"] not in by_id:
            raise ValueError(f"{sid}：只交付文件的返修目标不存在")
        if "files_question" in s and (kind!="human_gate" or not isinstance(s["files_question"],str)):
            raise ValueError(f"{sid}：文件签收问题只能用于人工签收阶段")
        required = s.get("required_capabilities", [])
        needs = s.get("requires", [])
        if not strings(needs) or any(not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*(\.[A-Za-z_][A-Za-z0-9_]*)*",k) for k in needs):
            raise ValueError(f"{sid}：requires 需要是工单字段名列表，例如 [delivery, budget.max_triangles]")
        if "review_order" in s:
            order=s["review_order"]
            if (kind!="agent" or not strings(order) or not order or len(set(order))!=len(order)
                or not isinstance(s.get("worker_routes",{}),dict)
                or any(b not in ("codex","agy") or b not in s.get("worker_routes",order) for b in order)):
                raise ValueError(f"{sid}：验收顺序需要填写不重复的可用验收后端")
        if type(s.get("use_item_pin",True)) is not bool:
            raise ValueError(f"{sid}：是否沿用指定工人需要布尔值")
        if "worker_routes" in s:
            workers = s["worker_routes"]
            if (kind!="agent" or not isinstance(workers,dict) or not workers
                or any((b not in MODEL_BACKENDS and not _adapter(b)) or not isinstance(filters,dict)
                       or any(not isinstance(k,str) or not isinstance(v,str) for k,v in filters.items())
                       for b,filters in workers.items())):
                raise ValueError(f"{sid}：工人分配规则无效")
        if not strings(required) or set(required) - caps.keys():
            raise ValueError(f"{sid}：能力标签未声明")
        if not strings(s.get("locks", [])):
            raise ValueError(f"{sid}：锁应为名称列表")
        if s.get("workdir") and s["workdir"] not in spaces:
            raise ValueError(f"{sid}：引用了未知工作区")
        if s.get("lock_scope",None) not in (None,"delivery","workspace"):
            raise ValueError(f"{sid}：lock_scope 只能是 delivery（只锁本项交付目录）或 workspace（锁整个工作区）")
        if s.get("git_commit") and not spaces.get(s.get("workdir"),{}).get("git_write"):
            raise ValueError(f"{sid}：提交需要启用 Git 写保护的工作区")
        if not strings(s.get("context_writes",[])) or any(k not in refs or refs[k].get("mode")!="append_note"
            or refs[k]["workspace"]!=s.get("workdir") for k in s.get("context_writes",[])):
            raise ValueError(f"{sid}：追加权限必须指向当前工作区的 append_note 文件")
        if s.get("context_writes") and not s.get("git_commit"):
            raise ValueError(f"{sid}：追加记录需要配置本地提交")
        if s.get("prepare_script"):
            pack_file(base,s["prepare_script"])
        if s.get("scene_review_prompt"):
            if kind!="agent" or not s.get("prepare_script"):
                raise ValueError(f"{sid}：现场复验提示词只用于带准备脚本的模型阶段")
            pack_file(base,s["scene_review_prompt"])
        if not isinstance(s.get("rework_prompt",""),str):
            raise ValueError(f"{sid}：返修提示需要是文本")
        outputs = s.get("changed_outputs",[])
        if not strings(outputs) or any(Path(p).is_absolute() or ".." in Path(p).parts for p in outputs):
            raise ValueError(f"{sid}：changed_outputs 应为交付目录内的相对通配路径列表")
        if outputs and kind!="agent":
            raise ValueError(f"{sid}：只有模型阶段可以要求交付文件变更")
        if s.get("sandbox_mode","workspace-write") not in ("read-only","workspace-write","danger-full-access"):
            raise ValueError(f"{sid}：Codex 沙箱配置无效")
        if kind in ("agent", "script"):
            pack_file(base, s.get("prompt_file" if kind == "agent" else "script"))
        if s.get("skip_if") and not SKIP.fullmatch(str(s["skip_if"])):
            raise ValueError(f"{sid}：skip_if 应使用 item.metadata.字段 == '值' 或 != '值'")
        for key, default, minimum in (("timeout_sec", 1800, 1), ("max_reworks", 3, 0)):
            value = s.get(key, defaults.get("rework_cap" if key == "max_reworks" else key, default))
            if type(value) is not int or value < minimum:
                raise ValueError(f"{sid}：{key} 的数值无效")
        ui = s.get("ui", {})
        if not isinstance(ui, dict) or any(type(ui.get(k, 0)) not in (int, float) for k in ("x","y")):
            raise ValueError(f"{sid}：画布坐标无效")
        routes = s.get("transitions", {})
        if not isinstance(routes, dict) or routes.keys() - set(VERDICTS):
            raise ValueError(f"{sid}：跳转条件无效")
        if kind == "terminal" and routes or kind != "terminal" and "PASS" not in routes:
            raise ValueError(f"{sid}：普通阶段需要 PASS 出口，终点不能有出口")
        for verdict, target in routes.items():
            if verdict in ("NEED_HUMAN", "BLOCKED"):
                if target != {"NEED_HUMAN":"__HUMAN__", "BLOCKED":"__BLOCKED__"}[verdict]:
                    raise ValueError(f"{sid}：人工结论必须进入审批台")
            elif not isinstance(target, str) or target not in by_id:
                raise ValueError(f"{sid}：目标阶段 {target} 不存在")
        edges[sid] = [t for v, t in routes.items() if v in ("PASS", "REWORK")]
    entry = flow.get("entry", nodes[0]["id"])
    if entry not in by_id:
        raise ValueError("入口阶段不存在")
    from .work_order import validate_sections
    validate_sections(flow)
    from .consistency import validate as validate_consistency
    validate_consistency(flow)
    pending, seen = [entry], set()
    while pending:
        current = pending.pop()
        if current not in seen:
            seen.add(current)
            pending.extend(edges[current])
    if seen != by_id.keys():
        raise ValueError("从入口无法到达：" + "、".join(sorted(by_id.keys() - seen)))
    checked = set()
    for node in nodes:
        path = []
        for stage in pass_path(node,by_id):
            if stage["id"] in checked:
                break
            path.append(stage["id"])
        checked.update(path)
    return flow


def entry(flow):
    return flow.get("entry", flow["stages"][0]["id"])


def skip(stage, metadata):
    if expr := stage.get("skip_if"):
        field, op, _, value = SKIP.fullmatch(expr).groups()
        return (metadata.get(field) == value) == (op == "==")
    return False


def verdict(data):
    if not isinstance(data, dict) or data.get("verdict") not in VERDICTS:
        raise ValueError("工人没有返回有效的 verdict")
    if not isinstance(data.get("summary"), str) or not data["summary"].strip():
        raise ValueError("工人结论缺少 summary")
    if not isinstance(data.get("feedback", ""), str) or not strings(data.get("attachments", [])):
        raise ValueError("工人的反馈或证据格式无效")
    if not isinstance(data.get("metrics", {}), dict) or not isinstance(data.get("notes_for_context",""), str):
        raise ValueError("工人的指标或备注格式无效")
    if data.get("review_disposition", "standard") not in ("standard", "external_evidence"):
        raise ValueError("工人的复核处理类型无效")
    return data


def is_review(stage):
    return stage.get("kind") == "agent" and (
        "review" in stage.get("required_capabilities", []) or "review_order" in stage
    )


def maker_stage(flow):
    """The stage a comment on the result goes back to: where the flow's own checks send rework (the stage that makes
    the files), else the first production stage."""
    from collections import Counter
    by_id = {s.get("id"): s for s in flow.get("stages", [])}
    reworked = Counter(
        s["transitions"]["REWORK"]
        for s in flow.get("stages", [])
        if isinstance(s.get("transitions"), dict) and s["transitions"].get("REWORK") in by_id
    )
    for sid, _ in reworked.most_common():
        if by_id[sid].get("kind") == "agent":
            return sid
    for stage in flow.get("stages", []):
        if stage.get("kind") == "agent" and "produce" in stage.get("required_capabilities", []) and not is_review(stage):
            return stage["id"]
    for stage in flow.get("stages", []):
        if stage.get("kind") == "agent":
            return stage["id"]
    raise ValueError("这个模板没有制作阶段，不能按意见返修")


def encode(obj):
    return json.dumps(obj, ensure_ascii=False)


def delivery_base(flow):
    """The workspace a relative metadata.delivery is written in: the first producing stage's writable workdir,
    else the flow's only writable workspace. None when neither exists."""
    spaces = flow.get("workspaces") or {}
    writable = {k for k, v in spaces.items() if isinstance(v, dict) and v.get("access") == "write" and v.get("path")}
    for stage in flow.get("stages", []):
        if stage.get("kind") in ("agent", "script") and stage.get("workdir") in writable:
            return Path(spaces[stage["workdir"]]["path"])
    return Path(spaces[next(iter(writable))]["path"]) if len(writable) == 1 else None


def absolute_delivery(flow, metadata):
    """metadata with a relative delivery folder anchored to the producing workspace.

    The producer writes a relative folder inside its own workdir, while the basic check, locks and handoffs run
    elsewhere; without an anchor each of them resolves the same text to a different directory."""
    value = metadata.get("delivery") if isinstance(metadata, dict) else None
    if not isinstance(value, str) or not value.strip() or Path(value).is_absolute():
        return metadata
    base = delivery_base(flow)
    if base is None:
        return metadata
    target = (base / value.strip()).resolve()
    if not target.is_relative_to(base.resolve()):
        raise ValueError(f"交付目录越出制作工作区：{value}")
    return {**metadata, "delivery": str(target)}

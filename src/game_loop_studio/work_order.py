"""类型化工单：模板写明要什么、交什么，工单在开工前一次备齐、当场校验。

模板的 workflow.yaml 可以有三段声明（都可省略；有任意一段的模板就是「类型化模板」）：

    inputs:          # 开工前放进托管项目库的文件槽位
      - {id: reference, label: 参考音频, kinds: [.wav, .mp3], many: true}
    fields:          # 每个工作项的 metadata 字段（点号表示嵌套）
      - {id: audio.channels, label: 声道, type: choice, choices: [1, 2], required: true}
      - {id: audio.sample_rate, label: 采样率, type: integer, profile: audio.sample_rate, default: 48000}
    deliverables:    # 每个工作项必须交的文件（相对交付目录的文件名或通配）
      - {id: audio, label: 音频文件, pattern: "*.wav", required: true}

字段取值的顺序：工作项自己写的 → 工作室档案（profile 指定的键）→ 模板默认值。必填字段三处都没有，任务书就不能确认。
本模块只依赖标准库，流程校验、任务书确认和托管项目库共用。"""
import re

SLOT_ID = re.compile(r"[a-z][a-z0-9_]*")
FIELD_ID = re.compile(r"[A-Za-z_][A-Za-z0-9_]*(\.[A-Za-z_][A-Za-z0-9_]*)*")
TYPES = ("text","integer","number","boolean","choice","list")
TRUE,FALSE = {"true","yes","y","1","是","对","循环"},{"false","no","n","0","否","不","不循环"}


def typed(flow):
    return any(flow.get(k) for k in ("inputs","fields","deliverables","acceptance"))


def slots(flow):
    return list(flow.get("inputs") or [])


def fields(flow):
    return list(flow.get("fields") or [])


def deliverables(flow):
    return list(flow.get("deliverables") or [])


def criteria_classes(flow):
    """The kinds of acceptance criteria every item of this template must have (section `acceptance`)."""
    return list(flow.get("acceptance") or [])


PLACEHOLDER = re.compile(r"\{([A-Za-z_][A-Za-z0-9_.]*)\}")


def tag(cls):
    return "【"+cls.get("label",cls["id"])+"】"


def cover(flow, metadata):
    """Make an item's acceptance criteria cover every class the template asks for.

    A criterion counts for a class when it starts with the class tag (【规格】…). A class whose `template` names
    fields is always generated from them, so the checkable part (durations, sizes, formats) is there and agrees
    with the work order and the check script. A class with a plain `template` uses it only when nothing covers
    it; a class without one takes the first untagged line, or is reported missing.
    Returns (metadata, missing classes as (id, label, message))."""
    out = dict(metadata or {})
    lines = out.get("acceptance")
    if isinstance(lines,str):
        lines = [part.strip() for part in re.split(r"[\n；;]",lines) if part.strip()]
    lines = [str(line).strip() for line in (lines if isinstance(lines,list) else []) if str(line).strip()]
    missing = []
    classes = criteria_classes(flow)
    tags = tuple(tag(c) for c in classes)
    required = {f["id"] for f in fields(flow) if f.get("required")}
    for cls in classes:
        template = cls.get("template") or ""
        keys = PLACEHOLDER.findall(template)
        if keys:
            # Numbers from the work order: the fields are their one source (the check script reads the same
            # fields), so a hand-written line of this class is replaced and the criteria never disagree with it.
            values = {key:lookup(out,key) for key in keys}
            if all(v not in (None,"",[]) for v in values.values()):
                text = tag(cls)+PLACEHOLDER.sub(lambda m:format_value(values[m.group(1)]),template)
                lines = [line for line in lines if not line.startswith(tag(cls))]+[text]
                continue
            if any(key in required for key,v in values.items() if v in (None,"",[])):
                continue          # the missing field is already reported; one problem, one message
            if any(line.startswith(tag(cls)) for line in lines):
                continue
        else:
            if any(line.startswith(tag(cls)) for line in lines):
                continue          # written for this item: more specific than any default
            if template:
                lines.append(tag(cls)+template)
                continue
            loose = next((i for i,line in enumerate(lines) if not line.startswith(tags)),None)
            if loose is not None:
                # Free-text criteria are the hand-written kind: the first untagged line stands for this class.
                lines[loose] = tag(cls)+lines[loose]
                continue
        hint = f"（{cls['hint']}）" if cls.get("hint") else ""
        missing.append((cls["id"],cls.get("label",cls["id"]),
                        f"验收标准缺少「{cls.get('label',cls['id'])}」一类{hint}，请写一条以{tag(cls)}开头的标准"))
    if lines:
        out["acceptance"] = lines
    return out,missing


def format_value(value):
    if isinstance(value,bool):
        return "是" if value else "否"
    if isinstance(value,float) and value.is_integer():
        return str(int(value))
    if isinstance(value,list):
        return "～".join(format_value(v) for v in value)
    return str(value)


def validate_sections(flow):
    """Raise ValueError when a template's inputs / fields / deliverables declaration is malformed."""
    for key in ("inputs","fields","deliverables","acceptance"):
        if key in flow and not isinstance(flow[key],list):
            raise ValueError(f"{key} 需要是列表")
    seen = set()
    for slot in slots(flow):
        if not isinstance(slot,dict) or not isinstance(slot.get("id"),str) or not SLOT_ID.fullmatch(slot["id"]):
            raise ValueError("inputs 每项需要 id（小写字母开头，可含数字和下划线）")
        if slot["id"] in seen:
            raise ValueError(f"输入槽位 {slot['id']} 重复")
        seen.add(slot["id"])
        kinds = slot.get("kinds",[])
        if not isinstance(kinds,list) or any(not isinstance(k,str) or not re.fullmatch(r"\.[A-Za-z0-9]+",k) for k in kinds):
            raise ValueError(f"输入槽位 {slot['id']}：kinds 需要是扩展名列表，例如 [.wav, .mp3]")
        for flag in ("required","many"):
            if not isinstance(slot.get(flag,False),bool):
                raise ValueError(f"输入槽位 {slot['id']}：{flag} 需要是 true 或 false")
    seen = set()
    for field in fields(flow):
        if not isinstance(field,dict) or not isinstance(field.get("id"),str) or not FIELD_ID.fullmatch(field["id"]):
            raise ValueError("fields 每项需要 id（metadata 字段名，点号表示嵌套，例如 audio.channels）")
        if field["id"] in seen:
            raise ValueError(f"字段 {field['id']} 重复")
        seen.add(field["id"])
        kind = field.get("type","text")
        if kind not in TYPES:
            raise ValueError(f"字段 {field['id']}：type 只能是 {'、'.join(TYPES)}")
        if kind=="choice" and (not isinstance(field.get("choices"),list) or not field["choices"]):
            raise ValueError(f"字段 {field['id']}：choice 类型需要 choices 列表")
        if not isinstance(field.get("required",False),bool):
            raise ValueError(f"字段 {field['id']}：required 需要是 true 或 false")
        if "profile" in field and (not isinstance(field["profile"],str) or not FIELD_ID.fullmatch(field["profile"])):
            raise ValueError(f"字段 {field['id']}：profile 需要是工作室档案里的键，例如 audio.sample_rate")
        if "default" in field:
            _,problem = coerce(field,field["default"])
            if problem:
                raise ValueError(f"字段 {field['id']}：默认值{problem}")
    seen = set()
    for item in deliverables(flow):
        if not isinstance(item,dict) or not isinstance(item.get("id"),str) or not SLOT_ID.fullmatch(item["id"]):
            raise ValueError("deliverables 每项需要 id（小写字母开头）")
        if item["id"] in seen:
            raise ValueError(f"交付项 {item['id']} 重复")
        seen.add(item["id"])
        pattern = item.get("pattern")
        if not isinstance(pattern,str) or not pattern.strip() or pattern.startswith(("/","\\")) or ":" in pattern or ".." in pattern:
            raise ValueError(f"交付项 {item['id']}：pattern 需要是交付目录内的相对文件名或通配，例如 *.wav")
        if not isinstance(item.get("required",True),bool):
            raise ValueError(f"交付项 {item['id']}：required 需要是 true 或 false")
    seen = set()
    declared = {f["id"] for f in fields(flow)}
    for cls in criteria_classes(flow):
        if not isinstance(cls,dict) or not isinstance(cls.get("id"),str) or not SLOT_ID.fullmatch(cls["id"]):
            raise ValueError("acceptance 每项需要 id（小写字母开头），表示一类验收标准")
        if cls["id"] in seen:
            raise ValueError(f"验收标准类别 {cls['id']} 重复")
        seen.add(cls["id"])
        for key in ("label","hint","template"):
            if key in cls and not isinstance(cls[key],str):
                raise ValueError(f"验收标准类别 {cls['id']}：{key} 需要是文字")
        unknown = [k for k in PLACEHOLDER.findall(cls.get("template","")) if k not in declared]
        if unknown:
            raise ValueError(f"验收标准类别 {cls['id']}：template 引用了没有声明的字段 {'、'.join(unknown)}")


def lookup(data, key):
    value = data
    for part in key.split("."):
        if not isinstance(value,dict) or part not in value:
            return None
        value = value[part]
    return value


def assign(data, key, value):
    parts = key.split(".")
    node = data
    for part in parts[:-1]:
        if not isinstance(node.get(part),dict):
            node[part] = {}
        node = node[part]
    node[parts[-1]] = value


def coerce(field, value):
    """(value, problem): the value in the field's type, or a description of why it does not fit."""
    kind = field.get("type","text")
    try:
        if kind=="integer":
            if isinstance(value,bool):
                raise ValueError
            number = float(value) if isinstance(value,str) else value
            if not isinstance(number,(int,float)) or int(number)!=number:
                raise ValueError
            return int(number),""
        if kind=="number":
            if isinstance(value,bool) or not isinstance(value,(int,float,str)):
                raise ValueError
            return (value if isinstance(value,(int,float)) else float(value.strip())),""
        if kind=="boolean":
            if isinstance(value,bool):
                return value,""
            text = str(value).strip().lower()
            if text in TRUE:
                return True,""
            if text in FALSE:
                return False,""
            raise ValueError
        if kind=="choice":
            for choice in field["choices"]:
                if value==choice or str(value).strip()==str(choice):
                    return choice,""
            return value,"不在可选值 "+"、".join(map(str,field["choices"]))+" 中"
        if kind=="list":
            if isinstance(value,list):
                return value,""
            if isinstance(value,str):
                return [p.strip() for p in re.split(r"[，,、；;\n]",value) if p.strip()],""
            raise ValueError
        if isinstance(value,(dict,list)):
            raise ValueError
        return str(value),""
    except (ValueError,TypeError,OverflowError):
        return value,{"integer":"需要是整数","number":"需要是数字","boolean":"需要是 是/否","list":"需要是列表"}.get(kind,"格式不对")


def resolve(flow, metadata, profile=None):
    """Fill every declared field: the item's own value, else the studio profile, else the default.

    Returns (metadata, problems); problems are (field id, label, message) for required fields nobody filled and
    values of the wrong type."""
    out = dict(metadata or {})
    profile = profile or {}
    problems = []
    for field in fields(flow):
        key,label = field["id"],field.get("label",field["id"])
        value = lookup(out,key)
        if value in (None,"",[]) and field.get("profile"):
            value = lookup(profile,field["profile"])
        if value in (None,"",[]) and "default" in field:
            value = field["default"]
        if value in (None,"",[]):
            if field.get("required"):
                hint = f"，也可以写进工作室档案的 {field['profile']}" if field.get("profile") else ""
                problems.append((key,label,f"缺少「{label}」（metadata.{key}）{hint}"))
            continue
        value,problem = coerce(field,value)
        if problem:
            problems.append((key,label,f"「{label}」{problem}"))
            continue
        out = _copy_path(out,key)
        assign(out,key,value)
    return out,problems


def _copy_path(data, key):
    """Copy the dicts along key so filling a field never edits a dict shared with other rows."""
    out = dict(data)
    node = out
    for part in key.split(".")[:-1]:
        child = node.get(part)
        node[part] = dict(child) if isinstance(child,dict) else {}
        node = node[part]
    return out


def output_patterns(flow):
    return [d["pattern"] for d in deliverables(flow) if d.get("required",True)]

"""出处核对：工单要求「必须用真实录音，不接受程序合成」时，交付里要能查到用了哪些录音、每条录音的授权。

工作台听不出一条声音是不是合成的，但能核对事实：交付目录里有没有原始录音，授权说明有没有逐条写到它们。
这两条在基础核验通过时由工作台再查一遍（与流程包里的核验脚本无关，所有任务组都一样）；缺了就退回制作阶段。
听感上是否像实录、每个成品用了哪条录音，交给复核按 RULE 逐条核对。"""
import re
from pathlib import Path

ASKS = re.compile(r"真实录音|实录|真实音源|不接受(?:程序|算法)?合成|不得(?:用|使用)?(?:程序|算法)?合成|"
                  r"real[- ]world recordings?|field recordings?|no (?:procedural|synthesi[sz]ed)",re.I)
AUDIO = {".wav",".flac",".mp3",".ogg",".aif",".aiff",".m4a"}
SOURCE_DIRS = ("sources","source","raw","原始录音","素材原始","recordings")
RIGHTS = re.compile(r"rights|licen[cs]e|credits|授权|版权|来源",re.I)

RULE = ("本工单要求使用真实录音、不接受程序合成：原始录音放在交付目录的 sources/ 下，授权说明（rights.md）逐条写明每个原始录音文件"
        "（写出文件名或音源编号）的来源、权利人和使用限制。复核时逐个成品核对它用了哪条原始录音、听感是否为实录；"
        "查不到原始录音、或听起来是程序生成的成品，判 REWORK。")


def required(metadata):
    if not isinstance(metadata,dict):
        return False
    text = " ".join(str(metadata.get(k) or "") for k in ("instruction","acceptance","brief_goal"))
    return bool(ASKS.search(text))


def _sources(root):
    found = []
    for path in root.rglob("*"):
        if (path.is_file() and path.suffix.lower() in AUDIO
                and any(part.lower() in SOURCE_DIRS for part in path.relative_to(root).parts[:-1])):
            found.append(path)
    return found


def _rights_text(root):
    parts = []
    for path in root.rglob("*"):
        rel = path.relative_to(root)
        if (path.is_file() and path.suffix.lower() in (".md",".txt",".csv") and RIGHTS.search(path.name)
                and "project-review" not in rel.parts and path.stat().st_size<=2_000_000):
            try:
                parts.append(path.read_text("utf-8-sig"))
            except (OSError,UnicodeDecodeError):
                pass
    return "\n".join(parts).casefold()


def listed(path, rights):
    """Whether the rights text names this recording: its file name, its stem, or a catalogue number in its name."""
    name = path.name.casefold()
    if name in rights or path.stem.casefold() in rights:
        return True
    return any(number in rights for number in re.findall(r"\d{4,}",name))


def problems(metadata):
    """What the delivery lacks for an order that asks for real recordings; [] when it does not ask or nothing lacks."""
    if not required(metadata):
        return []
    delivery = metadata.get("delivery")
    root = Path(delivery) if isinstance(delivery,str) and delivery.strip() else None
    if root is None or not root.is_dir():
        return []
    sources = _sources(root)
    if not sources:
        return ["工单要求真实录音，但交付目录里没有原始录音（应放在 sources/ 下）"]
    rights = _rights_text(root)
    if not rights:
        return ["工单要求真实录音，但交付目录里没有授权说明（rights.md）"]
    missing = [p.relative_to(root).as_posix() for p in sources if not listed(p,rights)]
    if missing:
        return ["授权说明没有写到这些原始录音（写出文件名或音源编号、来源、权利人和使用限制）："+"、".join(missing[:12])]
    return []

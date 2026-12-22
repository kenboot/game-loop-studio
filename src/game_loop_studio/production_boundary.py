"""Filesystem limits shared by dispatch, execution and recursive imports."""
import os
import zipfile
from pathlib import Path, PurePosixPath

from .delivery_access import inspect_path


PROJECT_SIDE = "游戏工程接入与实机验收由项目侧执行。Studio 只交付本项改动、资源和独立预览证据。"
CACHE_DIRS = {".git", ".godot", ".gls-worktrees"}


def game_root(path):
    return ((path/"project.godot").is_file() or
            ((path/"Assets").is_dir() and (path/"ProjectSettings").is_dir()) or
            (path.is_dir() and next(path.glob("*.uproject"), None) is not None))


def game_references(flow):
    return {inspect_path(spec["path"],Path.resolve) for key, spec in ((flow or {}).get("workspaces") or {}).items()
            if key == "game" or inspect_path(spec["path"],game_root)}


def check_write(path, home=None, references=()):
    path = inspect_path(path,Path.resolve)
    legacy = (home and path.is_relative_to(inspect_path(Path(home)/"integration",Path.resolve))) or any(
        p.name.lower() == "integration" and inspect_path(p.parent/"studio.db",Path.is_file) for p in (path,*path.parents))
    if legacy:
        raise ValueError(f"旧工程副本目录已停用：{path}。{PROJECT_SIDE}")
    if any(p.name.lower() in CACHE_DIRS or inspect_path(p,game_root) for p in (path, *path.parents)):
        raise ValueError(f"交付位置位于游戏工程或缓存中：{path}。{PROJECT_SIDE}")
    for reference in references:
        ref = inspect_path(reference,Path.resolve)
        if ref.is_relative_to(path) or path.is_relative_to(ref):
            raise ValueError(f"写入位置与只读游戏工程重叠：{path}。{PROJECT_SIDE}")


def check_job(home, flow, stage, metadata):
    from .inputs import delivery_of
    spaces = flow.get("workspaces") or {}
    if (metadata.get("executor") or metadata.get("execution_owner")) == "project":
        raise ValueError(PROJECT_SIDE)
    inputs = metadata.get("inputs") or []
    for raw in inputs if isinstance(inputs, list) else [inputs]:
        if isinstance(raw,str) and inspect_path(raw,Path.resolve).is_relative_to(inspect_path(Path(home)/"integration",Path.resolve)):
            raise ValueError(f"输入引用已退役的游戏副本：{raw}。请登记项目侧回交的具体文件。")
    refs = game_references(flow)
    if (stage.get("sandbox_mode") == "danger-full-access" or stage.get("game_project") in ("write","test","evidence") or stage.get("git_commit") or
            stage.get("context_writes") or any(v.get("git_write") or v.get("worktree_mode") for v in spaces.values())):
        raise ValueError(PROJECT_SIDE)
    home = inspect_path(home,Path.resolve)
    studio = home.parent if inspect_path(home.parent/"start.cmd",Path.is_file) else home
    for spec in spaces.values():
        root = inspect_path(spec["path"],Path.resolve)
        if spec.get("access") == "write":
            check_write(root, home, refs)
        elif (root.is_relative_to(inspect_path(home/"integration",Path.resolve)) or
              (root in refs and root.is_relative_to(studio))):
            raise ValueError(f"工作区引用了内部游戏工程：{root}。{PROJECT_SIDE}")
    delivery = delivery_of(metadata)
    if isinstance(delivery, str) and delivery.strip():
        check_write(delivery, home, refs)


def check_archive(path):
    if path.suffix.lower() in {".7z",".rar",".tar",".tgz",".bz2",".gz",".xz"}:
        raise ValueError(f"请解包后选择本项资源文件：{path}")
    if path.suffix.lower() != ".zip":
        return
    try:
        with zipfile.ZipFile(path) as archive:
            for name in archive.namelist():
                member = PurePosixPath(name.replace("\\","/").lower())
                if (set(member.parts) & CACHE_DIRS or member.name in {"project.godot","projectsettings.asset"}
                        or member.suffix in {".uproject",".zip",".7z",".rar",".tar",".tgz",".gz",".xz",".bz2"}):
                    raise ValueError(f"压缩包包含工程、缓存或嵌套归档，请只选择本项资源：{path}")
    except zipfile.BadZipFile as exc:
        raise ValueError(f"无法核对压缩包，请解包后选择本项资源：{path}") from exc


def asset_tree(raw, *, collect=True):
    """Preflight the entire selection before callers copy any bytes. Never follow junctions."""
    root = Path(raw)
    def linked(p):
        return p.is_symlink() or (hasattr(os.path, "isjunction") and os.path.isjunction(p)) or bool(
            getattr(p.lstat(), "st_file_attributes", 0) & 0x400)
    def check(p):
        if linked(p) or p.name.lower() in CACHE_DIRS:
            raise ValueError(f"请选择本项具体资源，无法复制仓库、缓存或目录链接：{p}")
    if not root.exists():
        raise ValueError(f"找不到文件：{root}")
    check(root)
    if any(p.name.lower() in CACHE_DIRS or linked(p) for p in root.absolute().parents):
        raise ValueError(f"请选择仓库和缓存之外的资源文件：{root}")
    if root.is_file():
        if root.name.lower() == "project.godot" or root.suffix.lower() == ".uproject":
            raise ValueError(f"请选择资源文件，不能导入游戏工程入口：{root}")
        check_archive(root)
        return [root]
    if not root.is_dir():
        raise ValueError(f"找不到文件：{root}")
    files = []
    def failed(exc):
        raise exc
    for directory, dirs, names in os.walk(root, onerror=failed):
        folder = Path(directory)
        if game_root(folder) or any(n.lower() in CACHE_DIRS for n in (*dirs, *names)):
            raise ValueError(f"目录包含完整工程、版本库或引擎缓存：{folder}。{PROJECT_SIDE}")
        for name in dirs:
            check(folder/name)
        for name in names:
            path = folder/name
            check(path)
            check_archive(path)
            if collect:
                files.append(path)
    return sorted(files)


def delivery_problem(flow, metadata):
    from .workflow import absolute_delivery
    target = absolute_delivery(flow, metadata).get("delivery")
    if isinstance(target,str) and target.strip():
        try:
            check_write(target, references=game_references(flow))
            if Path(target).is_dir():
                asset_tree(target, collect=False)
        except (ValueError,OSError) as exc:
            return f"请重新整理本项交付目录。{exc}"
    return ""

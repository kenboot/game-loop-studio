import hashlib
import os
import re
import subprocess
from pathlib import Path



class WorkspaceBlocked(ValueError):
    pass


def git(root,*args):
    proc = subprocess.run(["git","-C",str(root),*args],capture_output=True,encoding="utf-8",errors="replace",
        stdin=subprocess.DEVNULL,timeout=120,env={**os.environ,"GIT_TERMINAL_PROMPT":"0"},
        creationflags=subprocess.CREATE_NO_WINDOW if os.name=="nt" else 0)
    if proc.returncode:
        raise WorkspaceBlocked((proc.stderr or proc.stdout or "Git 操作失败").strip())
    return proc.stdout.strip()


def worktree_info(home, flow, key):
    """Deterministic dedicated worktree location and branch for a git_write workspace, or None."""
    spec = flow.get("workspaces", {}).get(key, {})
    if not spec.get("git_write") or spec.get("worktree_mode", "dedicated_worktree") != "dedicated_worktree":
        return None
    root = Path(spec.get("path", "")).resolve()
    ident = hashlib.sha256(f"{Path(home).resolve()}|{flow['id']}|{key}".encode()).hexdigest()[:12]
    name = re.sub(r"[^A-Za-z0-9_-]", "-", flow["id"])[:48] or "flow"
    return {
        "repository": str(root),
        "checkout": str(root.parent / ".gls-worktrees" / f"{name}-{ident}"),
        "branch": f"gls/auto-{name}-{ident}",
    }


def prepare(home, flow, stage, folder, metadata=None):
    from .production_boundary import check_job
    try:
        check_job(home, flow, stage, metadata or {})
    except ValueError as exc:
        raise WorkspaceBlocked(str(exc)) from exc
    roots = {k:Path(v["path"]).resolve() for k,v in flow.get("workspaces",{}).items()}
    key = stage.get("workdir")
    if key and not roots[key].is_dir():
        raise WorkspaceBlocked(f"工作区不存在：{roots[key]}")
    return (roots[key] if key and flow["workspaces"][key].get("access")=="write" else folder), roots


def context_path(spec, roots):
    base = roots[spec["workspace"]]
    target = (base/spec["rel_path"]).resolve()
    if not target.is_relative_to(base) or not target.is_file():
        raise WorkspaceBlocked(f"上下文文件缺失或越界：{spec['rel_path']}")
    return target


def finalize(job, root, roots, result):
    from .production_boundary import PROJECT_SIDE
    if job["stage"].get("git_commit") or job["stage"].get("context_writes"):
        raise WorkspaceBlocked(PROJECT_SIDE)

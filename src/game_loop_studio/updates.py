"""更新通道：工作台自己检查有没有新版本，下载并核对后交给安装包升级。

发布方在一个 https 地址放一份清单（设置 update_url 指向它）：
{"version": "0.2.0", "url": "https://…/Game Loop Studio Setup 0.2.0.exe", "size": 123, "sha256": "…", "notes": "…"}

- check() 每天最多查一次（force 时立即查），有新版本时记在 settings 的 update_available，界面据此提示；
- download() 下载安装包，大小和 SHA-256 都对上才保留，否则删除并报错；
- 锁定的命令行版本（toolchain.MANIFEST）和模板随新版本一起发布，每个版本发布前先过认证回放（certify）。
没有设置 update_url 时什么都不做。"""
import hashlib
import json
import re
import time
import urllib.request
from pathlib import Path

from . import version
from .store import event, get_setting as setting, set_setting as put, transaction

RELEASES = "https://github.com/kenboot/game-loop-studio/releases"
OFFICIAL_URL = RELEASES + "/latest/download/latest.json"
URL = "update_url"
FOUND = "update_available"
CHECKED = "update_checked"
DAY = 86400


def enable_official(db, enabled):
    """Changing channels invalidates cached release details. Never start a download here."""
    with transaction(db):
        db.execute("DELETE FROM settings WHERE key IN (?, ?, ?)", (URL, CHECKED, FOUND))
        if enabled:
            put(db, URL, OFFICIAL_URL)


def parse_version(text):
    parts = [int(p) for p in re.findall(r"\d+",str(text or ""))[:4]]
    return tuple(parts+[0]*(4-len(parts)))


def newer(candidate, current=None):
    return parse_version(candidate)>parse_version(current or version())


def fetch(url, timeout=15):
    request = urllib.request.Request(url,headers={"User-Agent":"GameLoopStudio-updates"})
    with urllib.request.urlopen(request,timeout=timeout) as response:
        return json.loads(response.read(1<<20).decode("utf-8"))


def validate(manifest):
    if not isinstance(manifest,dict):
        raise ValueError("更新清单格式不对")
    for key in ("version","url","sha256"):
        if not isinstance(manifest.get(key),str) or not manifest[key]:
            raise ValueError(f"更新清单缺少 {key}")
    if not manifest["url"].startswith("https://"):
        raise ValueError("更新安装包必须用 https 地址")
    if not re.fullmatch(r"[0-9a-f]{64}",manifest["sha256"].lower()):
        raise ValueError("更新清单的 sha256 格式不对")
    if not isinstance(manifest.get("size",0),int) or manifest.get("size",0)<0:
        raise ValueError("更新清单的 size 需要是字节数")
    return manifest


def check(db, *, force=False, now=None, loader=fetch):
    """The newer release, or None. Remembers what it found for the window to show."""
    now = time.time() if now is None else now
    url = setting(db,URL)
    if not url:
        return None
    if not url.startswith("https://"):
        raise ValueError("update_url 需要是 https 地址")
    last = setting(db,CHECKED)
    if not force and last and now-float(last)<DAY:
        found = setting(db,FOUND)
        return json.loads(found) if found else None
    manifest = validate(loader(url))
    if url == OFFICIAL_URL:
        expected = f"{RELEASES}/download/v{manifest['version']}/Game-Loop-Studio-{manifest['version']}-win-x64-setup.exe"
        if (not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", manifest["version"])
                or manifest["url"] != expected or not manifest.get("size")):
            raise ValueError("官方更新清单的版本、下载地址或文件大小不匹配")
    with transaction(db):
        if setting(db, URL) != url:
            return None  # The user changed or disabled the channel during the request.
        put(db,CHECKED,now)
        if newer(manifest["version"]):
            put(db,FOUND,json.dumps(manifest,ensure_ascii=False))
            event(db,"UPDATE",f"有新版本 {manifest['version']}（当前 {version()}）")
            return manifest
        db.execute("DELETE FROM settings WHERE key=?",(FOUND,))
    return None


def download(manifest, folder, progress=lambda done,total:None, opener=urllib.request.urlopen):
    """Download the installer and keep it only when its size and SHA-256 match the manifest."""
    manifest = validate(manifest)
    folder = Path(folder)
    folder.mkdir(parents=True,exist_ok=True)
    name = re.sub(r"[^\w.\- ]","_",manifest["url"].rsplit("/",1)[-1]) or "GameLoopStudioSetup.exe"
    target = folder/name
    partial = target.with_name(target.name+".part")
    digest = hashlib.sha256()
    done = 0
    request = urllib.request.Request(manifest["url"],headers={"User-Agent":"GameLoopStudio-updates"})
    try:
        with opener(request,timeout=60) as response, open(partial,"wb") as out:
            while chunk := response.read(1<<20):
                if manifest.get("size") and done + len(chunk) > manifest["size"]:
                    raise ValueError("安装包大小超过更新清单，已停止下载")
                out.write(chunk)
                digest.update(chunk)
                done += len(chunk)
                progress(done,manifest.get("size") or done)
        if manifest.get("size") and done!=manifest["size"]:
            raise ValueError(f"安装包大小不对：{done} 字节，应为 {manifest['size']} 字节")
        if digest.hexdigest()!=manifest["sha256"].lower():
            raise ValueError("安装包指纹不对，不是发布方的文件，已删除")
        partial.replace(target)
        return target
    finally:
        partial.unlink(missing_ok=True)

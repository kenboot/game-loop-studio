"""托管命令行：工人用的程序由工作台安装、锁定版本，不再去这台电脑上「找」。

以前 Codex 的路径是在 PATH、npm 目录和桌面版目录里搜出来的，这台电脑上就搜到了桌面版自带的那个 codex.exe，
它不能单独执行命令（registered Core launch requires an installed app），客户的电脑上更是装了什么就用什么。

现在：
- MANIFEST 写死每个支持的命令行的版本、官方下载地址、文件大小和 SHA-256 指纹；
- install() 下载（或从本地文件导入）安装包，大小和指纹对上才解压到工作台自己的工具目录；
- runner.executable 先用这里装好的程序；设置「只用托管程序」后，不再去别处找。
工具目录与数据目录无关：默认 %LOCALAPPDATA%\\Game Loop Studio\\tools，可用环境变量 GLS_TOOLS_DIR 改。"""
import json
import os
import platform
import shutil
import tarfile
import tempfile
import time
import urllib.request
from pathlib import Path

from .store import file_sha256 as digest

# Official release assets. Update a pin only together with a certification run of the templates.
MANIFEST = {
    "codex":{
        "name":"Codex CLI",
        "version":"0.172.0",
        "platforms":{
            "win-x64":{"file":"codex-npm-win32-x64-0.172.0.tgz","size":196154811,
                       "sha256":"4e45a12e8711a35ba9de65b45c49dc400e67a8bd0e2c18a7793673bddbe67b0d",
                       "url":"https://github.com/openai/codex/releases/download/rust-v0.172.0/codex-npm-win32-x64-0.172.0.tgz",
                       "exe":"codex.exe"},
            "win-arm64":{"file":"codex-npm-win32-arm64-0.172.0.tgz","size":183100717,
                         "sha256":"368b0abcff4e05016f4529872ca3de6999fd1452e20e3a7b13f69934b7cae0bd",
                         "url":"https://github.com/openai/codex/releases/download/rust-v0.172.0/codex-npm-win32-arm64-0.172.0.tgz",
                         "exe":"codex.exe"},
        },
    },
    # A single program file. Its official manifest (antigravity-cli-auto-updater…/manifests/windows_amd64.json)
    # publishes a SHA-512.
    "agy":{
        "name":"Antigravity CLI",
        "version":"1.5.18",
        "platforms":{
            "win-x64":{"file":"cli_windows_x64.exe","size":245461240,
                       "sha512":"53605db7013dfed51e8c416d51e0c17a3b5ad0750c13da5669954ba4a281318746be0cf8cde2b256cfdb4bfbdade4badad1a0503931f8458416184549afa06b6",
                       "url":"https://storage.googleapis.com/antigravity-public/antigravity-cli/1.5.18-6386224290725888/windows-x64/cli_windows_x64.exe",
                       "exe":"agy.exe"},
            "win-arm64":{"file":"cli_windows_arm64.exe","size":232424272,
                         "sha512":"cc552ca2eec40fe433045d09ecb70263af95d8530eca5ebda3d68c1534829f41cbc9c2f2b8dd25a72601c56403ae12758a19a0904951bfbe804520b930afb829",
                         "url":"https://storage.googleapis.com/antigravity-public/antigravity-cli/1.5.18-6386224290725888/windows-arm/cli_windows_arm64.exe",
                         "exe":"agy.exe"},
        },
    },
    # A single program file; checksums from cdn.kimi.com/kimi-code/binaries/<version>/manifest.json.
    # Pinned to a release that has finished its staged rollout.
    "kimi":{
        "name":"Kimi Code CLI",
        "version":"2.7.3",
        "platforms":{
            "win-x64":{"file":"kimi-code-win32-x64.exe","size":162781472,
                       "sha256":"b1b85456932491bc84d4c95ed879130325b8fda2f9b2de5fe48469bbcf80f938",
                       "url":"https://cdn.kimi.com/kimi-code/binaries/2.7.3/kimi-code-win32-x64.exe",
                       "exe":"kimi.exe"},
            "win-arm64":{"file":"kimi-code-win32-arm64.exe","size":151351072,
                         "sha256":"e26b164763264e99af5ca1789cba7eaaae2ca0f53cd3faa4e680f172b608a588",
                         "url":"https://cdn.kimi.com/kimi-code/binaries/2.7.3/kimi-code-win32-arm64.exe",
                         "exe":"kimi.exe"},
        },
    },
}
# Environment that stops a pinned program from replacing itself with a newer release while it runs a job.
NO_SELF_UPDATE = {"agy":{"AGY_CLI_DISABLE_AUTO_UPDATE":"1"},
                  "kimi":{"KIMI_CODE_NO_AUTO_UPDATE":"1"}}
MARKER = "installed.json"


def root():
    custom = os.environ.get("GLS_TOOLS_DIR")
    if custom:
        return Path(custom)
    return Path(os.environ.get("LOCALAPPDATA") or Path.home())/"Game Loop Studio"/"tools"


def platform_key():
    if os.name!="nt":
        return None
    machine = platform.machine().lower()
    return {"amd64":"win-x64","x86_64":"win-x64","arm64":"win-arm64","aarch64":"win-arm64"}.get(machine)


def spec(backend):
    """(manifest entry, platform asset) for this computer, or (entry, None) when there is no build for it."""
    entry = MANIFEST.get(backend)
    if not entry:
        return None,None
    return entry,entry["platforms"].get(platform_key() or "")


def folder(backend, version=None):
    entry = MANIFEST.get(backend) or {}
    return root()/backend/(version or entry.get("version",""))


def installed(backend):
    """The managed install for the pinned version: {'version','exe',...}, or None."""
    entry,asset = spec(backend)
    if not entry:
        return None
    marker = folder(backend)/MARKER
    try:
        info = json.loads(marker.read_text("utf-8"))
    except (OSError,ValueError):
        return None
    exe = folder(backend)/info.get("exe","")
    if info.get("version")!=entry["version"] or not exe.is_file():
        return None
    return {**info,"exe":str(exe)}


def executable(backend):
    found = installed(backend)
    return found["exe"] if found else None


ONLY = "managed-only"


def managed_only():
    """Whether workers may use only managed programs. A per-computer switch (a marker file in the tools folder):
    customer installs turn it on, so a program the customer happens to have elsewhere is never picked up."""
    return (root()/ONLY).is_file()


def set_managed_only(on):
    root().mkdir(parents=True,exist_ok=True)
    marker = root()/ONLY
    if on:
        marker.write_text("工人只使用工作台托管安装的命令行\n","utf-8")
    else:
        marker.unlink(missing_ok=True)


def source(asset):
    """Where the official file comes from, for a confirmation dialog: the download host."""
    from urllib.parse import urlparse
    return urlparse(asset["url"]).netloc


def checksum(asset):
    """(algorithm, expected hex digest) the official release publishes for this file."""
    for algorithm in ("sha512","sha256"):
        if asset.get(algorithm):
            return algorithm,asset[algorithm]
    raise ValueError(f"{asset.get('file')} 没有官方指纹")


def download(url, target, size, progress=lambda done,total:None):
    request = urllib.request.Request(url,headers={"User-Agent":"GameLoopStudio-toolchain"})
    with urllib.request.urlopen(request,timeout=60) as response, open(target,"wb") as out:
        done = 0
        while chunk := response.read(1<<20):
            out.write(chunk)
            done += len(chunk)
            progress(done,size)
    return target


def find_exe(tree, name):
    """The program inside an unpacked release: prefer the platform build under vendor/…-windows-msvc/."""
    found = sorted(tree.rglob(name),key=lambda p:(("vendor" not in p.parts),("windows-msvc" not in str(p)),len(p.parts)))
    return found[0] if found else None


def install(backend, archive=None, progress=lambda done,total:None):
    """Install the pinned version: download it (or take `archive`, a local copy of the same file), check its size and
    official checksum, unpack it (or, for a single program file, copy it) into the tools folder.
    Returns the installed() record."""
    entry,asset = spec(backend)
    if not entry:
        raise ValueError(f"工作台不托管 {backend}；支持：{'、'.join(MANIFEST)}")
    if not asset:
        raise ValueError(f"{entry['name']} {entry['version']} 没有适用于这台电脑（{platform.system()} {platform.machine()}）的官方版本")
    current = installed(backend)
    if current:
        return current
    target = folder(backend)
    tools = root()
    tools.mkdir(parents=True,exist_ok=True)
    staging = Path(tempfile.mkdtemp(prefix=f".gls-{backend}-",dir=tools))   # same drive as the target: a plain rename
    try:
        package = Path(archive) if archive else download(asset["url"],staging/asset["file"],asset["size"],progress)
        if not package.is_file():
            raise ValueError(f"找不到安装包：{package}")
        size = package.stat().st_size
        if size!=asset["size"]:
            raise ValueError(f"安装包大小不对：{size} 字节，应为 {asset['size']} 字节。请重新下载 {asset['file']}")
        algorithm,expected = checksum(asset)
        actual = digest(package,algorithm)
        if actual!=expected:
            raise ValueError(f"安装包指纹不对（{actual[:16]}…），不是官方发布的 {asset['file']}，已拒绝安装")
        unpacked = staging/"unpacked"
        if asset["file"].lower().endswith((".tgz",".tar.gz")):
            with tarfile.open(package,"r:*") as bundle:
                bundle.extractall(unpacked,filter="data")
            exe = find_exe(unpacked,asset["exe"])
        else:
            unpacked.mkdir()
            exe = unpacked/asset["exe"]
            shutil.copyfile(package,exe)
        if exe is None:
            raise ValueError(f"安装包里没有 {asset['exe']}")
        if target.exists():
            shutil.rmtree(target)
        target.parent.mkdir(parents=True,exist_ok=True)
        shutil.move(str(unpacked),str(target))
        info = {"backend":backend,"version":entry["version"],algorithm:expected,"file":asset["file"],
                "exe":str(exe.relative_to(unpacked)),"installed":time.time()}
        (target/MARKER).write_text(json.dumps(info,ensure_ascii=False,indent=2),"utf-8")
    finally:
        shutil.rmtree(staging,ignore_errors=True)
    return installed(backend)


def status():
    """One line per supported program: pinned version, whether it is installed, where."""
    lines = []
    for backend,entry in MANIFEST.items():
        _,asset = spec(backend)
        found = installed(backend)
        if found:
            lines.append(f"{entry['name']} {entry['version']}：已安装 · {found['exe']}")
        elif asset:
            lines.append(f"{entry['name']} {entry['version']}：未安装 · game-loop-studio tools install {backend}"
                         f"（官方安装包 {asset['file']}，约 {asset['size']/1048576:.0f} MB）")
        else:
            lines.append(f"{entry['name']} {entry['version']}：这台电脑没有对应的官方版本")
    return lines

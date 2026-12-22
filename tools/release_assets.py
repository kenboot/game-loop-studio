"""Prepare the four public release files from a tested installer and matching Qt sources."""
import argparse
import hashlib
import json
import shutil
import tomllib
import zipfile
from pathlib import Path

from qt_sources import HASHES, VERSION as QT_VERSION

ROOT = Path(__file__).resolve().parents[1]
REPO = "https://github.com/kenboot/game-loop-studio"


def checksum(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def verify_sources(path):
    expected = set()
    with zipfile.ZipFile(path) as archive:
        for key, digest in HASHES.items():
            name = f"{key}-everywhere-src-{QT_VERSION}.tar.xz"
            expected.update((name, name + ".sha256"))
            with archive.open(name) as file:
                if hashlib.file_digest(file, "sha256").hexdigest() != digest:
                    raise ValueError(f"Upstream source mismatch: {name}")
            if archive.read(name + ".sha256").decode() != f"{digest}  {name}\n":
                raise ValueError(f"Upstream checksum mismatch: {name}")
        if len(archive.namelist()) != len(expected) or set(archive.namelist()) != expected:
            raise ValueError("Unexpected file in Qt sources")


def prepare(build, output):
    version = tomllib.loads((ROOT / "pyproject.toml").read_text("utf-8"))["project"]["version"]
    setup = build / f"Game Loop Studio Setup {version}.exe"
    sources = build / f"Qt-{QT_VERSION}-sources.zip"
    with setup.open("rb") as stream:
        if stream.read(2) != b"MZ":
            raise ValueError("Expected a Windows setup executable")
    verify_sources(sources)
    if output.exists() and any(output.iterdir()):
        raise ValueError(f"Use a new or empty release directory: {output}")
    output.mkdir(parents=True, exist_ok=True)
    public = output / f"Game-Loop-Studio-{version}-win-x64-setup.exe"
    shutil.copyfile(setup, public)
    shutil.copyfile(sources, output / sources.name)
    manifest = {
        "version": version,
        "url": f"{REPO}/releases/download/v{version}/{public.name}",
        "size": public.stat().st_size,
        "sha256": checksum(public),
        "notes": f"Game Loop Studio {version} · Windows x64",
    }
    (output / "latest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n",
                                        encoding="utf-8", newline="\n")
    entries = sorted(output.iterdir())
    checksums = "".join(f"{checksum(file)}  {file.name}\n" for file in entries)
    (output / "SHA256SUMS.txt").write_text(checksums, encoding="ascii", newline="\n")
    print(checksums, end="")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--build", type=Path, default=ROOT / "build" / "installer")
    parser.add_argument("--out", type=Path, default=ROOT / "dist" / "release")
    args = parser.parse_args()
    prepare(args.build, args.out)

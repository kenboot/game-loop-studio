"""Collect source archives matching the unmodified Qt DLLs shipped in v0.2.0."""
from hashlib import sha256
from pathlib import Path
from shutil import copyfileobj
from urllib.request import urlopen
from zipfile import ZipFile

ROOT = Path(__file__).resolve().parents[1]
VERSION = "6.12.1"
HASHES = {
    "pyside-setup": "0aa1cc6fccad1a3d326c01a793597d2c7cc9c81a9da2c2dd37e5d0bab04f2300",
    "qtbase": "cd837bb9fd631e20439a04eaa0c2f252f19ad92fdf5adf10229d0fbc2fab2d53",
    "qtimageformats": "20a40732228cf0734c5b2335d4a816c1cab97dcdcc6d13073c0b1065e1c6c608",
    "qtsvg": "6a7157a9a0556a129ae6582c7fbe57a0d6c0b83083cfcbd38d5d4a93b30c46e1",
    "qttranslations": "5d537a0b849df9a0586fb20435ce232bc3e21e95025134f6ea8f5cc19622158a",
}


def collect():
    cache = ROOT / "build" / "qt-sources"
    output = ROOT / "build" / "installer"
    cache.mkdir(parents=True, exist_ok=True)
    output.mkdir(parents=True, exist_ok=True)
    target = output / f"Qt-{VERSION}-sources.zip"
    with ZipFile(target.with_suffix(".part"), "w") as archive:
        for module, digest in HASHES.items():
            name = f"{module}-everywhere-src-{VERSION}.tar.xz"
            path = cache / name
            base = (f"official_releases/QtForPython/pyside6/PySide6-{VERSION}-src"
                    if module == "pyside-setup" else f"archive/qt/6.12/{VERSION}/submodules")
            if not path.is_file() or sha256(path.read_bytes()).hexdigest() != digest:
                with urlopen(f"https://download.qt.io/{base}/{name}", timeout=120) as src, path.open("wb") as dst:
                    copyfileobj(src, dst)
            if sha256(path.read_bytes()).hexdigest() != digest:
                raise ValueError(f"Source archive checksum mismatch: {name}")
            archive.write(path, name)
            archive.writestr(name + ".sha256", f"{digest}  {name}\n")
    target.with_suffix(".part").replace(target)
    return target


if __name__ == "__main__":
    print(collect())

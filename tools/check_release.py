"""Check the Git index before publishing. Only prints file names and reasons.

Run from a Git checkout after staging the intended changes. This guard catches
common packaging mistakes. Still review staged text, screenshots and examples.
"""
from __future__ import annotations

import re
import subprocess
import tomllib
from pathlib import Path, PurePosixPath

ROOT = Path(__file__).resolve().parents[1]
PUBLIC_ROOT = {".gitignore", ".gitattributes", "LICENSE", "README.md", "THIRD_PARTY_NOTICES.md",
               "pyproject.toml", "requirements.txt", "start.cmd", "CHANGELOG.md", "CONTRIBUTING.md",
               "SECURITY.md"}
PUBLIC_SUFFIXES = {
    "src": {".py", ".md", ".yaml", ".cs", ".sql", ".json"},
    "tests": {".py"},
    "tools": {".py"},
    "licenses": {".txt"},
    ".github": {".md", ".yml", ".yaml"},
    "docs": {".md", ".png"},
    "workflow_packs": {".md", ".yaml", ".json", ".py", ".png"},
}
SENSITIVE = re.compile(
    rb"(?i)(?:-----BEGIN (?:OPENSSH |RSA |EC |DSA )?PRIVATE KEY-----|"
    rb"(?:gh[pousr]_|github_pat_|sk-(?:proj-)?)[A-Za-z0-9_-]{30,}|"
    rb"(?:AKIA|ASIA)[A-Z0-9]{16}\b|https?://[^/ \t\r\n]{1,100}:[^/ \t\r\n]{1,150}@)"
)


def git(*args: str) -> bytes:
    return subprocess.check_output(["git", *args], cwd=ROOT)


def staged_files() -> dict[str, bytes]:
    entries = git("ls-files", "--stage", "-z").split(b"\0")
    files: dict[str, bytes] = {}
    objects = []
    for line in filter(None, entries):
        meta, raw_name = line.split(b"\t", 1)
        mode, oid, stage = meta.split()
        name = raw_name.decode("utf-8")
        if mode not in (b"100644", b"100755") or stage != b"0":
            raise ValueError(f"{name}: only regular, resolved files may be published")
        objects.append((name, oid))
    # Use one Git process for the index, including on slow Windows file systems.
    data = subprocess.check_output(["git", "cat-file", "--batch"], cwd=ROOT,
                                   input=b"".join(oid + b"\n" for _, oid in objects))
    start = 0
    for name, oid in objects:
        end = data.index(b"\n", start)
        identity, kind, size = data[start:end].split()
        if (identity, kind) != (oid, b"blob"):
            raise ValueError(f"{name}: unexpected Git object")
        start = end + 1
        files[name] = data[start:start + int(size)]
        start += int(size) + 1
    return files


def review(files: dict[str, bytes]) -> list[str]:
    errors = []
    manifest = tomllib.loads(files["pyproject.toml"].decode("utf-8"))
    package_data = manifest["tool"]["setuptools"]["package-data"]
    entries = package_data["workflow_packs"]
    if len(set(entries)) != len(entries):
        errors.append("Duplicate workflow assets")
    allowed = {"workflow_packs/__init__.py"} | {f"workflow_packs/{p}" for p in entries}
    for name in sorted(allowed - files.keys()):
        errors.append(f"{name}: missing tracked workflow asset")
    for name, content in files.items():
        path = PurePosixPath(name)
        folder = path.parts[0]
        if name not in PUBLIC_ROOT and path.suffix not in PUBLIC_SUFFIXES.get(folder, set()):
            errors.append(f"{name}: unexpected file")
        if folder == "workflow_packs" and name not in allowed:
            errors.append(f"{name}: not in the public workflow manifest")
        if any(p.casefold() in {"data", ".test-runs", "runs", "__pycache__", ".venv", "accounts", "backups"}
               for p in path.parts):
            errors.append(f"{name}: private or generated directory")
        if len(content) > 2 * 1024 * 1024:
            errors.append(f"{name}: large file needs review")
        if path.suffix == ".png":
            if not content.startswith(b"\x89PNG\r\n\x1a\n"):
                errors.append(f"{name}: unexpected image type")
            continue
        try:
            content.decode("utf-8-sig")
        except UnicodeDecodeError:
            errors.append(f"{name}: expected UTF-8 text")
        if b"\x00" in content or SENSITIVE.search(content):
            errors.append(f"{name}: binary data or possible credential")
    return errors


def main():
    files = staged_files()
    if "pyproject.toml" not in files:
        raise SystemExit("Stage your intended files before running this Git index check.")
    errors = review(files)
    if errors:
        raise SystemExit("\n".join(errors))
    print(f"OK: {len(files)} tracked files, workflow manifest and publication checks")


if __name__ == "__main__":
    main()

"""Game Loop Studio."""


def version():
    """This build's version: the VERSION file an installer build carries, pyproject.toml in a source checkout,
    else the installed package's metadata."""
    import re
    from pathlib import Path
    stamped = Path(__file__).with_name("VERSION")
    try:
        text = stamped.read_text("utf-8").strip()
        if text:
            return text
    except OSError:
        pass
    source = Path(__file__).resolve().parents[2]/"pyproject.toml"
    try:
        found = re.search(r'(?m)^version\s*=\s*"([^"]+)"',source.read_text("utf-8"))
        if found:
            return found.group(1)
    except OSError:
        pass
    from importlib import metadata
    try:
        return metadata.version("game-loop-studio")
    except metadata.PackageNotFoundError:
        return "0"

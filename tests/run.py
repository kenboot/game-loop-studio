"""Run the regression suite with a fresh Qt process for every test module."""
import os
import re
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path


TESTS = Path(__file__).resolve().parent
ROOT = TESTS.parent


def run_module(path, env):
    command = [sys.executable, "-X", "faulthandler", "-m", "unittest",
               "discover", "-s", str(TESTS), "-p", path.name]
    try:
        result = subprocess.run(command, cwd=ROOT, env=env, stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT, timeout=180)
    except subprocess.TimeoutExpired as exc:
        details = (exc.output or b"").decode("utf-8", errors="replace")
        return path.stem, None, details + "\nTimed out after 180 seconds."
    details = result.stdout.decode("utf-8", errors="replace")
    summary = re.search(r"^Ran (\d+) tests?\b", details, re.MULTILINE)
    count = int(summary[1]) if summary else 0
    return path.stem, count if result.returncode == 0 and count else None, details


def main():
    (ROOT / ".test-runs").mkdir(exist_ok=True)
    modules = sorted(TESTS.glob("test_*.py"))
    env = {**os.environ, "QT_QPA_PLATFORM": "offscreen", "PYTHONIOENCODING": "utf-8"}
    env["PYTHONPATH"] = os.pathsep.join(map(str, (ROOT / "src", ROOT)))
    env["PYTHONUTF8"] = "1"
    passed = skipped = 0
    failures = []
    with ThreadPoolExecutor(max_workers=min(4, os.cpu_count() or 1)) as pool:
        for future in as_completed(pool.submit(run_module, module, env) for module in modules):
            name, count, details = future.result()
            if count is None:
                failures.append(name)
                print(f"FAIL {name}\n{details}", flush=True)
            else:
                matches = re.search(r"^OK \(.*?skipped=(\d+)", details, re.MULTILINE)
                omitted = int(matches[1]) if matches else 0
                passed += count - omitted
                skipped += omitted
                note = f", {omitted} skipped" if omitted else ""
                print(f"OK {name} ({count - omitted}{note})", flush=True)
    print(f"{passed} passed, {skipped} skipped, {len(failures)} failed modules, {len(modules)} modules total.")
    return int(bool(failures) or not modules)


if __name__ == "__main__":
    sys.exit(main())

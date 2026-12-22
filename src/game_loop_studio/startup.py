"""Handle brief Windows sharing violations while newly installed DLLs are scanned."""
import time


def _import_desktop():
    from .ui import launch
    return launch


def desktop_entry():
    """Only repeat imports. No application, database or job has been started yet."""
    delays = iter((0.2, 0.4, 0.8, 1.6, 2.0))
    while True:
        try:
            return _import_desktop()
        except (OSError, ImportError) as exc:
            # CPython translates LoadLibrary failures to ImportError, often without winerror.
            if getattr(exc, "winerror", None) not in (32, 33) and not (
                    isinstance(exc, ImportError) and "dll load failed" in str(exc).lower()):
                raise
            delay = next(delays, None)
            if delay is None:
                raise ImportError(
                    f"界面运行库加载失败。请关闭占用文件的进程后重试，"
                    f"若仍失败请运行安装自检并确认运行库完整。原始错误：{exc}"
                ) from exc
            time.sleep(delay)

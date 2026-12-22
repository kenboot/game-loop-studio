"""故障归属：一次没有正常回件的运行，先判断该由谁处理，再决定怎么办。

- 环境故障（environment）：工人程序或这台电脑的运行环境出了问题——程序没启动、权限被拒、会话没建立、
  命令行过长。这不是工作项的问题，也不需要人判断：工人暂停接单，自检通过后自动恢复；工作项回到队列由其他工人接手。
- 工作台内部错误（internal）：工作台自身的异常。写崩溃报告，工作项回到队列稍后重试；同一项连续出错才交给人。
- 工作失败（work）：工人做了但没做成（普通失败、超时），按流程的失败处理。

识别外部命令行的环境故障只能靠它们的报错文字。所有特征集中在这里，新的特征只需加到 SIGNATURES。"""
import time
import traceback
from pathlib import Path

# 工人的 error 字段以这些前缀开头时，表示工人因环境故障暂停接单，恢复前需要自检通过。
ENVIRONMENT_PREFIXES = ("启动失败：","工具权限受限：","环境故障：")
# 旧数据里没有前缀、但同样属于环境故障的说明。
LEGACY_ENVIRONMENT_TEXT = ("命令进程未启动","无法初始化本机运行服务","工具调用被无界面运行环境拒绝")

INTERNAL_PREFIX = "工作台内部错误："
INTERNAL_LIMIT = 3            # 同一项同一阶段连续出现这么多次内部错误，才交给人

SANDBOX_SETUP = ("Codex 沙箱要重新配置，需要管理员确认，后台运行时没人确认（错误 1223）。"
                 "多因代理或网络设置变了：在终端里运行一次 codex 并同意弹出的确认，之后自动恢复")

# (特征文字（小写比较）, 给人看的原因)
SIGNATURES = (
    ("empty conversation id","服务未能建立会话"),
    ("failed to start conversation","服务未能建立会话"),
    ("未返回交付结果","会话结束但没有回件（多为本机工具调用被拒）"),
    ("os error 5","本机拒绝访问（os error 5）"),
    ("access is denied","本机拒绝访问"),
    ("winerror 206","命令行过长"),
    ("文件名或扩展名太长","命令行过长"),
    ("failed to initialize","工人程序初始化失败"),
    ("命令进程未启动","工人程序没有启动"),
    ("无法初始化本机运行服务","工人程序初始化失败"),
    ("工具调用被无界面运行环境拒绝","工具调用被拒绝"),
    ("orchestrator_helper_launch_canceled",SANDBOX_SETUP),
    ("failed to launch setup helper",SANDBOX_SETUP),
)


# A worker or script that could not work because of its environment says so by starting the summary with this
# (see ENVIRONMENT_RULE); older answers are recognised by ANSWER_SIGNATURES.
ANSWER_PREFIX = "环境故障："
ANSWER_LIMIT = 3              # consecutive environment answers on one item and stage before a person is asked
ENVIRONMENT_RULE = ("运行环境故障（所有阶段都按这条执行）：如果本轮因为运行环境无法工作——命令或工具无法启动、被执行策略拦截、"
                    "读写文件被系统拒绝、依赖的程序崩溃或没有图形会话——返回 BLOCKED，summary 以「"+ANSWER_PREFIX+"」开头，"
                    "写明哪个命令、程序或路径失败以及报错原文。这类问题由工作台换人或稍后自动重试，不要请人裁定，也不要据此判断交付不合格。")
ANSWER_SIGNATURES = (
    ("registered core launch requires an installed app","命令进程无法启动"),
    ("命令进程未启动","命令进程无法启动"),
    ("无法初始化本机运行服务","工人程序初始化失败"),
    ("运行策略拒绝","命令被本机运行策略拒绝"),
    ("执行策略拦截","命令被本机执行策略拦截"),
    ("启动前被拒绝","命令在启动前被拒绝"),
    ("启动时被拒绝","命令在启动时被拒绝"),
    ("os error 5","本机拒绝访问（os error 5）"),
    ("桌面图形会话","没有可用的桌面图形会话"),
    ("orchestrator_helper_launch_canceled",SANDBOX_SETUP),
    ("failed to launch setup helper",SANDBOX_SETUP),
)


def answer_environment_fault(summary, feedback=""):
    """The cause, when a BLOCKED or NEED_HUMAN answer says the environment, not the work, stopped the stage."""
    summary = (summary or "").strip()
    text = (summary+"\n"+(feedback or "")).casefold()
    if "orchestrator_helper_launch_canceled" in text or "failed to launch setup helper" in text:
        return SANDBOX_SETUP          # say what to do, not the raw error
    if summary.startswith(ANSWER_PREFIX):
        return " ".join(summary[len(ANSWER_PREFIX):].split())[:500] or "运行环境故障"
    return next((cause for needle,cause in ANSWER_SIGNATURES if needle in text),"")


def environment_fault(summary):
    """The cause, when a failed run's text shows the worker's environment broke rather than the work."""
    text = (summary or "").casefold()
    if text.startswith(INTERNAL_PREFIX.casefold()):
        return ""
    return next((cause for needle,cause in SIGNATURES if needle in text),"")


def is_environment_error(error):
    """Whether a worker's recorded error means it stopped for an environment fault."""
    error = error or ""
    return error.startswith(ENVIRONMENT_PREFIXES) or any(text in error for text in LEGACY_ENVIRONMENT_TEXT)


def is_internal(summary):
    return (summary or "").startswith(INTERNAL_PREFIX)


class CrashLog:
    """Writes one report per distinct error into <data>/crash and says whether it is new.

    The same error repeating every loop is reported once per `quiet` seconds, so a lasting fault does not flood
    the event log or the disk."""

    def __init__(self, home, quiet=600):
        self.folder = Path(home)/"crash"
        self.quiet = quiet
        self.seen = {}

    def write(self, step, exc):
        detail = "".join(traceback.format_exception(exc))
        key = (step,type(exc).__name__,str(exc)[:200])
        now = time.time()
        if now-self.seen.get(key,0) < self.quiet:
            return None
        self.seen[key] = now
        try:
            self.folder.mkdir(parents=True,exist_ok=True)
            path = self.folder/f"{time.strftime('%Y%m%d-%H%M%S')}-{step}.log"
            path.write_text(f"步骤：{step}\n时间：{time.ctime(now)}\n\n{detail}","utf-8")
            return path
        except OSError:
            return Path("(崩溃报告未能写入)")

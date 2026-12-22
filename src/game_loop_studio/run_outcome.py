"""Decisions about a worker receipt, before the scheduler applies any database changes."""
from dataclasses import dataclass
from enum import Enum, auto

from . import capabilities, faults
from .assignments import CODEX_LOCAL_START_ERROR, is_review


class Action(Enum):
    ADVANCE = auto()
    REWORK = auto()
    QUESTION = auto()
    CAPABILITY_GAP = auto()
    ENVIRONMENT_ANSWER = auto()
    BLOCK_ACCOUNT = auto()
    REST_TOOL = auto()
    RETRY_TOOL = auto()
    REST_LAUNCH = auto()
    RETRY_SINGLE = auto()
    WAIT_INPUT = auto()
    CANCEL = auto()
    RETRY_INTERNAL = auto()
    ESCALATE_INTERNAL = auto()
    RETRY_WORK = auto()
    FAIL_OVER = auto()


@dataclass(frozen=True)
class Outcome:
    status: str
    summary: str
    action: Action
    verdict: str | None = None
    cause: str = ""


class Rework(Enum):
    RETURN = auto()
    MISSING_ROUTE = auto()
    SWITCH_MAKER = auto()
    DIRECTED_REVISION = auto()
    ASK = auto()


def rework_action(count, limit, target, *, used_extra, alternative, maker, stage, result, previous_verdict):
    if not target:
        return Rework.MISSING_ROUTE
    if count <= limit:
        return Rework.RETURN
    if not used_extra and maker.get("kind") == "agent":
        if alternative:
            return Rework.SWITCH_MAKER
        if (previous_verdict == "PASS" and is_review(stage) and result.get("review_evidence")
                and result.get("feedback", "").strip()):
            return Rework.DIRECTED_REVISION
    return Rework.ASK


def classify(status, result, stage_kind, *, worker=None, mode=None, previous=()):
    """Previous attempts are newest first. Ordinary execution retries start over after a decision."""
    summary = result["summary"]
    if status == "COMPLETED":
        verdict = result["verdict"]
        if verdict in ("BLOCKED", "NEED_HUMAN"):
            feedback = result.get("feedback", "")
            if stage_kind == "agent" and (gap := capabilities.detect(summary, feedback)):
                return Outcome(status, summary, Action.CAPABILITY_GAP, verdict, gap)
            if cause := faults.answer_environment_fault(summary, feedback):
                return Outcome(status, summary, Action.ENVIRONMENT_ANSWER, verdict, cause)
            return Outcome(status, summary, Action.QUESTION, verdict)
        if verdict == "PASS":
            return Outcome(status, summary, Action.ADVANCE, verdict)
        if verdict == "REWORK":
            return Outcome(status, summary, Action.REWORK, verdict)
        raise ValueError(f"无效的作品结论：{verdict}")

    if status in ("FAILED", "TIMEOUT") and (cause := faults.environment_fault(summary)):
        status, summary = "LAUNCH_ERROR", f"{cause}：{summary}"
    if status in ("RATE_LIMITED", "AUTH_ERROR"):
        action = Action.BLOCK_ACCOUNT
    elif status == "TOOL_DENIED":
        again = previous and previous[0]["worker"] == worker and previous[0]["status"] == "TOOL_DENIED"
        required = {"read_file", "command", "write_file", "edit_file", "list_directory"}
        action = Action.REST_TOOL if again or required.intersection(result.get("denied_actions", ())) else Action.RETRY_TOOL
    elif status == "LAUNCH_ERROR":
        single = mode == "single" and summary.startswith(CODEX_LOCAL_START_ERROR)
        action = Action.RETRY_SINGLE if single else Action.REST_LAUNCH
    elif status == "WAITING_INPUT":
        action = Action.WAIT_INPUT
    elif status == "CANCELLED":
        action = Action.CANCEL
    elif status == "FAILED" and faults.is_internal(summary):
        recent = previous[:faults.INTERNAL_LIMIT - 1]
        repeated = len(recent) == faults.INTERNAL_LIMIT - 1 and all(
            row["status"] == "FAILED" and faults.is_internal(row["summary"]) for row in recent)
        action = Action.ESCALATE_INTERNAL if repeated else Action.RETRY_INTERNAL
    else:
        repeated = previous and previous[0]["status"] in ("FAILED", "TIMEOUT") and not faults.is_internal(previous[0]["summary"])
        action = Action.FAIL_OVER if repeated else Action.RETRY_WORK
    return Outcome(status, summary, action)

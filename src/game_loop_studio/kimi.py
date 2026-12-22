"""Kimi Code prompt-mode adapter. A run owns a unique cwd and one provider session."""
import json
import os
import re
import shutil
import subprocess
import time
import tomllib
from pathlib import Path,PurePosixPath

from .store import file_sha256 as file_hash
from .workflow import verdict


def client_home(env=None):
    """The Kimi Code folder: a worker account's own folder when its environment names one, else the default."""
    return Path((env or os.environ).get("KIMI_CODE_HOME") or Path.home()/".kimi-code")


def config():
    try:
        with (client_home()/"config.toml").open("rb") as file:
            return tomllib.load(file)
    except (OSError,ValueError):
        return {}


def session_for(folder, env=None):
    matches = {}
    try:
        with (client_home(env)/"session_index.jsonl").open(encoding="utf-8") as stream:
            for line in stream:
                try:
                    row = json.loads(line)
                    key = row["sessionId"]
                    if Path(row["workDir"]).resolve()==folder and re.fullmatch(r"session_[a-fA-F0-9-]{36}",key):
                        matches[key] = Path(row["sessionDir"])
                except (ValueError,TypeError,KeyError,OSError):
                    continue
    except OSError:
        pass
    return next(iter(matches.items())) if len(matches)==1 else (None,None)


def receipt(log,folder,delivery,baseline=None,patterns=()):
    last = None
    with log.open(encoding="utf-8-sig") as stream:
        for line in stream:
            if not line.strip():
                continue
            event = json.loads(line)
            if event.get("role")=="tool" or event.get("tool_calls"):
                last = None
            elif event.get("role")=="assistant":
                content = event.get("content")
                last = content if isinstance(content,str) else "".join(
                    p["text"] for p in (content or []) if p.get("type")=="text")
    raw = re.sub(r"^\x60{3}(?:json)?\s*|\s*\x60{3}$","",(last or "").strip(),flags=re.I)
    result = verdict(json.loads(raw))
    fields = {"verdict","summary","feedback","attachments","metrics","notes_for_context"}
    if result.keys()-{"review_disposition"}!=fields or result["metrics"]:
        raise ValueError("回件字段不符合 JSON Schema")
    allowed = [folder] + ([delivery] if delivery else [])
    for path in result["attachments"]:
        target = (folder/path).resolve()
        if not any(target.is_relative_to(base) for base in allowed) or not target.is_file():
            raise ValueError("附件缺失或不在本次交付范围")
    if baseline is not None and result["verdict"]=="PASS":
        attachments = [(folder/p).resolve() for p in result["attachments"]]
        def promised(path):
            return path in baseline or path.is_relative_to(delivery) and any(
                PurePosixPath(path.relative_to(delivery).as_posix()).match(pattern) for pattern in patterns)
        models = [p for p in attachments if promised(p)]
        if not models:
            raise ValueError("制作回件缺少本阶段要求的交付文件附件（"+"、".join(patterns or ("changed_outputs",))+"）")
        if all(baseline.get(p)==file_hash(p) for p in models):
            raise ValueError("本轮交付文件与领单时相同，请核对修订内容")
    return result


def claim_hints(db, iid, sid, worker, run, previous):
    """Kimi-only job hints: resume a retained session, and point a fix-up run at the last accepted delivery."""
    hints = {}
    last = json.loads(previous["result"]) if previous else {}
    if (previous and previous["stage"]==sid and previous["worker"]==worker["id"] and last.get("verdict")=="BLOCKED"
            and (last.get("pending_kimi_receipt") or
                 last.get("feedback")==last.get("summary","")+"。原会话已保留，请核对本轮交付。")):
        hints["pending_kimi_run"] = previous["id"]
    if last.get("verdict")=="REWORK":
        maker = db.execute("""SELECT id FROM stage_runs WHERE item=? AND stage=? AND id<?
            AND status='COMPLETED' AND verdict='PASS' ORDER BY id DESC LIMIT 1""",(iid,sid,run)).fetchone()
        if maker:
            hints["previous_maker_run"] = maker[0]
    return hints


def legacy_keys(hashes,delivery,patterns):
    """Runs recorded before changed_outputs keyed files by bare name; map them to delivery-relative paths."""
    if not delivery or all("/" in key for key in hashes):
        return hashes
    from .runner import output_hashes
    current = {Path(key).name:key for key in output_hashes(delivery,patterns)}
    return {key if "/" in key else current.get(key,key):digest for key,digest in hashes.items()}


def native_usage(folder):
    identity,directory = session_for(folder)
    if not identity:
        return {},""
    counters = {}
    effort = ""
    try:
        with (directory/"agents/main/wire.jsonl").open(encoding="utf-8") as stream:
            for line in stream:
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                if row.get("type")=="llm.request" and row.get("kind")=="loop":
                    counters["model"] = row.get("modelAlias") or row.get("model") or ""
                    effort = row.get("thinkingEffort") or ""
                if row.get("type")!="usage.record" or row.get("usageScope")!="turn":
                    continue
                values = row.get("usage") or {}
                if not all(type(values.get(k)) is int for k in ("inputOther","output","inputCacheRead","inputCacheCreation")):
                    continue
                inputs = values["inputOther"]+values["inputCacheRead"]+values["inputCacheCreation"]
                for key,n in (("input_tokens",inputs),("output_tokens",values["output"]),
                              ("cached_tokens",values["inputCacheRead"]),("total_tokens",inputs+values["output"])):
                    counters[key] = counters.get(key,0)+n
    except OSError:
        pass
    return counters,effort


def continuation(folder):
    marker = folder/"kimi-origin.json"
    if not marker.exists():
        return folder,{}
    info = json.loads(marker.read_text("utf-8"))
    number = info["run"]
    if type(number) is not int or number <= 0:
        raise ValueError("原运行编号无效")
    origin = folder.parent/str(number)
    identity,_ = session_for(origin)
    if not identity or identity!=info["session"]:
        raise ValueError("无法核对续接会话")
    return origin,info["usage_before"]


def session_usage(folder):
    """Only charge the turns performed by this execution to its quota record."""
    try:
        origin,offset = continuation(Path(folder).resolve())
    except (OSError,KeyError,TypeError,ValueError):
        return {},""
    counters,effort = native_usage(origin)
    return {k:max(0,v-offset.get(k,0)) if type(v) is int else v for k,v in counters.items()},effort


def run(command,folder,delivery,env,deadline,track,*,outputs=None,resume_from=None):
    from .runner import check_cancel,failure,live_activity,managed_process,read_tail
    base,prompt = command[:-1],command[-1]
    log = folder/"output.log"
    stderr = folder/"errors.log"
    schema = Path(__file__).with_name("verdict.schema.json").read_text("utf-8")
    sent = 0
    resumed_timeout = repaired = False
    attempt = 0
    session = None
    origin = folder
    from .runner import output_hashes
    check = bool(outputs and delivery)
    hashes = output_hashes(delivery,outputs) if check else {}
    if resume_from:
        try:
            origin,_ = continuation(resume_from)
            session,_ = session_for(origin,env)
            prior = json.loads((resume_from/"kimi-session.json").read_text("utf-8"))
            def scope(path):
                item = json.loads((path/"input.json").read_text("utf-8"))
                return item["id"],item["stage"],item["metadata"].get("delivery")
            if not session or prior["id"]!=session or scope(resume_from)!=scope(folder):
                raise ValueError("工单、交付目录或原会话身份不一致")
            previous_hashes = resume_from/"kimi-input-models.json"
            if previous_hashes.is_file():
                hashes = legacy_keys(json.loads(previous_hashes.read_text("utf-8")),delivery,outputs or ())
            before,_ = native_usage(origin)
            (folder/"kimi-origin.json").write_text(json.dumps({"run":int(origin.name),"session":session,
                "usage_before":before}),"utf-8")
            (folder/"kimi-session.json").write_text(json.dumps(prior),"utf-8")
            base = [*base,"--add-dir",str(folder)]
        except (OSError,ValueError,TypeError,KeyError) as exc:
            return "COMPLETED",{"verdict":"BLOCKED","summary":"无法安全续接原工单","feedback":str(exc)},log
    if check:
        (folder/"kimi-input-models.json").write_text(json.dumps(hashes),"utf-8")
    baseline = {(delivery/key).resolve():digest for key,digest in hashes.items()} if check else None
    while True:
        check_cancel(folder)
        args = base + (["-S",session] if session else []) + ["-p",prompt]
        sent += len(prompt.encode("utf-8"))
        start = log.stat().st_size if log.exists() else 0
        with log.open("ab") as output, stderr.open("ab") as errors:
            try:
                process = subprocess.Popen(args,cwd=origin,env=env,stdin=subprocess.DEVNULL,stdout=output,stderr=errors,
                    start_new_session=os.name!="nt",creationflags=getattr(subprocess,"CREATE_NO_WINDOW",0))
            except OSError as exc:
                from .runner import LaunchError
                raise LaunchError(str(exc)) from exc
            with managed_process(process):
                track.update("Kimi 正在续接原会话" if session else "Kimi 已接单，正在制作",called=attempt+1,prompt_bytes=sent)
                activity = None
                next_lookup = time.monotonic()
                next_usage = time.monotonic()+30
                while process.poll() is None and time.monotonic()<deadline:
                    check_cancel(folder)
                    try:
                        process.wait(timeout=min(1,max(.01,deadline-time.monotonic())))
                    except subprocess.TimeoutExpired:
                        if not session and time.monotonic()>=next_lookup:
                            key,directory = session_for(origin,env)
                            next_lookup = float("inf") if key else time.monotonic()+10
                            if key:
                                (folder/"kimi-session.json").write_text(json.dumps({"id":key,
                                    "directory":str(directory),"attempts":attempt+1},ensure_ascii=False),"utf-8")
                        new = live_activity("kimi",log)
                        if new and activity!=new:
                            track.update(new)
                            activity = new
                        if time.monotonic()>=next_usage:
                            fields,_ = session_usage(folder)
                            track.update(activity or "Kimi 正在执行本轮工单",response_bytes=log.stat().st_size,**fields)
                            next_usage = time.monotonic()+30
                timed_out = process.poll() is None
        # Keep the exact bytes of each invocation. Parse only this attempt.
        attempt += 1
        part = folder/f"kimi-turn-{attempt}.jsonl"
        with log.open("rb") as stream, part.open("wb") as out:
            stream.seek(start)
            shutil.copyfileobj(stream,out)
        prior = session
        session,session_dir = session_for(origin,env)
        if session and (not prior or prior==session):
            (folder/"kimi-session.json").write_text(json.dumps({"id":session,"directory":str(session_dir),
                "attempts":attempt},ensure_ascii=False),"utf-8")
        else:
            session = None
        if prior and session!=prior:
            return "COMPLETED",{"verdict":"BLOCKED","summary":"续接回件的会话身份无法核对，请检查本次运行记录。"},log
        if not timed_out and process.returncode:
            state,detail = failure(read_tail(stderr) or f"Kimi 退出码 {process.returncode}","kimi")
            if state in ("RATE_LIMITED","AUTH_ERROR"):
                return state,detail,log
            reason = detail["summary"]
        elif timed_out:
            reason = "等待回件超时"
        else:
            try:
                result = receipt(part,folder,delivery,baseline,tuple(outputs or ()))
                (folder/"result.json").write_text(json.dumps(result,ensure_ascii=False,indent=2),"utf-8")
                return "COMPLETED",result,log
            except (ValueError,TypeError,KeyError,AttributeError) as exc:
                reason = "回件校验失败："+str(exc)
        if not session or (timed_out and resumed_timeout) or (not timed_out and repaired):
            return "COMPLETED",{"verdict":"BLOCKED","summary":reason,"pending_kimi_receipt":bool(session),"feedback":reason+
                ("。原会话已保留，请核对本轮交付。" if session else "。无法唯一定位原会话，请核对本轮交付。")},log
        resumed_timeout |= timed_out
        repaired |= not timed_out
        prompt = reason+"。继续这张工单。核对已经落盘的文件，仅补未完成部分。只返回符合以下契约的完整 JSON，附件填实际文件的绝对路径。metrics 必须是 {}，检测数字放入 summary，notes_for_context 必须是字符串。\n"+schema
        deadline = time.monotonic()+300

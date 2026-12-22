"""人对工作项的操作：批准、按人工判断通过、补交、答复、打回、重跑、冻结、指定工人。"""
import hashlib
import json
import re
import sqlite3
import time
from pathlib import Path

from . import delivery_gate, publication, review_materials
from .dependencies import NO_FILES, dependencies_ready, dependents, expects_files, missing_deliverables
from .flow_parts.deliverables_check import has_content
from .flows import project_flow
from .store import data_dir, event, next_run_id, open_decision, reopen_archived, reviewed_delivery, set_paused, transaction
from .workflow import absolute_delivery, encode, is_review, pass_path, skip, stages


EXTERNAL_EVIDENCE = "EXTERNAL_EVIDENCE"
QUESTION_REASONS = {"PRESTART_QUESTION","WORKER_QUESTION",EXTERNAL_EVIDENCE}


REPAIR_REASONS = {"STAGE_BLOCKED","EXEC_ERROR","NO_REWORK_ROUTE","REWORK_LIMIT"}


def project_review_available(stage, reason):
    return reason in ("REWORK_LIMIT", "NO_REWORK_ROUTE") and is_review(stage) and "PASS" in stage.get("transitions", {})


GROUP_REASON = "GROUP_BLOCKED"      # the whole group stopped on one cause (see scheduler.block_group)
AFTER_RUN = "after_run"             # metadata: {"action": "freeze"|"remove", "notes"} asked for while a run was out


def group_delivery_stop(db, item, stage):
    """Older decisions without a recorded environment fault keep the delivery recheck."""
    run = db.execute("""SELECT json_extract(result,'$.delivery_fault') FROM stage_runs
                        WHERE item=? AND stage=? ORDER BY id DESC LIMIT 1""",(item,stage)).fetchone()
    return run is None or run[0] is None or bool(run[0])


def signoff_records(db, i, label, notes, attachments, now):
    """Write the project side's sign-off records the work order lists (project-review/*.md, *signoff*.md …) from the
    decision a person just made in the workbench, so the delivery folder holds what the basic check asks for.

    Only records that do not exist yet; never overwrites. The text is the decision itself: conclusion, time, the
    person's own words and the files signed (with SHA-256), nothing a worker or the workbench made up."""
    from .delivery_access import read_only_preview
    if read_only_preview.get():
        return []
    metadata = absolute_delivery(project_flow(db, i["project"]), json.loads(i["metadata"] or "{}"))
    delivery, outputs = metadata.get("delivery"), metadata.get("outputs")
    if not isinstance(delivery,str) or not delivery.strip() or not isinstance(outputs,list):
        return []
    root = Path(delivery).resolve()
    signed = []
    for name in attachments:
        path = Path(name)
        if path.is_file() and path.suffix.lower()!=".md":
            try:
                rel = path.resolve().relative_to(root).as_posix()
            except ValueError:
                rel = str(path)
            signed.append((rel,hashlib.sha256(path.read_bytes()).hexdigest()))
    if not signed:
        # The receipt held only a check report (the sign-off came after a script stage): the products are the
        # order's own outputs as they are in the folder now.
        signed = [(str(o).replace("\\","/"),hashlib.sha256((root/str(o)).read_bytes()).hexdigest()) for o in outputs
                  if not str(o).lower().endswith(".md") and (root/str(o)).is_file()]
    said = [r["notes"] for r in db.execute("""SELECT notes FROM decisions WHERE item=? AND action='answer'
                AND notes!='' AND resolved IS NOT NULL ORDER BY id""",(i["id"],))]
    written = []
    records = list(delivery_gate.listed_signoffs(metadata).values())
    order = " ".join(str(metadata.get(k) or "") for k in ("instruction","split_basis"))
    review = root/"project-review"
    if (not records and "project-review" in order
            and not (review.is_dir() and any(p.suffix.lower()==".md" for p in review.iterdir()))):
        # The order names only the folder (Example: "项目方在回交目录 project-review/ 确认方向"): without a file
        # name nothing was written, and the next item, told to read the confirmation there, found none.
        records = [f"project-review/{metadata.get('source_task') or i['external_id']}-signoff.md"]
    for rel in records:
        target = (root/rel).resolve()
        if not target.is_relative_to(root) or target.exists():
            continue
        lines = [f"# 项目方{label}记录","",f"- 工单：{i['external_id']} {i['title']}",f"- 结论：**{label}**",
                 "- 确认人：项目方（在 Game Loop Studio 中确认）",f"- 时间：{time.strftime('%Y-%m-%d %H:%M',time.localtime(now))}"]
        if signed:
            lines += ["","## 确认的文件","","| 文件 | SHA-256 |","|---|---|"]+[f"| `{p}` | `{h}` |" for p,h in signed]
        lines += ["","## 项目方原话",""]+[f"> {text}" for text in said]+[f"> {notes or label}"]
        lines += ["","本记录由工作台按项目方在界面中的决定写入，内容仅为该决定本身。",""]
        target.parent.mkdir(parents=True,exist_ok=True)
        try:
            with target.open("x",encoding="utf-8") as handle:
                handle.write("\n".join(lines))
        except FileExistsError:
            continue
        written.append(str(target))
    if written:
        event(db,"SIGNOFF",f"{i['external_id']} 已按项目方的{label}写入签收记录："+"、".join(Path(p).name for p in written),
              i["project"],i["id"])
    return written


def take_out(db, item, action, notes, now):
    """Freeze an item, or remove it from the batch (a duplicate, say: frozen and left out of the handoff report).

    Any open decision is closed with the same action, and no rerun stays queued for it."""
    row = db.execute("SELECT * FROM work_items WHERE id=?",(item,)).fetchone()
    metadata = json.loads(row["metadata"] or "{}")
    metadata.pop(AFTER_RUN,None)
    if action=="remove":
        metadata.pop(publication.REPLAY,None)
        metadata["removed"] = {"reason":notes,"at":now}
    db.execute("UPDATE decisions SET resolved=?,action=?,notes=? WHERE item=? AND resolved IS NULL",(now,action,notes,item))
    db.execute("DELETE FROM rerun_requests WHERE item=?",(item,))
    summary = ("已移出本批：" if action=="remove" else "已冻结：")+notes if notes else ("已移出本批" if action=="remove" else "已冻结")
    db.execute("UPDATE work_items SET status='FROZEN',metadata=?,summary=?,updated=? WHERE id=?",
               (encode(metadata),summary,now,item))
    message = (f"{row['external_id']} 已移出本批，不计入交付" if action=="remove" else f"{row['external_id']} 已冻结，其他工作项照常推进")
    event(db,"CONTROL",message+(f" · 意见：{notes}" if notes else ""),row["project"],item)
    return message


def after_run(db, item, now):
    """Apply a freeze or removal a person asked for while this item's run was out (called when the run is recorded)."""
    row = db.execute("SELECT metadata FROM work_items WHERE id=?",(item,)).fetchone()
    pending = json.loads(row["metadata"] or "{}").get(AFTER_RUN) if row else None
    if isinstance(pending,dict) and pending.get("action") in ("freeze","remove"):
        take_out(db,item,pending["action"],pending.get("notes",""),now)
        return True
    return False


def missing_delivery_for_accept(stage, by_id, metadata, attachments):
    """The built-in deliverables check requires the producing run to register files."""
    following = by_id.get(stage.get("transitions",{}).get("PASS"),{})
    if following.get("skip_if"):
        metadata = json.loads(metadata) if isinstance(metadata,str) else metadata
        if skip(following,metadata):
            return False
    if following.get("kind")!="script" or following.get("script")!="scripts/deliverables_check.py":
        return False
    if not attachments:
        return True
    try:
        for name in attachments:
            if not isinstance(name,str) or not name.strip():
                return True
            path = Path(name)
            if not has_content(path):
                return True
    except (ValueError,OSError):
        return True
    return False


def question_records(db, item, decision, *, include_peers=False):
    """Snapshot the open question, its current review and the files the operator can inspect."""
    rows = db.execute("""SELECT i.id item_id,i.external_id,i.title,i.project,i.stage,p.active_version,d.id decision_id,
            d.created,d.reason,d.question,r.id receipt,r.summary,r.result
        FROM decisions anchor JOIN work_items original ON original.id=anchor.item
        JOIN projects p ON p.id=original.project
        JOIN work_items i ON i.project=original.project AND i.stage=original.stage
        JOIN decisions d ON d.item=i.id AND d.reason=anchor.reason AND d.resolved IS NULL
        LEFT JOIN stage_runs r ON d.reason IN ('WORKER_QUESTION','EXTERNAL_EVIDENCE') AND r.id=(
            SELECT id FROM stage_runs WHERE item=i.id AND stage=i.stage AND worker IS NOT NULL ORDER BY id DESC LIMIT 1)
        WHERE anchor.id=? AND original.id=? AND anchor.resolved IS NULL
            AND anchor.reason IN ('WORKER_QUESTION','PRESTART_QUESTION','EXTERNAL_EVIDENCE')
            AND ((? AND anchor.reason!='EXTERNAL_EVIDENCE') OR i.id=original.id)
        ORDER BY i.id!=original.id,i.priority,i.id""",(decision,item,include_peers))
    records = []
    for row in rows:
        record = dict(row)
        result = json.loads(record.pop("result") or "{}")
        record["feedback"] = result.get("feedback","")
        record["context"] = result.get("notes_for_context","")
        record["metrics"] = result.get("metrics",{})
        record["files"] = [(p,Path(p).exists()) for p in result.get("attachments",[])]
        records.append(record)
    return records


VERBS = {
    "approve": "已批准",
    "return": "已打回",
    "retry": "已重新排队",
    "answer": "已答复",
    "repair": "已提交重跑",
    "accept": "已按人工判断通过",
    "project_review": "项目方已签收本阶段",
    "deliver": "已补交制作文件",
    "resume_group": "已复查通过",
}


def _control_immediate(db, i, pid, action, target, notes, worker):
    """Actions that take effect without advancing the item through its flow (pin, note, cancel, freeze, remove)."""
    item = i["id"]
    if action == "pin":
        db.execute("UPDATE work_items SET pinned=? WHERE id=?", (worker, item))
        name = db.execute("SELECT name FROM workers WHERE id=?", (worker,)).fetchone() if worker else None
        message = f"{i['external_id']} 已指定由 {name[0]} 执行" if name else f"{i['external_id']} 已改为自动匹配工人"
        event(db, "PIN", message, pid, item)
        return message
    if action == "note":
        # A person's instruction for this item that no worker asked for yet, or that came after a run was sent out
        # (Example: how to edit subsequent variants). It changes nothing now; every later
        # stage of the item reads it as an answer already given.
        if not notes.strip():
            raise ValueError("请写明要补充的说明")
        now = time.time()
        db.execute(
            """INSERT INTO decisions(item,reason,question,created,resolved,action,notes)
               VALUES(?,'HUMAN_NOTE',?,?,?,'answer',?)""",
            (item, (target or "补充说明").strip(), now, now, notes.strip()),
        )
        message = f"{i['external_id']} 已记下补充说明，之后各阶段都会读到"
        event(db, "CONTROL", message + f" · {notes.strip()}", pid, item)
        return message
    if action == "cancel":
        # Stop the run that is out now (Example: TASK13-02 started its second run before the person's answer on
        # the gull variants; nobody could stop it). The runner sees the request within a second, the item goes
        # back to the queue, and the note, if any, reaches the next run.
        run = db.execute("SELECT id FROM stage_runs WHERE item=? AND status='RUNNING' ORDER BY id DESC LIMIT 1", (item,)).fetchone()
        if not run:
            raise ValueError("这一项现在没有正在执行的一轮")
        from .runner import CANCEL_FILE
        from .store import atomic_text
        folder = data_dir(db) / "runs" / str(run[0])
        folder.mkdir(parents=True, exist_ok=True)
        atomic_text(folder / CANCEL_FILE, json.dumps({"notes": notes.strip(), "at": time.time()}, ensure_ascii=False))
        if notes.strip():
            now = time.time()
            db.execute(
                """INSERT INTO decisions(item,reason,question,created,resolved,action,notes)
                   VALUES(?,'HUMAN_NOTE','中止本轮时的说明',?,?,'answer',?)""",
                (item, now, now, notes.strip()),
            )
        message = f"{i['external_id']} 已请求中止第 #{run[0]} 轮，几秒内停止并回到队列"
        event(db, "CONTROL", message + (f" · 意见：{notes.strip()}" if notes.strip() else ""), pid, item)
        return message
    if action in ("freeze", "remove"):
        if action == "remove" and not notes.strip():
            raise ValueError("请写明移出原因（例如：与 TASK11-01 重复）")
        if i["status"] == "FROZEN" and (action == "freeze" or json.loads(i["metadata"] or "{}").get("removed")):
            raise ValueError("工作项已冻结" if action == "freeze" else "工作项已移出本批")
        if action == "freeze" and i["status"] == "DONE":
            raise ValueError("工作项已结束或冻结")
        waiting = db.execute(
            """SELECT count(DISTINCT d.item) FROM dependencies d JOIN work_items w ON w.id=d.item
               WHERE d.prerequisite=? AND w.status NOT IN ('DONE','FROZEN')""",
            (item,),
        ).fetchone()[0]
        if action == "remove" and waiting:
            raise ValueError(f"还有 {waiting} 项依赖它，移出后它们会一直等待。请先处理这些下游工作项")
        if i["status"] == "RUNNING":
            # A run cannot be pulled back mid-way: its answer is recorded first, then this takes effect.
            metadata = json.loads(i["metadata"] or "{}")
            metadata[AFTER_RUN] = {"action": action, "notes": notes.strip()}
            db.execute("UPDATE work_items SET metadata=? WHERE id=?", (encode(metadata), item))
            message = f"{i['external_id']} 正在执行，本轮回件后{'移出本批' if action=='remove' else '冻结'}，不会再派出"
            event(db, "CONTROL", message + (f" · 意见：{notes.strip()}" if notes.strip() else ""), pid, item)
            return message
        message = take_out(db, item, action, notes.strip(), time.time())
        if action == "remove":
            from .handoff import on_progress
            try:
                on_progress(db, data_dir(db), pid)      # the rest may now be all done: the final report goes out
            except (OSError, ValueError, sqlite3.Error) as exc:
                event(db, "HANDOFF", "交付报告没有生成：" + str(exc), pid)
        return message
    return None


def _apply_approve(db, i, flow, by_id, stage, reason, notes, materials):
    item = i["id"]
    if reason in QUESTION_REASONS:
        raise ValueError("请答复问题后继续当前阶段")
    # A sample confirmation waits at the end of the flow (delivery_gate.awaiting_confirmation): approving it
    # finishes the item where it is.
    checkpoint = stage in by_id and by_id[stage]["kind"] == "terminal"
    if reason != "STAGE_NEED_HUMAN" or stage not in by_id or not (checkpoint or "PASS" in by_id[stage].get("transitions", {})):
        raise ValueError("此项没有可批准的下一阶段")
    missing = delivery_gate.before_gate(flow, by_id[stage], json.loads(i["metadata"]), pending_signoff=True)
    if missing:
        raise ValueError(missing)
    reviewed_run = reviewed_delivery(db, item)
    last = db.execute(
        """SELECT result FROM stage_runs WHERE item=? AND status='COMPLETED' AND verdict='PASS'
           AND worker IS NOT NULL ORDER BY id DESC LIMIT 1""",
        (item,),
    ).fetchone()
    files = json.loads(last["result"]).get("attachments", []) if last else []
    signoff_records(db, i, "批准", notes, review_materials.with_revisions(files, materials), time.time())
    if not checkpoint:
        db.execute("INSERT OR IGNORE INTO passed_stages VALUES(?,?)", (item, stage))
        stage = by_id[stage]["transitions"]["PASS"]
    return stage, reviewed_run


def _apply_accept_or_deliver(db, i, pid, action, flow, by_id, stage, reason, notes, delivery_run, files, materials):
    """A worker asked for a human judgment, or the operator supplies missing files for a blocked production stage."""
    item = i["id"]
    if action == "accept" and (reason != "WORKER_QUESTION" or stage not in by_id or "PASS" not in by_id[stage].get("transitions", {})):
        raise ValueError("只有工人请人工判断、且本阶段有通过出口时，才能按人工判断通过")
    if action == "project_review" and not project_review_available(by_id.get(stage, {}), reason):
        raise ValueError("只有因返修停下、且有通过出口的复核阶段才能由项目方签收")
    if action == "deliver":
        maker = by_id.get(stage, {})
        check = by_id.get(maker.get("transitions", {}).get("PASS"), {})
        if (
            reason != "STAGE_BLOCKED"
            or maker.get("kind") != "agent"
            or "produce" not in maker.get("required_capabilities", [])
            or check.get("script") != "scripts/deliverables_check.py"
            or skip(check, json.loads(i["metadata"]))
        ):
            raise ValueError("补交限已阻塞的制作阶段，下一阶段须实际核验交付文件")
    if not notes:
        raise ValueError("请写明人工判断的结论与依据，它会交给后续阶段的工人")
    evidence = db.execute(
        """SELECT id,result FROM stage_runs WHERE item=? AND stage=? AND status='COMPLETED' AND worker IS NOT NULL
           ORDER BY id DESC LIMIT 1""",
        (item, stage),
    ).fetchone()
    if delivery_run is not None:
        evidence = db.execute(
            """SELECT id,result FROM stage_runs WHERE id=? AND item=? AND stage=?
               AND status='COMPLETED' AND verdict='PASS' AND worker IS NOT NULL""",
            (delivery_run, item, stage),
        ).fetchone()
        prior_files = json.loads(evidence["result"]).get("attachments", []) if evidence else []
        if not prior_files or any(not Path(path).is_file() or not has_content(Path(path)) for path in prior_files):
            raise ValueError("指定的同阶段交付回执或附件无法复核")
    reviewed_run = evidence["id"] if evidence else None
    attachments = json.loads(evidence["result"]).get("attachments", []) if evidence else []
    makes_signoff = action == "accept"
    if action == "project_review":
        metadata = json.loads(i["metadata"])
        upcoming = next(node for node in pass_path(by_id[by_id[stage]["transitions"]["PASS"]], by_id)
                        if node["kind"] == "terminal" or not skip(node, metadata))
        makes_signoff = upcoming["kind"] == "terminal" and not delivery_gate.awaiting_confirmation(db, item, metadata)
        if problem := delivery_gate.before_gate(flow, by_id[stage], metadata, pending_signoff=True):
            raise ValueError(problem)
        for run in db.execute("""SELECT stage,result FROM stage_runs
                WHERE item=? AND status='COMPLETED' AND verdict='PASS' AND worker IS NOT NULL ORDER BY id DESC""",(item,)):
            if "produce" in by_id.get(run["stage"], {}).get("required_capabilities", []):
                attachments.extend(json.loads(run["result"]).get("attachments", []))
                break
        attachments.extend(delivery_gate.inspect(flow, metadata, all_matches=True)[0])
        attachments = [p for p in review_materials.with_revisions(attachments, materials)
                       if Path(p).is_file() and has_content(Path(p))]
        if expects_files(flow, metadata) and not attachments:
            raise ValueError("请先提供可复核的交付文件，再签收本阶段")
    elif action == "accept":
        attachments = review_materials.with_revisions(attachments, materials)
    if action == "deliver":
        root = json.loads(i["metadata"]).get("delivery")
        attachments = list(dict.fromkeys(str(Path(p).resolve()) for p in files))
        if not root or not attachments or not all(delivery_gate.readable_file(Path(p), Path(root).resolve(), False) for p in attachments):
            raise ValueError("补交附件须为本项交付目录内可读的非空文件")
    if missing_delivery_for_accept(by_id[stage], by_id, i["metadata"], attachments):
        raise ValueError("本阶段尚未登记交付文件，或附件已缺失、为空。请答复并继续制作，交付后再核验。")
    now = time.time()
    version = db.execute("SELECT active_version FROM projects WHERE id=?", (pid,)).fetchone()[0]
    attempt = db.execute("SELECT count(*)+1 FROM stage_runs WHERE item=? AND stage=?", (item, stage)).fetchone()[0]
    if makes_signoff:
        attachments = attachments + signoff_records(db, i, "签收", notes, attachments, now)
    receipt = {
        "verdict": "PASS", "summary": "人工判断通过：" + notes, "feedback": "", "attachments": attachments,
        "metrics": {}, "notes_for_context": "", "human_judgment": True,
    }
    if delivery_run is not None:
        receipt["source_run"] = delivery_run
    if action == "deliver":
        receipt.update(summary="已补交制作文件：" + notes, human_judgment=False, submitted_delivery=True)
    elif action == "project_review":
        receipt["summary"] = "项目方签收：" + notes
    # Recorded as a run so stage_results, upstream_items and reports show who passed the stage and why.
    receipt_id = next_run_id(db)
    db.execute(
        """INSERT INTO stage_runs(id,item,version,stage,worker,attempt,status,verdict,summary,result,
           started,finished,dispatch_mode,assignment) VALUES(?,?,?,?,NULL,?,'COMPLETED','PASS',?,?,?,?,'human',?)""",
        (receipt_id, item, version, stage, attempt, receipt["summary"], encode(receipt), now, now,
         {"deliver": "补交制作文件", "project_review": "项目方签收"}.get(action, "人工判断")),
    )
    if action == "deliver":
        reviewed_run = receipt_id
    db.execute("INSERT OR IGNORE INTO passed_stages VALUES(?,?)", (item, stage))
    return by_id[stage]["transitions"]["PASS"], reviewed_run


def _apply_stage_action(db, i, pid, flow, by_id, decided, action, target, notes, worker, delivery_run, files, counts, materials):
    """Validate and apply one stage-transition action. Returns (stage, reviewed_run, verb, early_message)."""
    item = i["id"]
    stage = i["stage"]
    reason = decided["reason"] if decided else None
    reviewed_run = None
    if action == "approve":
        stage, reviewed_run = _apply_approve(db, i, flow, by_id, stage, reason, notes, materials)
    elif action in ("accept", "deliver", "project_review"):
        stage, reviewed_run = _apply_accept_or_deliver(db, i, pid, action, flow, by_id, stage, reason, notes, delivery_run, files, materials)
    elif action == "answer":
        if reason not in QUESTION_REASONS or not notes or stage not in by_id:
            raise ValueError("请选择待答复的问题并填写给工人的答复")
    elif action == "resume_group":
        if reason != GROUP_REASON:
            raise ValueError("只有整组受阻的决定可以恢复本组派单")
        if group_delivery_stop(db,i["id"],i["stage"]):
            from .delivery_access import group_problems
            problems = group_problems(db, pid, flow)
            if problems:
                more = f"（另有 {len(problems)-1} 项同样未通过）" if len(problems) > 1 else ""
                raise ValueError("复查未通过，本组保持暂停：" + problems[0] + more)
    elif action == "repair":
        if reason not in REPAIR_REASONS or by_id.get(stage, {}).get("kind") not in ("agent", "script"):
            raise ValueError("请选择需要修复并重跑的执行阶段")
    elif action == "rerun":
        if not decided or reason == "PRESTART_QUESTION" or by_id.get(stage, {}).get("kind") not in ("agent", "script"):
            raise ValueError("请选择需要重跑的执行阶段")
        if reason in QUESTION_REASONS and not notes:
            raise ValueError("请填写给工人的答复")
        from .scheduler import rerun_options
        candidates = {w["id"]: (w["name"], why) for w, why in rerun_options(db, i, by_id[stage], flow)}
        if worker not in candidates:
            raise ValueError("请选择本次重跑的工人")
        name, why = candidates[worker]
        if why:
            raise ValueError(why)
        db.execute("INSERT OR REPLACE INTO rerun_requests(item,stage,worker,origin) VALUES(?,?,?,'rerun')", (item, stage, worker))
        return stage, reviewed_run, f"已指定 {name} 重跑", None
    elif action == "return":
        if reason == "PRESTART_QUESTION":
            raise ValueError("请先答复开工前提问")
        if target not in by_id or by_id[target]["kind"] == "terminal" or not notes:
            raise ValueError("请选择目标阶段并填写意见")
        counts.pop(stage, None)
        stage = target
    elif action == "retry":
        if decided:
            raise ValueError("请在「需你决定」处理当前事项")
        if i["status"] == "FROZEN":
            if stage not in by_id:
                question = f"原阶段 {stage} 已删除，请选择新的阶段"
                open_decision(db, item, "WORKFLOW_MIGRATION", question)
                event(db, "CONTROL", question, pid, item)
                return stage, None, "", question
            last = db.execute("SELECT * FROM decisions WHERE item=? ORDER BY id DESC LIMIT 1", (item,)).fetchone()
            if last and last["action"] == "freeze":
                open_decision(db, item, last["reason"], last["question"], "BLOCKED" if last["reason"] == "STAGE_BLOCKED" else "NEED_HUMAN")
                message = f"{i['external_id']} 已恢复，请在「需你决定」处理原事项"
                event(db, "CONTROL", message, pid, item)
                return stage, None, "", message
        if i["status"] == "DONE" or stage not in by_id:
            raise ValueError("请选择有效的目标阶段重新开始")
    else:
        raise ValueError("操作无效")
    if action in ("return", "approve", "accept", "deliver", "project_review"):
        db.execute("DELETE FROM rerun_requests WHERE item=?", (item,))
    return stage, reviewed_run, VERBS[action], None


def _resolve_decision(db, decision_id, resolved, action, notes, reviewed_run):
    """Record which completed run immediately preceded the operator's answer."""
    db.execute("""UPDATE decisions SET resolved=?,action=?,notes=?,reviewed_run=?,
                  last_completed_run=(SELECT coalesce(max(id),0) FROM stage_runs
                                      WHERE item=decisions.item AND status='COMPLETED')
                  WHERE id=?""", (resolved, action, notes, reviewed_run, decision_id))


def control(db, item, action, target=None, notes="", worker=None, *, decision_id=None, expected_question=None,
            delivery_run=None, files=(), expected_materials=None, defer_report=False):
    with transaction(db):
        if expected_question is not None and question_records(db, item, decision_id) != [expected_question]:
            raise ValueError("待决定的问题或材料已变更，请重新查看")
        i = db.execute("SELECT * FROM work_items WHERE id=?", (item,)).fetchone()
        if not i:
            raise ValueError("工作项不存在")
        pid = i["project"]
        decided = db.execute("SELECT id,reason,question FROM decisions WHERE item=? AND resolved IS NULL", (item,)).fetchone()
        if decision_id is not None and (decided["id"] if decided else 0) != decision_id:
            if decision_id == 0:
                raise ValueError("请在「需你决定」查看并处理当前事项")
            raise ValueError("待决定事项已变更，请重新查看「需你决定」")
        immediate = _control_immediate(db, i, pid, action, target, notes, worker)
        if immediate is not None:
            return immediate
        if i["status"] == "RUNNING":
            raise ValueError("正在执行，请等待当前回件后操作")
        reason = decided["reason"] if decided else None
        if reason == GROUP_REASON and action != "resume_group":
            raise ValueError("本组整组受阻，请复查并恢复本组派单")
        flow = project_flow(db, pid)
        if action == "republish":
            if reason and reason not in REPAIR_REASONS:
                raise ValueError("请先处理当前待决定事项")
            meta = json.loads(i["metadata"])
            if meta.get("removed"):
                raise ValueError("工单已移出本批")
            request = publication.verified_build(db,i,flow)
            if not request:
                raise ValueError("当前制作步骤没有通过核验且带发布记录的原件")
            if delivery_run is not None and request["build"]!=delivery_run:
                raise ValueError("已核验的制作版本已更新，请重新核对后提交")
            meta[publication.REPLAY] = request
            now = time.time()
            message = f"{i['external_id']} 已排队重新发布 #{request['build']} 的已核验原件"
            if decided:
                revisions = {**review_materials.submitted(db,item),**review_materials.revisions(db,decided["id"])}
                if expected_materials is not None and revisions!=expected_materials:
                    raise ValueError("补录材料已变更，请重新打开核对窗口")
                if any(not Path(path).is_file() for path in revisions.values()):
                    raise ValueError("补录材料缺失，请重新核对文件后再处理")
                _resolve_decision(db, decided["id"], now, "republish", notes.strip() or message, request["build"])
            db.execute("DELETE FROM rerun_requests WHERE item=?",(item,))
            db.execute("DELETE FROM item_holds WHERE item=?",(item,))
            db.execute("UPDATE work_items SET metadata=?,stage=?,status='QUEUED',summary=?,updated=? WHERE id=?",
                       (encode(meta),request["stage"],message,now,item))
            reopen_archived(db,pid,"工单重新发布，已取消归档")
            event(db,"CONTROL",message,pid,item)
            return message
        by_id = stages(flow)
        counts = json.loads(i["reworks"])
        notes = notes.strip()
        materials = {}
        if decided and action in ("answer", "repair", "return", "approve", "accept", "rerun", "project_review"):
            revisions = review_materials.revisions(db, decided["id"])
            materials = {**review_materials.submitted(db, item), **revisions}
            if expected_materials is not None and materials != expected_materials:
                raise ValueError("补录材料已变更，请重新打开核对窗口")
            if any(not Path(path).is_file() for path in materials.values()):
                raise ValueError("补录材料缺失，请重新核对文件后再处理")
            if action == "answer" and reason == EXTERNAL_EVIDENCE and revisions and not notes:
                notes = "已补充项目侧材料，请按原验收条款继续核对。"
        if i["status"] == "FROZEN" and action in ("retry", "return"):
            reopen_archived(db, pid, "恢复冻结的工作项，已取消归档")
            db.execute("UPDATE work_items SET metadata=json_remove(metadata,'$.removed') WHERE id=?", (item,))
        stage, reviewed_run, verb, early = _apply_stage_action(
            db, i, pid, flow, by_id, decided, action, target, notes, worker, delivery_run, files, counts, materials,
        )
        if early is not None:
            return early
        if action in ("return","rerun") and publication.REPLAY in json.loads(i["metadata"]):
            db.execute("UPDATE work_items SET metadata=json_remove(metadata,?) WHERE id=?",
                       ("$."+publication.REPLAY,item))
        if materials:
            paths = "\n".join(f"- {Path(source).name} → {path}" for source, path in materials.items())
            notes = (notes + "\n\n" if notes else "") + "项目方补录材料（请使用以下版本）\n" + paths
        if action in ("approve", "accept", "deliver", "project_review"):
            from .scheduler import advance_skipped
            stage = advance_skipped(db, i, by_id[stage], by_id, json.loads(i["metadata"]), time.time())["id"]
        status = "QUEUED"
        if by_id[stage]["kind"] == "terminal":
            status = delivery_gate.arrival_status(flow, stage, i["metadata"])
            if status == "DONE" and action != "approve" and delivery_gate.awaiting_confirmation(db, item, i["metadata"]):
                status = "QUEUED"       # the dispatcher asks for the sample confirmation next
            waiting = dependents(db, item)
            if status == "DONE" and waiting and missing_deliverables(db, item, json.loads(i["metadata"]), flow, judged=True):
                raise ValueError(
                    f"下游 {waiting} 项要用本项的交付，但本项{NO_FILES}。"
                    "请先补交文件，或附意见打回到制作阶段；否则下游每一项都会停下来问文件在哪"
                )
        elif not dependencies_ready(db, item):
            status = "WAITING_DEPS"
        if decided:
            if action == "return" and reason != "WORKFLOW_MIGRATION":
                reviewed_run = reviewed_delivery(db, item, target)
            _resolve_decision(db, decided[0], time.time(), action, notes, reviewed_run)
        db.execute(
            "UPDATE work_items SET stage=?,status=?,summary=?,feedback=?,reworks=?,updated=? WHERE id=?",
            (stage, status, notes or verb, notes, encode(counts), time.time(), item),
        )
        if i["status"] == "DONE" and status != "DONE":
            reopen_archived(db, pid, "工作项重新进入流程，已取消归档")
        if action in ("approve", "accept", "deliver", "project_review"):
            from .scheduler import release_dependents
            release_dependents(db, item, time.time())
        if status == "DONE":
            from .delivery_access import remember_accepted
            remember_accepted(db, item)
        if action == "resume_group":
            set_paused(db, pid, False)
            event(db, "CONTROL", "已解除整组阻塞，恢复本组派单", pid)
        label = by_id.get(stage, {}).get("name", stage)
        next_step = "流程已完成" if status == "DONE" else f"下一步「{label}」，" + (
            "等待前置工作项" if status == "WAITING_DEPS" else "等待调度"
        )
        message = f"{i['external_id']} {verb}，{next_step}"
        event(db, "CONTROL", message + (f" · 意见：{notes}" if notes else ""), pid, item)
    if status == "DONE" and not defer_report:
        from .handoff import on_progress
        try:
            report = on_progress(db, data_dir(db), pid)
            if report is not None:
                message += f"。交付报告已生成：{report/'handoff.md'}"
        except (OSError, ValueError, sqlite3.Error) as exc:
            detail = f"签收已保存，交付报告待生成：{exc}"
            event(db, "HANDOFF", detail, pid, item)
            message += "。" + detail
    return message

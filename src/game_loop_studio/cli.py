"""命令行命令分发。

参数定义位于零依赖的 `cli_parser.py`；本模块只做命令路由与数据库会话管理，
每个子命令对应独立处理函数。"""
import json
import os
import sqlite3
import sys
import time
from contextlib import ExitStack
from pathlib import Path

from . import flows, item_control, item_import, packs, projects, reporting, schema, store
from .cli_parser import build_parser


# ---------- standalone commands (no shared DB session) ----------

def _cmd_gui(args, home):
    from .startup import desktop_entry
    launch = desktop_entry()
    return launch(home, args.hidden)


def _cmd_build_installer(args, _home):
    from .packaging import build
    build(args.out, certified=not args.skip_certify)
    return 0


def _cmd_doctor(_args, _home):
    from . import doctor
    return doctor.run()


def _cmd_certify(args, _home):
    from . import certify
    results = certify.certify_all(args.templates or None, progress=print)
    print(certify.text(results))
    return 0 if all(r["passed"] for r in results) else 1


def _cmd_make_launcher(args, _home):
    from .launcher import build, desktop_shortcut
    target = build()
    print(f"已生成 {target}")
    if args.desktop:
        print(f"已创建桌面快捷方式 {desktop_shortcut(target)}")
    return 0


def _cmd_daemon(args, home):
    from .daemon import serve
    serve(home, args.drain, args.managed)
    return 0


def _cmd_templates(_args, _home):
    for t in projects.templates():
        print(f"{t['key']:22} {t['name']} — {t['description']}")
    return 0


STANDALONE_HANDLERS = {
    "templates": _cmd_templates,
    None: _cmd_gui,
    "gui": _cmd_gui,
    "build-installer": _cmd_build_installer,
    "certify": _cmd_certify,
    "doctor": _cmd_doctor,
    "make-launcher": _cmd_make_launcher,
    "daemon": _cmd_daemon,
}


# ---------- database-backed command handlers ----------

def _cmd_run_item(db, args, home):
    from . import adapters
    from .handoff import on_progress
    from .runner import execute
    from .scheduler import claim, finish, recover
    if args.backend and args.backend not in adapters.BUILTIN and not adapters.get(args.backend,home):
        raise ValueError("未知工人后端："+args.backend)
    row = db.execute("SELECT project,stage,status FROM work_items WHERE id=?", (args.item,)).fetchone()
    if not row:
        raise ValueError("工作项不存在")
    if args.current_scene or args.compare_scene:
        from .production_boundary import PROJECT_SIDE
        raise ValueError(PROJECT_SIDE)
    if args.delivery:
        from .production_boundary import check_job
        check_job(home,flows.project_flow(db,row["project"]),{},{"delivery":str(args.delivery.resolve())})
    if args.delivery and not args.delivery.is_dir():
        raise ValueError("找不到交付快照")
    with store.exclusive(home / "daemon.lock") as acquired:
        if not acquired:
            raise ValueError("后台调度正在运行，停止调度后可单项执行")
        recover(db)
        for note in packs.refresh_builtin(db, home):
            print(note, file=sys.stderr)
        job = claim(db, item_id=args.item, worker_backend=args.backend)
        if not job:
            after = db.execute("SELECT status FROM work_items WHERE id=?", (args.item,)).fetchone()
            if row["status"] != "DONE" and after and after["status"] == "DONE":
                on_progress(db, home, row["project"])
                print("流程已完成")
                return 0
            decision = db.execute("SELECT question FROM decisions WHERE item=? AND resolved IS NULL", (args.item,)).fetchone()
            if decision:
                raise ValueError(decision["question"])
            raise ValueError("当前没有符合条件的可执行阶段或工人")
        if args.delivery:
            job["item"]["metadata"]["delivery"] = str(args.delivery.resolve())
        try:
            status, result, log = execute(home, job)
        except Exception as exc:
            status, result, log = "FAILED", {"summary": str(exc)}, home / "runs" / str(job["run"]) / "output.log"
        waiting = False
        while True:
            try:
                finish(db, job, status, result, log)
                break
            except sqlite3.OperationalError as exc:
                if not store.database_busy(exc):
                    raise
                if not waiting:
                    print("本轮执行已结束，正在等待数据库写入回件。", file=sys.stderr)
                    waiting = True
                time.sleep(1)
        on_progress(db, home, row["project"])
        print(job["run"], status, result.get("verdict", ""), result["summary"])
        return 0 if status == "COMPLETED" else 1


def _cmd_probe_worker(_db, args, home):
    from .probe import probe_worker
    status, result, log = probe_worker(home, args.worker)
    print(status, result["summary"], log)
    return 0 if status == "COMPLETED" else 1


def _cmd_demo(db, _args, home):
    print("任务组", packs.demo(db, home))


def _cmd_sync_items(db, args, _home):
    options = dict(o.split("=", 1) for o in args.option if "=" in o)
    if len(options) != len(args.option):
        raise ValueError("--option 需要写成 键=值")
    print("added", packs.sync(db, args.project, **options))


def _cmd_submit_brief(db, args, _home):
    from . import briefs, library
    raw = sys.stdin.read() if str(args.file) == "-" else args.file.read_text("utf-8-sig")
    with ExitStack() as intake:
        prepared = []
        flow = flows.project_flow(db, args.project)
        for spec in args.input:
            slot, sep, path = spec.partition("=")
            if not sep:
                raise ValueError(f"--input 需要写成 槽位=文件：{spec}")
            prepared.append(intake.enter_context(library.stage_inputs(db, flow, {slot.strip(): [Path(path)]})))
        with store.transaction(db):
            bid = briefs.create(
                db, args.project, raw, source=args.source,
                filename="" if str(args.file) == "-" else args.file.name, origin="cli",
            )
            for staged in prepared:
                library.register_inputs(db, bid, staged, source=args.source)
    row = briefs.load(db, bid)
    print(f"brief {bid} · {row['title']} · {len(json.loads(row['plan']))} 项{briefs.summary(json.loads(row['issues']))}")
    print("确认：game-loop-studio confirm-brief", bid)


def _cmd_briefs(db, args, _home):
    from . import briefs
    for r in briefs.pending(db, args.project):
        print(
            f"[{r['id']}] {r['status']:8} {r['title']} · {len(json.loads(r['plan']))} 项"
            f"{briefs.summary(json.loads(r['issues']))} · {r['source'] or r['origin']}"
        )


def _cmd_show_brief(db, args, _home):
    from . import briefs, library, work_order
    r = briefs.preview(db, args.brief)
    slots = work_order.slots(flows.project_flow(db, r["project"]))
    files = library.by_slot(db, r["id"])
    data = {
        "id": r["id"], "status": r["status"], "title": r["title"], "tasks": json.loads(r["plan"]),
        "issues": json.loads(r["issues"]),
        "confirmable": r["status"] == "DRAFT" and bool(json.loads(r["plan"])) and not briefs.has_errors(json.loads(r["issues"])),
        "inputs": [
            {"slot": s["id"], "label": s.get("label", s["id"]), "required": bool(s.get("required")),
             "kinds": s.get("kinds", []), "files": files.get(s["id"], [])}
            for s in slots
        ],
    }
    if args.json:
        print(json.dumps(data, ensure_ascii=False, indent=2))
        return
    print(f"[{r['id']}] {r['title']} · {r['status']}")
    for t in data["tasks"]:
        print(f"  {t['id']:12} {t['title']}  前置 {','.join(d[0] for d in t['depends_on']) or '—'}")
    for s in data["inputs"]:
        state = f"{len(s['files'])} 个文件" if s["files"] else ("必填，还没有" if s["required"] else "可选，没有")
        print(f"  输入 {s['slot']}（{s['label']}）：{state}")
    for i in data["issues"]:
        print(f"  {i['level']:5} {i['task']} {i['message']}")


def _cmd_add_input(db, args, _home):
    from . import library
    added = library.attach(db, args.brief, args.slot, args.files, source="cli")
    print(f"已复制 {len(added)} 个文件进项目库")


def _cmd_studio(db, args, _home):
    from . import studio
    if args.action == "show":
        lines = [f"{k} = {json.dumps(v, ensure_ascii=False)}" for k, v in studio.flatten(studio.load(db))]
        print("\n".join(lines) or "工作室档案是空的。用 studio set <键> <值> 填写，例如 studio set company.rights_holder 示例工作室")
    elif not args.key or (args.action == "set" and args.value is None):
        raise ValueError("用法：studio set <键> <值>，或 studio unset <键>")
    elif args.action == "set":
        studio.set_value(db, args.key, studio.parse_value(args.value))
        print(f"已记入工作室档案：{args.key}")
    else:
        studio.unset(db, args.key)
        print(f"已从工作室档案删除：{args.key}")


def _cmd_tools(db, args, home):
    from . import toolchain
    if args.action == "status":
        print("\n".join(toolchain.status()))
        print("只用托管程序：" + ("开" if toolchain.managed_only() else "关"))
        return
    if args.action == "only":
        if args.name not in ("on", "off"):
            raise ValueError("用法：tools only on 或 tools only off")
        toolchain.set_managed_only(args.name == "on")
        print(
            "不再自动查找这台电脑上的其他版本：只用托管程序和工人里手动指定的路径"
            if args.name == "on"
            else "托管程序优先，没装时仍会在这台电脑上查找"
        )
        return
    names = list(toolchain.MANIFEST) if args.name == "all" else [args.name]
    if not args.name or (args.archive and len(names) > 1):
        raise ValueError("用法：tools install codex|agy|kimi [--from 安装包]，或 tools install all")
    for name in names:
        step = [0]
        def progress(done, total):
            if done - step[0] >= 20 * 1048576 or done == total:
                step[0] = done
                print(f"  已下载 {done/1048576:.0f} / {total/1048576:.0f} MB", flush=True)
        found = toolchain.install(name, args.archive, progress)
        print(f"已安装 {name} {found['version']}：{found['exe']}")
        workers = db.execute("SELECT id,name,executable FROM workers WHERE backend=? AND role!='DISABLED'", (name,)).fetchall()
        for w in workers:
            if not w["executable"]:
                continue
            if args.adopt:
                with store.transaction(db):
                    db.execute("UPDATE workers SET executable='' WHERE id=?", (w["id"],))
                print(f"  {w['name']}：原来手动指定的 {w['executable']} 已清除，改用托管版")
            else:
                print(f"  {w['name']}：手动指定了 {w['executable']}，仍用那一份；加 --adopt 改用托管版")
        if not args.no_check:
            from .probe import probe_worker
            for w in workers:
                try:
                    state, result, _ = probe_worker(home, w["id"], force=True, tools=True)
                    print(f"  自检 {w['name']}：{'通过' if state=='COMPLETED' else '未通过 · '+str(result.get('summary',''))[:200]}")
                except (ValueError, RuntimeError) as exc:
                    print(f"  自检 {w['name']}：没有执行 · {exc}")


def _cmd_boundary(db, args, home):
    from . import boundary, group_policy
    if args.all or args.project is None:
        if not args.all or args.project is not None or args.set or args.fix or args.owner:
            print("用法：boundary <任务组编号> [--set/--fix/--owner]，或 boundary --all（只读）")
            return 2
        worst = 0
        for row in db.execute("SELECT id,name FROM projects WHERE archived IS NULL ORDER BY id").fetchall():
            problems = boundary.group_problems(db, row["id"])
            print(
                f"#{row['id']} {row['name']}：{group_policy.MODES[boundary.mode(db, row['id'])]}"
                + ("" if problems else "，都在边界之内")
            )
            for level, message in problems:
                print(f"  {'错误' if level=='error' else '提醒'}：{message}")
            worst = max(worst, 1 if any(level == "error" for level, _ in problems) else 0)
        return worst
    if args.owner:
        owners = {}
        for entry in args.owner:
            external, _, who = entry.partition("=")
            owners[external.strip()] = who.strip().lower()
        for line in boundary.set_owner(db, args.project, owners):
            print("已处理：", line)
    if args.set:
        for line in boundary.switch(db, home, args.project, args.set):
            print("已处理：", line)
    if args.fix:
        for line in boundary.fix(db, args.project) or ["没有需要处理的工作项"]:
            print("已处理：", line)
    print(f"交付边界：{group_policy.MODES[boundary.mode(db, args.project)]}")
    problems = boundary.group_problems(db, args.project)
    for level, message in problems:
        print(f"  {'错误' if level=='error' else '提醒'}：{message}")
    if not problems:
        print("  设置与工作项都在边界之内")
    return 1 if any(level == "error" for level, _ in problems) else 0


def _cmd_export(db, args, _home):
    from . import library
    items, files = library.export(db, args.project, args.target, include_unfinished=args.all)
    print(f"已导出 {items} 项、{files} 个文件到 {args.target}")


def _cmd_confirm_brief(db, args, _home):
    from . import briefs
    print(briefs.confirm(db, args.brief))


def _cmd_move_brief(db, args, _home):
    from . import briefs
    tasks, issues = briefs.move(db, args.brief, args.project)
    print(f"任务书 {args.brief} 已移到任务组 {args.project}：{len(tasks)} 项{briefs.summary(issues)}")


def _cmd_discard_brief(db, args, _home):
    from . import briefs
    print(briefs.discard(db, args.brief))


def _cmd_plan_brief(_db, args, home):
    from . import briefs
    ok, message = briefs.plan_with_agent(home, args.brief, args.worker)
    print(message)
    return 0 if ok else 1


def _cmd_guide(db, args, home):
    from . import guide
    if not args.topic:
        for key, title, _ in guide.topics():
            print(f"{key:16} {title}")
    else:
        print(guide.render(args.topic, db, home, args.project))


def _cmd_handoff(db, args, home):
    from . import handoff
    target = handoff.write(db, home, args.project)
    if args.json:
        print((target / "handoff.json").read_text("utf-8"))
    else:
        print(f"已生成交付报告：{target/'handoff.md'}")
        print(f"机器可读版本：{target/'handoff.json'}")


def _cmd_cleanup(db, args, home):
    from . import cleanup
    if args.apply:
        keys = [k.strip() for k in args.apply.split(",") if k.strip()]
        unknown = set(keys) - set(cleanup.CATEGORIES)
        if unknown:
            raise ValueError("未知的清理类别：" + "、".join(sorted(unknown)))
        freed, problems = cleanup.apply(db, home, keys, args.project)
        print(f"已释放 {cleanup.human(freed)}")
        for line in problems:
            print("未能删除：" + line)
    else:
        for key, info in cleanup.scan(db, home, args.project).items():
            print(f"{key:<10}{info['label']}　{cleanup.human(info['bytes'])}（{info['count']} 项）　{info['about']}")
        print("预览完毕，没有删除任何文件。确认后运行：cleanup --apply runs,planning …")


def _cmd_insights(db, args, _home):
    from . import insights
    insights.create_due(db)
    if args.json:
        print(json.dumps(insights.report_json(db, args.project, args.scope), ensure_ascii=False, indent=2))
    else:
        print(insights.report_markdown(db, args.project, args.scope))


def _cmd_update(db, args, home):
    from . import updates
    found = updates.check(db, force=True)
    if not found:
        print(
            f"已是最新版本 {updates.version()}"
            if updates.setting(db, updates.URL)
            else "尚未设置更新地址，请在「设置 → 应用 → 运行行为 → 版本更新」中开启 GitHub 版本检查"
        )
    elif args.action == "check":
        print(f"有新版本 {found['version']}（当前 {updates.version()}）" + (f"：{found['notes']}" if found.get("notes") else ""))
    else:
        target = updates.download(found, args.to or home / "updates")
        print(f"已下载并核对：{target}。退出工作台后运行它即可升级，工作数据保留")


def _cmd_diagnostics(db, args, _home):
    from . import diagnostics
    if args.consent:
        with store.transaction(db):
            store.set_setting(db, diagnostics.CONSENT, int(args.consent == "on"))
        print("已同意回传诊断数据" if args.consent == "on" else "已撤回回传诊断数据的同意")
    if args.out:
        print(f"已写入 {diagnostics.export(db, args.out, args.days)}")
    if args.send:
        print(diagnostics.send(db, args.days))
    if not (args.consent or args.out or args.send):
        print(json.dumps(diagnostics.collect(db, args.days), ensure_ascii=False, indent=2))


def _cmd_metrics(db, args, _home):
    from . import metrics
    since = {"all": 0, "7d": time.time() - 7 * 86400, "24h": time.time() - 86400}[args.scope]
    pids = [args.project] if args.project else [r[0] for r in db.execute("SELECT id FROM projects ORDER BY id")]
    report = {
        "scope": args.scope,
        "interventions": metrics.interventions(db, args.project, since),
        "defects": metrics.defects(db, args.project, since),
        "quality": {str(pid): metrics.quality(db, pid, since) for pid in pids},
    }
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return
    act = report["interventions"]
    print("统计范围：" + {"all": "全部记录", "7d": "最近 7 天", "24h": "最近 24 小时"}[args.scope])
    print(f"找人 {act['business']+act['needless']} 次：真正需要判断 {act['business']} 次，本该自动处理 {act['needless']} 次")
    for label, count in act["needless_causes"].items():
        print(f"  · {label} {count}")
    print(f"自动处理 {act['auto']} 次，换人完成 {act['rerouted']} 次")
    print("最常见的问题：")
    for g in report["defects"][:10] or [None]:
        print(
            "  （没有）" if g is None else
            f"  {g['count']:>3} 次 · {g['group'] or '调度'} · {g['stage'] or '-'} · {g['category']}"
            + (f"（{g['cause']}）" if g["cause"] else "") + f" · {g['items']} 项"
        )
    print("质量（本期完成的工作项）：")
    for pid, q in report["quality"].items():
        if q["items"]:
            print(
                f"  任务组 {pid}：{q['items']} 件 · 一次通过 {q['first_pass']:.0%} · 被打回 {q['returned']:.0%}"
                f" · 单件 {q['tokens_per_item']:,.0f} tokens · 平均 {q['minutes_per_item']:.0f} 分钟"
            )


def _cmd_surveys(db, args, _home):
    from . import insights
    insights.create_due(db)
    for s in insights.pending_surveys(db, args.project):
        sheet = json.loads(s["snapshot"])
        print(f"[{s['id']}] {sheet.get('title','')} · {sheet['items']} 项 · 自动评估 {sheet['auto_grade']} · {sheet['tokens']:,} tokens")


def _cmd_answer_survey(db, args, _home):
    from . import insights
    print(insights.submit_survey(
        db, args.survey, overall=args.overall, quality=args.quality,
        met=args.met, timeliness=args.timeliness, comment=args.comment,
    ))


def _cmd_new_from_template(db, args, home):
    umbrella = args.umbrella or store.split_name(args.name)[0]
    group_name = store.split_name(args.name)[1] if not args.umbrella else args.name
    pid, examples = projects.create_group(db, home, umbrella, group_name, ("template", args.template))
    print(f"任务组 {pid}" + (f"，示例任务书 {examples} 项待确认" if examples else ""))


def _cmd_refresh_packs(db, _args, home):
    print("\n".join(packs.refresh_builtin(db, home)) or "内置包已是最新")


def _cmd_import_workflow(db, args, _home):
    print("任务组", flows.activate(db, args.yaml))


def _cmd_import_items(db, args, _home):
    print("新增工作项", item_import.import_items(db, args.project, json.loads(args.json.read_text("utf-8-sig"))))


def _cmd_toggle_pause(db, args, _home):
    if not db.execute("SELECT 1 FROM projects WHERE id=?", (args.project,)).fetchone():
        raise ValueError("任务组不存在")
    store.set_paused(db, args.project, args.command == "pause")


def _cmd_item_control(db, args, _home):
    print(item_control.control(
        db, args.item, args.command, notes=getattr(args, "notes", ""),
        decision_id=args.decision, files=getattr(args, "files", ()),
        delivery_run=getattr(args, "delivery_run", None),
    ))


def _cmd_report(db, args, home):
    print(reporting.make_digest(db, home, args.project))


def _cmd_simulate(_db, args, home):
    from . import simulate
    report = simulate.simulate(home, progress=print)
    if args.preflight:
        report["preflight"] = simulate.preflight(home, progress=print)
    print(simulate.text(report))


def _cmd_archive(db, args, _home):
    state = projects.archive_group(db, args.project)
    print(f"已归档任务组 {args.project}：{state['detail']}")


def _cmd_unarchive(db, args, _home):
    changed = projects.unarchive_group(db, args.project)
    print(f"已取消归档任务组 {args.project}，派单保持暂停" if changed else f"任务组 {args.project} 没有归档")


def _cmd_status(db, _args, _home):
    shown = None
    for p in db.execute("SELECT * FROM projects ORDER BY umbrella,id"):
        if p["umbrella"] != shown:
            shown = p["umbrella"]
            print(f"项目 {shown}")
        state = projects.group_state(db, p["id"])
        print(
            f"  任务组 [{p['id']}] {store.group_label(p['name'])} · {state['label']}（{state['detail']}）"
            f" · {'暂停' if p['paused'] else '派单中'} · 流程 {p['flow_key']}"
        )
        if p["archived"]:
            continue   # archived groups list only their summary line
        for i in db.execute("""SELECT i.*,d.id decision_id,d.question FROM work_items i
                            LEFT JOIN decisions d ON d.item=i.id AND d.resolved IS NULL
                            WHERE i.project=? ORDER BY i.id""", (p["id"],)):
            print(f"    {i['id']}  {i['external_id']:10} {i['status']:14} {i['stage']:20} {i['title']}")
            if i["decision_id"]:
                print(f"        决定 #{i['decision_id']}  {i['question']}")


DB_HANDLERS = {
    "run-item": _cmd_run_item,
    "probe-worker": _cmd_probe_worker,
    "demo": _cmd_demo,
    "sync-items": _cmd_sync_items,
    "submit-brief": _cmd_submit_brief,
    "briefs": _cmd_briefs,
    "show-brief": _cmd_show_brief,
    "add-input": _cmd_add_input,
    "studio": _cmd_studio,
    "tools": _cmd_tools,
    "boundary": _cmd_boundary,
    "export": _cmd_export,
    "confirm-brief": _cmd_confirm_brief,
    "move-brief": _cmd_move_brief,
    "discard-brief": _cmd_discard_brief,
    "plan-brief": _cmd_plan_brief,
    "guide": _cmd_guide,
    "handoff": _cmd_handoff,
    "cleanup": _cmd_cleanup,
    "insights": _cmd_insights,
    "update": _cmd_update,
    "diagnostics": _cmd_diagnostics,
    "metrics": _cmd_metrics,
    "surveys": _cmd_surveys,
    "answer-survey": _cmd_answer_survey,
    "new-from-template": _cmd_new_from_template,
    "refresh-packs": _cmd_refresh_packs,
    "import-workflow": _cmd_import_workflow,
    "import-items": _cmd_import_items,
    "resume": _cmd_toggle_pause,
    "pause": _cmd_toggle_pause,
    "approve": _cmd_item_control,
    "answer": _cmd_item_control,
    "accept": _cmd_item_control,
    "deliver": _cmd_item_control,
    "republish": _cmd_item_control,
    "report": _cmd_report,
    "simulate": _cmd_simulate,
    "archive": _cmd_archive,
    "unarchive": _cmd_unarchive,
    "status": _cmd_status,
}


def main(argv=None):
    # External agents read this output through a pipe; keep it UTF-8 regardless of the Windows code page.
    # Done before parsing so --help and usage errors are UTF-8 too.
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure") and not stream.isatty():
            stream.reconfigure(encoding="utf-8")
    parser = build_parser()
    args = parser.parse_args(argv)
    home = args.data_dir.resolve()
    os.environ["GLS_ACTIVE_HOME"] = str(home)  # lets adapter lookups find this data folder's imported adapters
    try:
        standalone = STANDALONE_HANDLERS.get(args.command)
        if standalone is not None:
            return standalone(args, home)
        db = schema.init(home)
        try:
            handler = DB_HANDLERS.get(args.command)
            code = handler(db, args, home) if handler is not None else 0
            return 0 if code is None else code
        finally:
            db.close()
    except (OSError, ValueError, KeyError, sqlite3.Error) as exc:
        print(f"Game Loop Studio · {exc}", file=sys.stderr)
        return 1

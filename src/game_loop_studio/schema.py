"""打开数据目录：建表、按需迁移旧数据、写入初始工人，并恢复上次中断的后台调用。"""
from pathlib import Path

from .assignments import RERUN_LABELS
from .flows import activate
from .store import connect, event, last_run_folder, reviewed_delivery, split_name, transaction
from .workflow import absolute_delivery, delivery_base, encode, parse


SCHEMA_VERSION = 2
_SCHEMA_SQL = "BEGIN IMMEDIATE;\n" + Path(__file__).with_name("schema.sql").read_text("utf-8") + "\nCOMMIT;\n"
_FRESH_SETTINGS = (
    ("seed_workers", "1"),
    ("seed_kimi_code", "1"),
    ("seed_chatgptapi", "1"),
    ("chatgptapi_production_v1", "1"),
    ("retired_gemini_cli", "1"),
    ("decision_origins_v1", "1"),
    ("anchored_deliveries_v1", "1"),
    ("account_blocks_v1", "1"),
)


def init(home):
    Path(home).mkdir(parents=True, exist_ok=True)
    db = connect(home)
    try:
        _initialize(db,home)
    except BaseException:
        db.close()
        raise
    return db


def _sync_id_watermarks(db, home):
    # A restored database or a deleted legacy group may leave newer deliveries on disk.
    db.execute("""INSERT INTO settings(key,value)
        VALUES('last_run_id',max(?,(SELECT coalesce(max(id),0) FROM stage_runs)))
        ON CONFLICT(key) DO UPDATE SET value=max(CAST(settings.value AS INTEGER),CAST(excluded.value AS INTEGER))""",
        (last_run_folder(Path(home)/"runs"),))
    db.execute("""INSERT INTO settings(key,value)
        VALUES('last_brief_id',max(?,(SELECT coalesce(max(id),0) FROM briefs)))
        ON CONFLICT(key) DO UPDATE SET value=max(CAST(settings.value AS INTEGER),CAST(excluded.value AS INTEGER))""",
        (last_run_folder(Path(home)/"planning"),))


def _initialize(db,home):
    home = Path(home)
    fresh = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='projects'").fetchone() is None
    if db.execute("PRAGMA journal_mode").fetchone()[0].lower() != "wal":
        db.execute("PRAGMA journal_mode=WAL")
    db.executescript(_SCHEMA_SQL)
    if fresh:
        with transaction(db):
            _sync_id_watermarks(db, home)
            for name, backend, role, tags, capacity, scope in (
                ("本地脚本", "script", "PRIMARY", ["verify"], 3, "WORKER"),
                ("Codex", "codex", "DISABLED", ["review"], 1, "WORKER"),
                ("Antigravity", "agy", "DISABLED", ["produce","review"], 1, "WORKER"),
                ("Kimi Code", "kimi", "DISABLED", ["produce"], 1, "GROUP"),
                ("ChatGPT API", "chatgptapi", "DISABLED", ["produce","review"], 1, "WORKER"),
            ):
                db.execute("""INSERT INTO workers(name,backend,role,priority,capacity,tags,quota_group,cooldown_scope)
                           VALUES(?,?,?,100,?,?,?,?)""", (name,backend,role,capacity,encode(tags),backend,scope))
            db.executemany("INSERT OR IGNORE INTO settings(key,value) VALUES(?,?)", _FRESH_SETTINGS)
            db.execute("CREATE INDEX IF NOT EXISTS decision_receipts ON decisions(reviewed_run,id) WHERE reviewed_run IS NOT NULL")
        db.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
        if (home/"library").is_dir():
            from .input_staging import recover as recover_inputs
            recover_inputs(db)
        return
    with transaction(db):
        _sync_id_watermarks(db, home)
        brief_columns = {r["name"] for r in db.execute("PRAGMA table_info(briefs)")}
        for name,definition in (("source_format","TEXT NOT NULL DEFAULT ''"),
                                ("generated_ids","TEXT NOT NULL DEFAULT '{}'"),("review_base","TEXT"),
                                ("answers","TEXT NOT NULL DEFAULT '{}'"),("prior_raw","TEXT"),
                                ("planning_execution","INTEGER")):
            if name not in brief_columns:
                db.execute(f"ALTER TABLE briefs ADD COLUMN {name} {definition}")
        worker_columns = {r["name"] for r in db.execute("PRAGMA table_info(workers)")}
        # Optional unit prices per million tokens; 0 means a flat subscription where only tokens are tracked.
        for name in ("price_in","price_out","price_cached"):
            if name not in worker_columns:
                db.execute(f"ALTER TABLE workers ADD COLUMN {name} REAL NOT NULL DEFAULT 0")
        if "effort" not in worker_columns:
            db.execute("ALTER TABLE workers ADD COLUMN effort TEXT NOT NULL DEFAULT ''")
        if "personal_tools" not in worker_columns:
            # 1: this worker may use the computer's personal tools (MCP servers, plugins). Default: a clean toolset.
            db.execute("ALTER TABLE workers ADD COLUMN personal_tools INTEGER NOT NULL DEFAULT 0")
        if "routed_only" not in worker_columns:
            # NULL follows the tool's default (Kimi Code only takes stages routed to it); 0/1 is the operator's choice.
            db.execute("ALTER TABLE workers ADD COLUMN routed_only INTEGER")
        run_columns = {r["name"] for r in db.execute("PRAGMA table_info(stage_runs)")}
        if "dispatch_mode" not in run_columns:
            db.execute("ALTER TABLE stage_runs ADD COLUMN dispatch_mode TEXT NOT NULL DEFAULT 'unknown'")
        if "assignment" not in run_columns:
            db.execute("ALTER TABLE stage_runs ADD COLUMN assignment TEXT NOT NULL DEFAULT ''")
        migrate_review_history(db)
        if "last_completed_run" not in {r["name"] for r in db.execute("PRAGMA table_info(decisions)")}:
            # NULL preserves the historical time-based rule for older decisions.
            db.execute("ALTER TABLE decisions ADD COLUMN last_completed_run INTEGER")
        # A project (e.g. a game) holds several task groups; each projects row is one task group with its own flow.
        project_columns = {r["name"] for r in db.execute("PRAGMA table_info(projects)")}
        if "handoff_key" not in project_columns:
            db.execute("ALTER TABLE projects ADD COLUMN handoff_key TEXT")
        if "umbrella" not in project_columns:
            db.execute("ALTER TABLE projects ADD COLUMN umbrella TEXT")
        if "archived" not in project_columns:
            # When a finished task group was put away; NULL while it is in use.
            db.execute("ALTER TABLE projects ADD COLUMN archived REAL")
        fill_umbrellas(db)
        from .accounts import table as account_table
        account_table(db)
        from .group_policy import ensure as policy_tables
        policy_tables(db)
        from .stage_assignment import ensure as assignment_tables
        assignment_tables(db)
        if not db.execute("SELECT 1 FROM settings WHERE key='decision_origins_v1'").fetchone():
            # Historical imports, worker questions and human gates shared one reason.
            # Only gates emitted a DECISION event. An import has no earlier run.
            db.execute("""UPDATE decisions AS d SET reason=CASE WHEN EXISTS (
                    SELECT 1 FROM stage_runs r WHERE r.item=d.item AND r.started<=d.created
                ) THEN 'WORKER_QUESTION' ELSE 'PRESTART_QUESTION' END
                WHERE reason='STAGE_NEED_HUMAN' AND (resolved IS NULL OR (action='freeze' AND
                    EXISTS (SELECT 1 FROM work_items i WHERE i.id=d.item AND i.status='FROZEN')
                    AND d.id=(SELECT max(prior.id) FROM decisions prior WHERE prior.item=d.item)))
                AND NOT EXISTS (
                    SELECT 1 FROM events e WHERE e.item=d.item AND e.kind='DECISION'
                    AND e.ts>=d.created AND (d.resolved IS NULL OR e.ts<=d.resolved) AND e.message=d.question)""")
            db.execute("INSERT INTO settings VALUES('decision_origins_v1','1')")
        if not db.execute("SELECT 1 FROM settings WHERE key='seed_workers'").fetchone():
            for name, backend, role, tags, capacity in (
                ("本地脚本", "script", "PRIMARY", ["verify"], 3),
                ("Codex", "codex", "DISABLED", ["review"], 1),
                ("Antigravity", "agy", "DISABLED", ["produce","review"], 1),
            ):
                db.execute("""INSERT INTO workers(name,backend,role,priority,capacity,tags,quota_group)
                           VALUES(?,?,?,100,?,?,?)""", (name,backend,role,capacity,encode(tags),backend))
            db.execute("INSERT INTO settings VALUES('seed_workers','1')")
        if not db.execute("SELECT 1 FROM settings WHERE key='seed_kimi_code'").fetchone():
            if not db.execute("SELECT 1 FROM workers WHERE backend='kimi'").fetchone():
                db.execute("""INSERT INTO workers(name,backend,role,priority,capacity,tags,quota_group,cooldown_scope)
                    VALUES('Kimi Code','kimi','DISABLED',100,1,'["produce"]','kimi','GROUP')""")
            db.execute("INSERT INTO settings VALUES('seed_kimi_code','1')")
        if not db.execute("SELECT 1 FROM settings WHERE key='seed_chatgptapi'").fetchone():
            db.execute("""INSERT OR IGNORE INTO workers(name,backend,role,priority,capacity,tags,quota_group)
                SELECT 'ChatGPT API','chatgptapi','DISABLED',100,1,'["produce","review"]','chatgptapi'
                WHERE NOT EXISTS (SELECT 1 FROM workers WHERE backend='chatgptapi')""")
            db.execute("INSERT INTO settings VALUES('seed_chatgptapi','1')")
        if not db.execute("SELECT 1 FROM settings WHERE key='chatgptapi_production_v1'").fetchone():
            db.execute("""UPDATE workers SET tags='["produce","review"]' WHERE backend='chatgptapi'
                AND CASE WHEN json_valid(tags) THEN json(tags) END='["review"]'""")
            db.execute("INSERT INTO settings VALUES('chatgptapi_production_v1','1')")
        # Preserve historical Gemini run and usage records under their original identity.
        if not db.execute("SELECT 1 FROM settings WHERE key='retired_gemini_cli'").fetchone():
            agy = db.execute("SELECT id FROM workers WHERE backend='agy' ORDER BY id LIMIT 1").fetchone()
            db.execute("UPDATE work_items SET pinned=? WHERE pinned IN (SELECT id FROM workers WHERE backend='gemini')",
                       (agy[0] if agy else None,))
            db.execute("UPDATE workers SET role='DISABLED' WHERE backend='gemini'")
            db.execute("""DELETE FROM health_checks WHERE target IN (SELECT name FROM workers WHERE backend='gemini')
                       OR (category='网络' AND target='Google Gemini')""")
            db.execute("INSERT INTO settings VALUES('retired_gemini_cli','1')")
        if not db.execute("SELECT 1 FROM settings WHERE key='anchored_deliveries_v1'").fetchone():
            anchor_legacy_deliveries(db)
            db.execute("INSERT INTO settings VALUES('anchored_deliveries_v1','1')")
    if db.execute("PRAGMA user_version").fetchone()[0] != SCHEMA_VERSION:
        db.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
    recover_background_calls(db,home)
    migrate_stage_assignments(db)
    from .flows import migrate_delivery_boundary
    migrate_delivery_boundary(db,home)
    from .input_staging import recover as recover_inputs
    recover_inputs(db)


def anchor_legacy_deliveries(db):
    """Anchor legacy relative paths once. A signed item's last completed stage records its workspace version."""
    rows = db.execute("""WITH items AS (SELECT id,status,project,CASE WHEN json_valid(metadata) THEN metadata END AS meta
        FROM work_items) SELECT i.id,i.status,p.active_version,json_extract(i.meta,'$.delivery') AS delivery
        FROM items i JOIN projects p ON p.id=i.project WHERE json_type(i.meta,'$.delivery')='text'""").fetchall()
    by_version = {}
    for row in rows:
        value = row["delivery"]
        if not isinstance(value,str) or not value.strip() or Path(value).is_absolute():
            continue
        version = row["active_version"]
        if row["status"]=="DONE":
            last = db.execute("SELECT version FROM stage_runs WHERE item=? AND status='COMPLETED' ORDER BY id DESC LIMIT 1",
                              (row["id"],)).fetchone()
            if last:
                version = last[0]
        try:
            if version not in by_version:
                source = db.execute("SELECT source FROM workflow_versions WHERE id=?",(version,)).fetchone()
                by_version[version] = parse(source[0]) if source else {}
            flow = by_version[version]
            base = delivery_base(flow)
            if base is None or not base.is_absolute():
                continue
            resolved = absolute_delivery(flow,{"delivery":value})["delivery"]
        except (ValueError,TypeError,AttributeError,OSError,RuntimeError):
            continue
        if resolved!=value:
            db.execute("UPDATE work_items SET metadata=json_set(metadata,'$.delivery',?) WHERE id=?",(resolved,row["id"]))


def migrate_review_history(db):
    if "origin" not in {r["name"] for r in db.execute("PRAGMA table_info(rerun_requests)")}:
        db.execute("ALTER TABLE rerun_requests ADD COLUMN origin TEXT NOT NULL DEFAULT 'unknown'")
        db.execute("""UPDATE rerun_requests AS q SET origin=COALESCE((SELECT action FROM decisions d
            WHERE d.item=q.item AND action IN ('rerun','auto_switch','auto_failover')
            ORDER BY resolved DESC,id DESC LIMIT 1),'unknown')""")
        # Old review records used the same label for automated and manual requests.
        for run in db.execute("""SELECT r.id,(SELECT d.action FROM decisions d WHERE d.item=r.item
            AND d.resolved<=r.started AND d.resolved>=COALESCE((SELECT max(p.started) FROM stage_runs p
            WHERE p.item=r.item AND p.id<r.id),0) ORDER BY d.resolved DESC,d.id DESC LIMIT 1) origin
            FROM stage_runs r WHERE r.assignment LIKE '%（本次指定重跑）%'""").fetchall():
            label = RERUN_LABELS.get(run["origin"],RERUN_LABELS["unknown"])
            db.execute("UPDATE stage_runs SET assignment=replace(assignment,'（本次指定重跑）',?) WHERE id=?",
                       ("（"+label+"）",run["id"]))
    legacy = "reviewed_run" not in {r["name"] for r in db.execute("PRAGMA table_info(decisions)")}
    if legacy:
        db.execute("ALTER TABLE decisions ADD COLUMN reviewed_run INTEGER REFERENCES stage_runs")
        old = db.execute("""SELECT d.*,i.stage,i.status FROM decisions d JOIN work_items i ON i.id=d.item
                WHERE d.action IN ('return','approve','accept') AND d.reason!='WORKFLOW_MIGRATION'""").fetchall()
        for d in old:
            stage = None
            if d["action"]=="return":
                # Legacy returns omitted the chosen stage. A subsequent manual jump makes inference ambiguous.
                next_run = db.execute("SELECT stage,started FROM stage_runs WHERE item=? AND started>=? ORDER BY id LIMIT 1",
                                      (d["item"],d["resolved"])).fetchone()
                if not next_run and d["status"] not in ("QUEUED","WAITING_DEPS"):
                    continue
                until = next_run["started"] if next_run else None
                changed = db.execute("""SELECT 1 FROM events WHERE item=? AND kind='CONTROL' AND ts>=?
                    AND (? IS NULL OR ts<?) LIMIT 1 OFFSET 1""",(d["item"],d["resolved"],until,until)).fetchone()
                if changed:
                    continue
                stage = next_run["stage"] if next_run else d["stage"]
            receipt = reviewed_delivery(db,d["item"],stage,d["created"])
            db.execute("UPDATE decisions SET reviewed_run=? WHERE id=?",(receipt,d["id"]))
    db.execute("CREATE INDEX IF NOT EXISTS decision_receipts ON decisions(reviewed_run,id) WHERE reviewed_run IS NOT NULL")
    if legacy:
        from .insights import brief_items,performance
        for survey in db.execute("""SELECT s.id,s.project,s.brief,b.title FROM surveys s JOIN briefs b ON b.id=s.brief
                WHERE s.status='PENDING'""").fetchall():
            items = brief_items(db,survey["brief"])
            if items:
                sheet = performance(db,survey["project"],items)
                db.execute("UPDATE surveys SET snapshot=? WHERE id=?",(encode({**sheet,"title":survey["title"]}),survey["id"]))


def fill_umbrellas(db):
    for row in db.execute("SELECT id,name FROM projects WHERE umbrella IS NULL OR umbrella=''").fetchall():
        db.execute("UPDATE projects SET umbrella=? WHERE id=?",(split_name(row["name"])[0],row["id"]))


def recover_background_calls(db,home):
    from .briefs import recover_planning
    from .probe import recover_probes
    recover_planning(db,home)
    recover_probes(db,home)


def migrate_stage_assignments(db):
    """Flows no longer name workers: move worker_routes / review_order of every task group into its settings."""
    from .stage_assignment import has_legacy
    for row in db.execute("""SELECT p.id,p.path,v.source FROM projects p JOIN workflow_versions v ON v.id=p.active_version""").fetchall():
        if not has_legacy(row["source"]):
            continue
        path = Path(row["path"])
        try:
            source = path.read_text("utf-8-sig") if path.is_file() else row["source"]
            if not has_legacy(source):
                source = row["source"]        # the file was already cleaned; clean the active version too
            activate(db,path,source=source,write=path.is_file())
        except (OSError,ValueError) as exc:
            event(db,"POLICY",f"流程里的工人分配没有迁移：{exc}",row["id"])

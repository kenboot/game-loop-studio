CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
INSERT OR IGNORE INTO settings VALUES ('digest_interval_minutes','240');
CREATE TABLE IF NOT EXISTS projects (
 id INTEGER PRIMARY KEY, flow_key TEXT NOT NULL UNIQUE, name TEXT NOT NULL, path TEXT NOT NULL,
 active_version INTEGER, paused INTEGER NOT NULL DEFAULT 1, digest_minutes INTEGER,
 next_digest REAL, created REAL NOT NULL,
 handoff_key TEXT, umbrella TEXT, archived REAL,
 delivery_mode TEXT, done_standard TEXT, evidence_scope TEXT
);
CREATE TABLE IF NOT EXISTS workflow_versions (
 id INTEGER PRIMARY KEY, project INTEGER NOT NULL REFERENCES projects,
 source TEXT NOT NULL, digest TEXT NOT NULL, created REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS workflow_drafts (
 project INTEGER PRIMARY KEY REFERENCES projects(id) ON DELETE CASCADE,
 base_version INTEGER NOT NULL REFERENCES workflow_versions(id), disk_source TEXT NOT NULL,
 source TEXT NOT NULL, selected_stage TEXT, revision INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS workers (
 id INTEGER PRIMARY KEY, name TEXT NOT NULL UNIQUE, backend TEXT NOT NULL, model TEXT NOT NULL DEFAULT '', effort TEXT NOT NULL DEFAULT '',
 role TEXT NOT NULL, priority INTEGER NOT NULL, capacity INTEGER NOT NULL, tags TEXT NOT NULL,
 locks TEXT NOT NULL DEFAULT '[]', quota_group TEXT NOT NULL DEFAULT '', cooldown_scope TEXT NOT NULL DEFAULT 'WORKER',
 daily_cap INTEGER NOT NULL DEFAULT 0, used INTEGER NOT NULL DEFAULT 0, usage_day TEXT NOT NULL DEFAULT '',
 cooldown REAL NOT NULL DEFAULT 0, auth_error INTEGER NOT NULL DEFAULT 0, error TEXT NOT NULL DEFAULT '',
 executable TEXT NOT NULL DEFAULT '',
 price_in REAL NOT NULL DEFAULT 0, price_out REAL NOT NULL DEFAULT 0, price_cached REAL NOT NULL DEFAULT 0,
 personal_tools INTEGER NOT NULL DEFAULT 0, routed_only INTEGER, account INTEGER
);
CREATE TABLE IF NOT EXISTS work_items (
 id INTEGER PRIMARY KEY, project INTEGER NOT NULL REFERENCES projects, external_id TEXT NOT NULL,
 title TEXT NOT NULL, group_name TEXT NOT NULL, metadata TEXT NOT NULL, stage TEXT NOT NULL, status TEXT NOT NULL,
 priority INTEGER NOT NULL DEFAULT 100, pinned INTEGER REFERENCES workers, reworks TEXT NOT NULL DEFAULT '{}',
 summary TEXT NOT NULL DEFAULT '', feedback TEXT NOT NULL DEFAULT '', updated REAL NOT NULL,
 UNIQUE(project,external_id)
);
CREATE INDEX IF NOT EXISTS dispatch ON work_items(status,priority,id);
-- Read models shared by the customer results, project selector and handoff publisher.
-- Removed items retain their history. Ordinary frozen items still belong to the batch.
CREATE VIEW IF NOT EXISTS batch_items AS
 SELECT i.*, json_type(i.metadata,'$.removed') IS 'object' AS removed_from_batch,
        i.status IN ('BLOCKED','NEED_HUMAN','FROZEN') AS held
 FROM work_items i;
CREATE VIEW IF NOT EXISTS batch_progress AS
 SELECT p.id AS project, p.created, p.paused, max(i.updated) AS stamp,
        count(i.id) FILTER (WHERE NOT i.removed_from_batch) AS total,
        count(i.id) FILTER (WHERE i.removed_from_batch) AS removed,
        count(i.id) FILTER (WHERE NOT i.removed_from_batch AND i.status='DONE') AS done,
        count(i.id) FILTER (WHERE NOT i.removed_from_batch AND i.status='FROZEN') AS frozen,
        count(i.id) FILTER (WHERE NOT i.removed_from_batch AND i.held) AS held
 FROM projects p LEFT JOIN batch_items i ON i.project=p.id GROUP BY p.id;
CREATE TABLE IF NOT EXISTS rerun_requests (
 item INTEGER PRIMARY KEY REFERENCES work_items, stage TEXT NOT NULL, worker INTEGER NOT NULL REFERENCES workers,
 origin TEXT NOT NULL DEFAULT 'unknown'
);
CREATE TABLE IF NOT EXISTS review_assignments (
 project INTEGER NOT NULL REFERENCES projects, stage TEXT NOT NULL, workers TEXT NOT NULL, PRIMARY KEY(project,stage)
);
CREATE TABLE IF NOT EXISTS dependencies (
 item INTEGER NOT NULL REFERENCES work_items, prerequisite INTEGER NOT NULL REFERENCES work_items,
 milestone TEXT NOT NULL, PRIMARY KEY(item,prerequisite,milestone)
);
CREATE TABLE IF NOT EXISTS passed_stages (
 item INTEGER NOT NULL REFERENCES work_items, stage TEXT NOT NULL, PRIMARY KEY(item,stage)
);
CREATE TABLE IF NOT EXISTS stage_runs (
 id INTEGER PRIMARY KEY, item INTEGER NOT NULL REFERENCES work_items, version INTEGER NOT NULL REFERENCES workflow_versions,
 stage TEXT NOT NULL, worker INTEGER REFERENCES workers, attempt INTEGER NOT NULL,
 status TEXT NOT NULL, verdict TEXT, summary TEXT NOT NULL DEFAULT '', result TEXT NOT NULL DEFAULT '{}',
 started REAL NOT NULL, finished REAL, log TEXT NOT NULL DEFAULT '', dispatch_mode TEXT NOT NULL DEFAULT 'unknown',
 assignment TEXT NOT NULL DEFAULT '', claimed_account INTEGER, claimed_label TEXT, claimed_pool TEXT
);
CREATE INDEX IF NOT EXISTS history ON stage_runs(item,id);
CREATE TABLE IF NOT EXISTS resource_locks (
 key TEXT PRIMARY KEY, run INTEGER NOT NULL REFERENCES stage_runs, expires REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS decisions (
 id INTEGER PRIMARY KEY, item INTEGER NOT NULL REFERENCES work_items, reason TEXT NOT NULL, question TEXT NOT NULL,
 created REAL NOT NULL, resolved REAL, action TEXT, notes TEXT, reviewed_run INTEGER REFERENCES stage_runs,
 last_completed_run INTEGER
);
CREATE UNIQUE INDEX IF NOT EXISTS one_open ON decisions(item) WHERE resolved IS NULL;
CREATE TABLE IF NOT EXISTS decision_materials (
 decision INTEGER NOT NULL REFERENCES decisions ON DELETE CASCADE,
 source TEXT NOT NULL, path TEXT NOT NULL, PRIMARY KEY(decision,source)
);
CREATE TABLE IF NOT EXISTS decision_material_versions (
 decision INTEGER NOT NULL REFERENCES decisions ON DELETE CASCADE,
 source TEXT NOT NULL, path TEXT NOT NULL, saved REAL, withdrawn REAL,
 PRIMARY KEY(decision,path)
);
INSERT OR IGNORE INTO decision_material_versions(decision,source,path)
 SELECT decision,source,path FROM decision_materials;
CREATE VIEW IF NOT EXISTS open_group_stops AS
 SELECT i.project,d.id FROM decisions d JOIN work_items i ON i.id=d.item
 WHERE d.reason='GROUP_BLOCKED' AND d.resolved IS NULL;
CREATE TABLE IF NOT EXISTS events (
 id INTEGER PRIMARY KEY, ts REAL NOT NULL, project INTEGER REFERENCES projects, item INTEGER REFERENCES work_items,
 kind TEXT NOT NULL, message TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS item_routing_events ON events(item,id) WHERE kind IN ('PIN','DISPATCH');
CREATE TABLE IF NOT EXISTS digests (
 id INTEGER PRIMARY KEY, project INTEGER NOT NULL REFERENCES projects, created REAL NOT NULL, markdown TEXT NOT NULL, path TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS briefs (
 id INTEGER PRIMARY KEY, project INTEGER NOT NULL REFERENCES projects, status TEXT NOT NULL,
 title TEXT NOT NULL DEFAULT '', source TEXT NOT NULL DEFAULT '', origin TEXT NOT NULL DEFAULT '',
 request TEXT NOT NULL DEFAULT '', raw TEXT NOT NULL, plan TEXT NOT NULL DEFAULT '[]', issues TEXT NOT NULL DEFAULT '[]',
 source_format TEXT NOT NULL DEFAULT '', generated_ids TEXT NOT NULL DEFAULT '{}', review_base TEXT,
 answers TEXT NOT NULL DEFAULT '{}', prior_raw TEXT, planning_execution INTEGER,
 created REAL NOT NULL, updated REAL NOT NULL, decided REAL, note TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS open_briefs ON briefs(project,status);
CREATE TABLE IF NOT EXISTS health_checks (
 category TEXT NOT NULL, target TEXT NOT NULL, state TEXT NOT NULL, detail TEXT NOT NULL,
 checked REAL NOT NULL, PRIMARY KEY(category,target)
);
CREATE TABLE IF NOT EXISTS executions (
 id INTEGER PRIMARY KEY, run INTEGER UNIQUE REFERENCES stage_runs, worker INTEGER NOT NULL REFERENCES workers,
 backend TEXT NOT NULL, model TEXT NOT NULL, started REAL NOT NULL, updated REAL NOT NULL,
 finished REAL, state TEXT NOT NULL DEFAULT 'RUNNING', activity TEXT NOT NULL,
 called INTEGER NOT NULL DEFAULT 0, prompt_bytes INTEGER, response_bytes INTEGER,
 input_tokens INTEGER, output_tokens INTEGER, cached_tokens INTEGER, total_tokens INTEGER,
 source_dir TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS worker_traffic ON executions(worker,started);
CREATE TABLE IF NOT EXISTS brief_items (
 brief INTEGER NOT NULL REFERENCES briefs, item INTEGER NOT NULL REFERENCES work_items, PRIMARY KEY(brief,item)
);
CREATE TABLE IF NOT EXISTS surveys (
 id INTEGER PRIMARY KEY, project INTEGER NOT NULL REFERENCES projects, brief INTEGER UNIQUE REFERENCES briefs,
 status TEXT NOT NULL DEFAULT 'PENDING', created REAL NOT NULL, answered REAL,
 overall INTEGER, quality INTEGER, met TEXT, timeliness INTEGER, comment TEXT NOT NULL DEFAULT '',
 workers TEXT NOT NULL DEFAULT '{}', snapshot TEXT NOT NULL DEFAULT '{}', score INTEGER, grade TEXT
);
CREATE TABLE IF NOT EXISTS lessons (
 id INTEGER PRIMARY KEY, project INTEGER NOT NULL REFERENCES projects, stage TEXT NOT NULL, text TEXT NOT NULL,
 source TEXT NOT NULL, active INTEGER NOT NULL DEFAULT 1, created REAL NOT NULL, UNIQUE(project,stage,text)
);
-- A stage stopped by this computer's environment (a local tool crashed, no graphics session) waits here before an
-- automatic retry; no foreign key so deleting a task group never trips over a stale hold.
CREATE TABLE IF NOT EXISTS item_holds (item INTEGER PRIMARY KEY, until REAL NOT NULL, reason TEXT NOT NULL);
-- Files handed in with a brief, copied into the workbench's own project library (see library.py). No foreign keys:
-- deleting a brief or a task group never trips over its library records.
CREATE TABLE IF NOT EXISTS library_inputs (id INTEGER PRIMARY KEY, project INTEGER NOT NULL, brief INTEGER,
 slot TEXT NOT NULL, name TEXT NOT NULL, sha256 TEXT NOT NULL, size INTEGER NOT NULL, path TEXT NOT NULL,
 source TEXT NOT NULL DEFAULT '', added REAL NOT NULL);
CREATE INDEX IF NOT EXISTS library_by_path ON library_inputs(path);
CREATE INDEX IF NOT EXISTS library_by_brief ON library_inputs(brief,slot);
-- What a worker said it cannot do (listen to audio, view images): kept across task groups, see capabilities.py.
CREATE TABLE IF NOT EXISTS worker_limits (worker INTEGER NOT NULL, capability TEXT NOT NULL,
 stage_name TEXT NOT NULL DEFAULT '', detail TEXT NOT NULL DEFAULT '', project INTEGER, item INTEGER, created REAL NOT NULL,
 PRIMARY KEY (worker,capability,stage_name));
-- Worker accounts and per-account cooldown/auth blocks (see accounts.py).
CREATE TABLE IF NOT EXISTS accounts (
 id INTEGER PRIMARY KEY, backend TEXT NOT NULL, label TEXT NOT NULL, kind TEXT NOT NULL,
 home TEXT NOT NULL DEFAULT '', secret TEXT NOT NULL DEFAULT '', hint TEXT NOT NULL DEFAULT '',
 region TEXT NOT NULL DEFAULT '', created REAL NOT NULL, checked REAL, state TEXT NOT NULL DEFAULT '',
 detail TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS account_blocks (
 pool TEXT NOT NULL, account INTEGER NOT NULL, kind TEXT NOT NULL, until REAL NOT NULL,
 detail TEXT NOT NULL, PRIMARY KEY(pool,account,kind)
);
-- Task group rules and stage routing preferences (see group_policy.py, stage_assignment.py).
CREATE TABLE IF NOT EXISTS group_rules (
 id INTEGER PRIMARY KEY, project INTEGER NOT NULL REFERENCES projects, text TEXT NOT NULL,
 source TEXT NOT NULL DEFAULT '', active INTEGER NOT NULL DEFAULT 1, created REAL NOT NULL,
 UNIQUE(project,text)
);
CREATE TABLE IF NOT EXISTS stage_preferences (
 id INTEGER PRIMARY KEY, project INTEGER NOT NULL REFERENCES projects, stage TEXT NOT NULL,
 worker TEXT NOT NULL, conditions TEXT NOT NULL DEFAULT '{}', position INTEGER NOT NULL DEFAULT 0,
 created REAL NOT NULL, UNIQUE(project,stage,worker,conditions)
);

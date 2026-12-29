-- 2026-10-27 backlog build, W20 (task 0054): personal agent engine phase 2 (the design notes
-- 1.1, 1.3, 2.4, 2.5, 7.4, 9; the design notes). Additive only: new tables and new
-- nullable columns. Ships dark: no rows. No web job exists until the owner creates one (the school
-- job is created only once he gives the URL, OPERATIONS 29.4).
--
-- Every new table carries caller, scope and owner (PA 2.7), like migrations 0017-0019.

-- One row per engine model run (a triage session: mail or web). The daily caps of decision 11
-- (60 runs or USD 10 per local day and owner) are counted from here; /usage and the digest show it.
-- `day` is the local day (matters_tz) the run was recorded on. A triage answer served from the
-- worker's 24 h cache is not a model run and gets no row.
CREATE TABLE engine_usage (
    usage_id INTEGER PRIMARY KEY AUTOINCREMENT,
    caller TEXT NOT NULL,
    scope TEXT NOT NULL,
    owner TEXT NOT NULL,
    day TEXT NOT NULL,                       -- YYYY-MM-DD, local
    kind TEXT NOT NULL CHECK (kind IN ('triage_mail', 'triage_web')),
    job_id INTEGER REFERENCES job (job_id),
    run_id INTEGER REFERENCES job_run (run_id),
    task_id INTEGER REFERENCES task (task_id),
    cost_usd REAL,                           -- as Claude Code reported it (NULL if it did not)
    created_at TEXT NOT NULL,
    UNIQUE (task_id, kind)                   -- a re-delivered completion is counted once
);
CREATE INDEX engine_usage_day ON engine_usage (owner, day);

-- "You hear once" (decision 11): the day the cap was announced, per owner (the cap is per person
-- and day, whatever scope the job runs in: W15's mail watcher uses 'personal', W14's jobs
-- 'personal:owner').
CREATE TABLE engine_budget_notice (
    owner TEXT NOT NULL,
    day TEXT NOT NULL,
    caller TEXT NOT NULL,
    scope TEXT NOT NULL,                     -- the scope of the first run that waited
    queued INTEGER NOT NULL DEFAULT 0,       -- runs that waited because of the cap that day
    notified_at TEXT,                        -- NULL: not told yet (quiet hours: the digest says it)
    PRIMARY KEY (owner, day)
);

-- One row per run of a web job (watch with source web, or a run job such as the school job):
-- what the fetch found. The digest shows unchanged and changed checks since the last digest.
CREATE TABLE web_check (
    run_id INTEGER PRIMARY KEY REFERENCES job_run (run_id),
    caller TEXT NOT NULL,
    scope TEXT NOT NULL,
    owner TEXT NOT NULL,
    job_id INTEGER NOT NULL REFERENCES job (job_id),
    task_id INTEGER REFERENCES task (task_id),
    outcome TEXT NOT NULL CHECK (outcome IN (
        'unchanged', 'changed', 'first', 'baseline', 'deferred', 'needs_login', 'blocked', 'error')),
    page_hash TEXT,
    title TEXT,                              -- the page <title>, cut (shown in the digest)
    http_status INTEGER,
    documents INTEGER NOT NULL DEFAULT 0,    -- new PDFs handed to the file pipeline this run
    summary TEXT,                            -- Shelly's one-line summary of the change (triage)
    told INTEGER NOT NULL DEFAULT 0,         -- 1: the brief message went out (0 in quiet hours)
    error TEXT,
    checked_at TEXT NOT NULL
);
CREATE INDEX web_check_job ON web_check (job_id, checked_at);
CREATE INDEX web_check_scope ON web_check (scope, checked_at);

-- PDFs linked from a watched page, once per content hash (PA 7.4: "downloaded once per hash and
-- handed to the file pipeline"). The file itself goes to harbor-files; nothing is stored here
-- but its identity and the hand-off id.
CREATE TABLE web_document (
    doc_id INTEGER PRIMARY KEY AUTOINCREMENT,
    caller TEXT NOT NULL,
    scope TEXT NOT NULL,
    owner TEXT NOT NULL,
    job_id INTEGER NOT NULL REFERENCES job (job_id),
    url TEXT NOT NULL,
    sha256 TEXT NOT NULL,
    size INTEGER,
    name TEXT,
    handoff_id TEXT,                         -- spool hand-off id (NULL: the pipeline was not there)
    run_id INTEGER REFERENCES job_run (run_id),
    first_seen_at TEXT NOT NULL,
    UNIQUE (job_id, sha256)
);

-- watch_cursor (0017) gains the HTTP validators of the last page fetch (conditional GET: a page
-- that answers 304 Not Modified costs the site almost nothing) and when it was fetched.
ALTER TABLE watch_cursor ADD COLUMN page_etag TEXT;
ALTER TABLE watch_cursor ADD COLUMN page_last_modified TEXT;
ALTER TABLE watch_cursor ADD COLUMN page_fetched_at TEXT;

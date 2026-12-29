-- task 0099 (N0 foundation), owner S1 (0112): the school brief, child-centred (handoff 2026-10-29
-- section 5 item 5 S1; family doc v0.7 "Weekly school brief" and "EXA sources and child grade
-- progression"). Additive; empty until S1 ships. `person` / `scope` are the parent's (today
-- 'owner', 'personal:owner'); `child` is a slug ('maya'). One job per child, not per URL
-- (child_profile.job_id). Grade progression only on verified evidence (child_enrollment.evidence);
-- URLs are stored exactly as given (never corrected), never built by editing digits.
-- Originals are stored through harbor-files (school_issue.file_id); no PDF bytes here.

CREATE TABLE child_profile (
    child_id INTEGER PRIMARY KEY AUTOINCREMENT,
    caller TEXT NOT NULL,
    scope TEXT NOT NULL,
    owner TEXT NOT NULL,
    person TEXT NOT NULL,
    child TEXT NOT NULL,                       -- slug, 'maya'
    display_name TEXT NOT NULL,
    school TEXT NOT NULL,                      -- 'Example Academy'
    school_domain TEXT,                        -- 'school.example' (school mail sender)
    status TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active','paused','archived')),
    job_id INTEGER REFERENCES job (job_id),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE (person, scope, child)
);

-- The dated profile: academic year, grade, effective dates, enrollment history.
CREATE TABLE child_enrollment (
    enrollment_id INTEGER PRIMARY KEY AUTOINCREMENT,
    child_id INTEGER NOT NULL REFERENCES child_profile (child_id),
    person TEXT NOT NULL,
    scope TEXT NOT NULL,
    academic_year TEXT NOT NULL,               -- '2026-2027'
    grade TEXT NOT NULL,                       -- '1', '3' (school's own label)
    status TEXT NOT NULL CHECK (status IN ('active','upcoming','past')),
    effective_from TEXT,
    effective_to TEXT,
    evidence TEXT NOT NULL DEFAULT '[]',       -- JSON: official navigation URLs, page sha256, dates
    verified_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE (child_id, academic_year)
);

CREATE TABLE school_source (
    source_id INTEGER PRIMARY KEY AUTOINCREMENT,
    child_id INTEGER NOT NULL REFERENCES child_profile (child_id),
    enrollment_id INTEGER REFERENCES child_enrollment (enrollment_id),
    person TEXT NOT NULL,
    scope TEXT NOT NULL,
    kind TEXT NOT NULL CHECK (kind IN ('grade_page','newsletter_archive','mail','calendar')),
    url TEXT,                                  -- exactly as supplied (public, no login)
    sender_domain TEXT,                        -- kind 'mail'
    status TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active','paused','stale','broken')),
    structure_sha256 TEXT,                     -- page structure fingerprint (a change pauses for review)
    consecutive_failures INTEGER NOT NULL DEFAULT 0,
    last_checked_at TEXT,
    last_ok_at TEXT,
    note TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX school_source_child ON school_source (child_id, kind);

-- One newsletter issue (a PDF). A replacement at the same URL is a new row (new sha256) that
-- supersedes the old one.
CREATE TABLE school_issue (
    issue_id INTEGER PRIMARY KEY AUTOINCREMENT,
    source_id INTEGER NOT NULL REFERENCES school_source (source_id),
    child_id INTEGER NOT NULL REFERENCES child_profile (child_id),
    person TEXT NOT NULL,
    scope TEXT NOT NULL,
    url TEXT NOT NULL,
    filename TEXT,
    title TEXT,
    grade TEXT,
    academic_year TEXT,
    listed_date TEXT,                          -- date shown on the listing
    issue_date TEXT,                           -- the PDF's own issue date
    publication_evidence TEXT NOT NULL DEFAULT '{}',  -- JSON: listing position, dates, filename hints
    sha256 TEXT NOT NULL,
    supersedes_issue_id INTEGER REFERENCES school_issue (issue_id),
    file_id TEXT,                              -- harbor-files catalog id of the stored original
    text_method TEXT CHECK (text_method IN ('code','vision','mixed','none')),
    extracted TEXT,                            -- JSON items, each cited to page or section (T3-derived)
    status TEXT NOT NULL DEFAULT 'new' CHECK (status IN ('new','extracted','briefed','unreadable',
        'superseded')),
    fetched_at TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE (source_id, url, sha256)
);
CREATE INDEX school_issue_child ON school_issue (child_id, issue_date);

CREATE TABLE school_brief (
    brief_id INTEGER PRIMARY KEY AUTOINCREMENT,
    caller TEXT NOT NULL,
    scope TEXT NOT NULL,
    owner TEXT NOT NULL,
    person TEXT NOT NULL,
    child_id INTEGER NOT NULL REFERENCES child_profile (child_id),
    issue_id INTEGER REFERENCES school_issue (issue_id),
    previous_issue_id INTEGER REFERENCES school_issue (issue_id),
    kind TEXT NOT NULL DEFAULT 'brief' CHECK (kind IN ('brief','status_notice')),
    status TEXT NOT NULL DEFAULT 'draft' CHECK (status IN ('draft','held','sent','failed','preview')),
    body TEXT NOT NULL DEFAULT '{}',           -- JSON sections (news, events, supplies, forms,
                                               -- payments, deadlines), each line cited
    changes TEXT NOT NULL DEFAULT '{}',        -- JSON: new / changed / overdue vs the previous issue
    notice TEXT,                               -- status_notice: missing | stale | unreadable | paused
    task_id INTEGER REFERENCES task (task_id),
    model TEXT,
    cost_usd REAL,
    signal_id INTEGER,
    held_until TEXT,                           -- quiet hours: held to 07:40
    sent_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX school_brief_child ON school_brief (child_id, created_at);

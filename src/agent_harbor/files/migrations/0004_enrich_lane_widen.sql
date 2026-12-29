-- files.sqlite 0004 (integration (wave B), 2026-10-27): widen enrich_request.lane to every lane.
-- 0002 allowed only ('pdf', 'image'). W19 (sheet, office, video) stored stand-ins and W17 (audio)
-- kept its summaries out of this table. SQLite cannot change a CHECK in place, so this is the ONE
-- deliberate table rebuild in files.sqlite (an exception to "additive only"; the design notes).
--
-- Safe for older code: same table name, same columns in the same order (0002's, then 0003's
-- `purpose`), same defaults, NOT NULLs, other CHECKs and indexes. Every value the old CHECK
-- allowed is still allowed, so code that writes only 'pdf'/'image' keeps working on this schema.
--
-- Runner contract (store.FilesDB.migrate): the script runs inside BEGIN IMMEDIATE with
-- foreign_keys=ON (it cannot be switched off inside a transaction), then PRAGMA foreign_key_check
-- runs before COMMIT. That is fine here: no table references enrich_request (it is only a child
-- of `file`), so DROP TABLE does not cascade or fail, and every copied row keeps its file_id.
-- No triggers or views exist on it (0001-0003); its two indexes are recreated below.

CREATE TABLE enrich_request_new (
    request_id     INTEGER PRIMARY KEY,
    file_id        INTEGER NOT NULL REFERENCES file(file_id),
    lane           TEXT NOT NULL CHECK (lane IN ('pdf', 'image', 'audio', 'sheet', 'office', 'video')),
    mode           TEXT NOT NULL CHECK (mode IN ('text', 'pdf', 'image', 'none')),
    model          TEXT,
    trusted        INTEGER NOT NULL DEFAULT 0 CHECK (trusted IN (0, 1)),
    status         TEXT NOT NULL CHECK (status IN ('pending', 'claimed', 'done', 'failed', 'skipped')),
    reason         TEXT,
    attempts       INTEGER NOT NULL DEFAULT 0,
    verdict        TEXT,
    cost_usd       REAL,
    duration_ms    INTEGER,
    num_turns      INTEGER,
    claude_version TEXT,
    created_at     TEXT NOT NULL,
    updated_at     TEXT NOT NULL,
    finished_at    TEXT,
    purpose        TEXT NOT NULL DEFAULT 'file' CHECK (purpose IN ('file', 'refresh'))
);

INSERT INTO enrich_request_new (
    request_id, file_id, lane, mode, model, trusted, status, reason, attempts, verdict, cost_usd,
    duration_ms, num_turns, claude_version, created_at, updated_at, finished_at, purpose
)
SELECT
    request_id, file_id, lane, mode, model, trusted, status, reason, attempts, verdict, cost_usd,
    duration_ms, num_turns, claude_version, created_at, updated_at, finished_at, purpose
FROM enrich_request;

DROP TABLE enrich_request;
ALTER TABLE enrich_request_new RENAME TO enrich_request;

CREATE INDEX enrich_request_file ON enrich_request(file_id);
CREATE INDEX enrich_request_status ON enrich_request(status, updated_at);

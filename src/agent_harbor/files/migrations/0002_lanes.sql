-- files.sqlite 0002 (W9, 2026-10-27): PDF and image lanes + file_enrich requests
-- (the design notes and 3.1). Additive only: one new table, no change to 0001.
--
-- One row per enrichment attempt of a file. harbor-files writes the request into
-- <home>/spool/enrich/pending/, the mini worker claims it (rename to claimed/), runs the restricted
-- Claude session (Read of that one staged file only) and writes the verdict to done/.
-- harbor-files validates the verdict again (never trusts it) and turns it into a proposal.
-- status:
--   pending   request written, waiting for the worker
--   claimed   the worker took it (claimed/ file seen); requeued if it stays there too long
--   done      a valid verdict became a proposal
--   failed    the worker or the verdict failed; the file got the local (catalog-only) proposal
--   skipped   no model call by policy: caption "private", untrusted source with the switch off,
--             or the file was decided by a human before the verdict arrived
CREATE TABLE enrich_request (
    request_id     INTEGER PRIMARY KEY,
    file_id        INTEGER NOT NULL REFERENCES file(file_id),
    lane           TEXT NOT NULL CHECK (lane IN ('pdf', 'image')),
    mode           TEXT NOT NULL CHECK (mode IN ('text', 'pdf', 'image', 'none')),
    model          TEXT,
    trusted        INTEGER NOT NULL DEFAULT 0 CHECK (trusted IN (0, 1)),
    status         TEXT NOT NULL CHECK (status IN ('pending', 'claimed', 'done', 'failed', 'skipped')),
    reason         TEXT,                   -- why skipped / failed (shown in logs and health)
    attempts       INTEGER NOT NULL DEFAULT 0,
    verdict        TEXT,                   -- the validated, masked verdict (JSON), never raw model text
    cost_usd       REAL,                   -- usage of the worker's Claude run (FP 11: usage)
    duration_ms    INTEGER,
    num_turns      INTEGER,
    claude_version TEXT,
    created_at     TEXT NOT NULL,
    updated_at     TEXT NOT NULL,
    finished_at    TEXT
);
CREATE INDEX enrich_request_file ON enrich_request(file_id);
CREATE INDEX enrich_request_status ON enrich_request(status, updated_at);

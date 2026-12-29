-- files.sqlite 0005 (review fixes wave B, 2026-10-27, finding 4): per-file backoff for the
-- encryption backlog (files filed in clear that must be encrypted, files/secure.py encrypt_backlog).
-- Before this, one file that kept failing (missing copy, hash mismatch, age error) was retried first
-- on every tick, re-read from HomeData each time and blocked every file after it.
-- Additive only: one new table; nothing in 0001-0004 changes. Older code never reads it.
CREATE TABLE encrypt_retry (
    file_id     INTEGER PRIMARY KEY REFERENCES file(file_id),
    attempts    INTEGER NOT NULL DEFAULT 0,
    next_at     TEXT NOT NULL,          -- ISO UTC; not tried again before this
    gave_up     INTEGER NOT NULL DEFAULT 0 CHECK (gave_up IN (0, 1)),
    last_error  TEXT,
    updated_at  TEXT NOT NULL
);

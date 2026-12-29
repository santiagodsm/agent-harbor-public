-- files.sqlite 0003 (W18, task 0052, 2026-10-27): age encryption at rest, the auto-file threshold,
-- the filing digest and /reprocess (the design notes decisions 6, 8, 11; sections 3.5, 7, 8).
-- Additive only: new columns with defaults and one new table; nothing in 0001/0002 changes.

-- SHA-256 and size of the bytes actually stored on HomeData. For an encrypted file this is the
-- ciphertext (`file.sha256` stays the plaintext hash, used for dedupe and the read-back after
-- decryption). Recorded BEFORE the copy starts, so a resumed filing can recognise its own copy.
ALTER TABLE file ADD COLUMN stored_sha256 TEXT;
ALTER TABLE file ADD COLUMN stored_size INTEGER;

-- Why a file in `filing` is held in the inbox instead of being filed. Today only
-- 'encryption_unavailable': a file that must be encrypted while the age recipient or the `age`
-- binary is missing. Never filed in clear; filed (encrypted) when the key appears. NULL = not held.
ALTER TABLE file ADD COLUMN hold_reason TEXT;
ALTER TABLE file ADD COLUMN held_at TEXT;

-- What an enrichment request is for: 'file' (the normal lane of a landed file) or 'refresh'
-- (/reprocess of a filed file: update title, summary, tags and text, never move the file).
ALTER TABLE enrich_request ADD COLUMN purpose TEXT NOT NULL DEFAULT 'file' CHECK (purpose IN ('file', 'refresh'));

-- /reprocess requests (API and the files_reprocess tool). The service loop runs them one at a
-- time, never in the API thread. mode: 'lane' = a pending file goes back through rules and its
-- lane; 'refresh' = a filed file is re-read (decrypted to staging if needed) and its catalog
-- fields are refreshed in place.
CREATE TABLE reprocess_request (
    request_id   INTEGER PRIMARY KEY,
    file_id      INTEGER NOT NULL REFERENCES file(file_id),
    caller       TEXT NOT NULL,
    mode         TEXT NOT NULL CHECK (mode IN ('lane', 'refresh')),
    status       TEXT NOT NULL CHECK (status IN ('pending', 'running', 'done', 'failed')),
    reason       TEXT,
    created_at   TEXT NOT NULL,
    finished_at  TEXT
);
CREATE INDEX reprocess_request_status ON reprocess_request(status, request_id);
CREATE INDEX decision_by_time ON decision(decided_by, decided_at);

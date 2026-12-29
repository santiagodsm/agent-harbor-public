-- task 0079 (A2, owner of 0035): context_provenance accepts the awareness brief's source kinds
-- (the design notes: memory / instruction / tracker / setting, plus matter for
-- section F). One table rebuild (SQLite cannot alter a CHECK), the 0026 / 0034 precedent. Every
-- old row and kind is kept; rows are copied with an explicit column list (never SELECT *). The
-- columns are unchanged, so the old code (bd05be9) still inserts its rows on the new schema.

CREATE TABLE context_provenance_new (
    provenance_id INTEGER PRIMARY KEY AUTOINCREMENT,
    execution_id INTEGER NOT NULL REFERENCES execution (execution_id),
    task_id INTEGER NOT NULL,
    conversation_id INTEGER NOT NULL,
    agent_id TEXT NOT NULL,
    project TEXT,
    source_kind TEXT NOT NULL CHECK (source_kind IN (
        'task_brief', 'summary', 'recent_messages', 'session', 'context_file', 'decisions_file',
        'referenced_file', 'dependency_result', 'handoff',
        'memory', 'instruction', 'tracker', 'setting', 'matter')),
    source_ref TEXT NOT NULL,                -- file path, session id, summary:<id>, memory:<id>
    revision TEXT,                           -- git commit of main; 'brief:<kind>:<section>' (0079)
    content_sha256 TEXT,                     -- of the full source (before any truncation)
    bytes_used INTEGER NOT NULL DEFAULT 0,
    truncated INTEGER NOT NULL DEFAULT 0 CHECK (truncated IN (0, 1)),
    created_at TEXT NOT NULL
);
INSERT INTO context_provenance_new (provenance_id, execution_id, task_id, conversation_id, agent_id,
                                    project, source_kind, source_ref, revision, content_sha256,
                                    bytes_used, truncated, created_at)
SELECT provenance_id, execution_id, task_id, conversation_id, agent_id, project, source_kind,
       source_ref, revision, content_sha256, bytes_used, truncated, created_at
FROM context_provenance;
DROP TABLE context_provenance;
ALTER TABLE context_provenance_new RENAME TO context_provenance;
CREATE INDEX context_provenance_exec ON context_provenance (execution_id);
CREATE INDEX context_provenance_task ON context_provenance (task_id);

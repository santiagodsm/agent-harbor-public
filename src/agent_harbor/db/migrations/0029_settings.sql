-- task 0077 (P1 foundation), owner A4a (0081): self-settings (the design notes). The
-- registry of keys is code (awareness/settings_registry.py); a row exists only after his tap.
-- Additive only; empty until A4a ships (awareness/settings.effective answers the registry default).

CREATE TABLE setting (
    person TEXT NOT NULL,
    scope TEXT NOT NULL,
    key TEXT NOT NULL,
    value TEXT NOT NULL,                       -- JSON
    version INTEGER NOT NULL,
    change_id INTEGER NOT NULL,                -- the setting_change that set it
    updated_at TEXT NOT NULL,
    PRIMARY KEY (person, scope, key)
);

CREATE TABLE setting_change (
    change_id INTEGER PRIMARY KEY AUTOINCREMENT,
    person TEXT NOT NULL,
    scope TEXT NOT NULL,
    key TEXT NOT NULL,
    old_value TEXT,
    new_value TEXT NOT NULL,
    payload_sha256 TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending','applied','rejected','undone','expired')),
    requested_by TEXT NOT NULL,                -- 'telegram:<id>' | '<agent>'
    origin TEXT NOT NULL,
    decided_by TEXT,
    decided_at TEXT,
    undo_of INTEGER REFERENCES setting_change (change_id),
    created_at TEXT NOT NULL
);
CREATE INDEX setting_change_key ON setting_change (person, scope, key, change_id);

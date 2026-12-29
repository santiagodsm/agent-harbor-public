-- 2026-10-27 task 0024: coding from Telegram with cross-review between Shelly and Inky.
--
-- project.home_agent: the default author of dev tasks on that project (Shelly for mini projects,
-- Inky for MacBook projects). The reviewer is always a different worker (exclude_agent).
ALTER TABLE project ADD COLUMN home_agent TEXT;
UPDATE project SET home_agent = 'mini-worker' WHERE home_agent IS NULL;

-- agent-harbor itself becomes a codable project (its authoritative bare repo
-- /Users/harbor/repos/agent-harbor.git already exists). Self-modification goes through the same
-- cross-review + harbor-merge gate; most of its paths are high risk (the owner approves); deploy
-- stays manual (scripts/install-mini.sh). Nothing here deploys a merge.
INSERT OR IGNORE INTO project (name, gateway_repo, default_branch, allowed_paths, registered_by,
    created_at, test_command, home_agent)
  VALUES ('agent-harbor', 'agent-harbor', 'main', '["*"]', 'telegram:1000000001',
          strftime('%Y-%m-%dT%H:%M:%fZ', 'now'), 'uv run pytest -q', 'mini-worker');

-- approval_request.kind: 'merge' (the existing high-risk merge approval) or 'owner_override'
-- (the confirm step of "Approve without review": the owner merges a waiting change himself).
ALTER TABLE approval_request ADD COLUMN kind TEXT NOT NULL DEFAULT 'merge'
    CHECK (kind IN ('merge', 'owner_override'));

-- change_track: the waiting notice ("waiting for Inky's review (MacBook asleep)") is posted once
-- per head sha; override_sha/override_by: the owner pressed "Approve without review" for that sha
-- and the coordinator still has to show him the confirm step (risk + files from harbor-merge).
ALTER TABLE change_track ADD COLUMN waiting_notice_sha TEXT;
ALTER TABLE change_track ADD COLUMN override_sha TEXT;
ALTER TABLE change_track ADD COLUMN override_by TEXT;

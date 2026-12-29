# Architecture

## Parts

| Part | Runs as | Job |
|---|---|---|
| Coordinator ("Pilot") | LaunchAgent on the Mac mini | Telegram, task queue, approvals, schedules, merges |
| Mini worker ("Shelly") | LaunchAgent on the Mac mini | Runs Claude Code for most tasks |
| MacBook worker ("Inky") | LaunchAgent on the MacBook | Heavier work and code review |
| `harbor-files`, `transcribe-svc` | optional LaunchAgents on the mini | File library; local speech to text |
| `harbor` account | no background programs | Owns the Git repositories. Reached only over SSH |

Names and labels of the agents are in `src/agent_harbor/agents.json`.

## Life of a task

1. A Telegram message arrives. The gateway drops it unless the sender is `owner.telegram_user_id`.
2. The coordinator saves the message and creates a task in SQLite.
3. A worker asks for work and receives a lease with a fence number. If the worker disappears, the
   lease ends, and a late answer with an old fence is refused.
4. The worker runs Claude Code in its own folder with the tools allowed for that agent. It writes a
   journal on disk before it reports, so an answer survives a lost connection.
5. The coordinator checks the result and posts it in the topic where the question came from.

A task whose outcome is unknown is never run again by itself. It is marked for attention.

## Rules the code enforces

- **The coordinator never runs a model.** `tests/test_phase1_rule1.py` checks this.
- **Approvals are exact.** The hash of the message, recipients included, is stored with the
  approval. `harbor-mac` checks it again before sending, and each approval works once.
- **Fail closed.** A missing identity, setting, approval or drive means no action.
- **Only the home network and Tailscale** can reach the worker API, and each request needs a token.
- **The external drive never blocks.** Calls to it have a time limit and run outside the event loop.
- **Trust levels.** Your own messages can give orders. Everything read from mail, texts, web pages
  and files is untrusted and wrapped in markers before a model sees it.

## Code changes

The main branch lives in the `harbor` account. A worker can push only its own task branches, because
SSH keys map to worker identities (`gateway/harbor-shell`, `gateway/hooks/update`). `harbor-merge`
moves `main` after a review by a different worker on the same commit, with passing tests. Paths
listed in `gateway/risk-policy.json` also need your approval. GitHub is only a mirror.

## Data

Everything is under `~/agent-harbor` on the mini's internal disk: `data/agent.sqlite`, `config/`,
`logs/`, `app/`, `venv/`. Projects and the file library live on an external drive named `HomeData`.
The drive's volume UUID is checked before each use, so another disk is never written by mistake.
`backup/` makes an encrypted copy every night, and the MacBook pulls it.

## Settings

`src/agent_harbor/personal.py` reads `harbor.toml`. LaunchAgents, shell scripts and the Swift helper
cannot read it, so `scripts/configure.py` writes the same values into a copy of the tree at install
time. The repository always keeps example values.

# Agent Harbor

Agent Harbor is a personal AI agent that runs on your own Macs and that you control from Telegram.
You send a message, and a Claude Code session on one of the Macs does the work and answers in the
chat. It can reach your files, mail, calendar, reminders, contacts, text messages and a web browser.

This is the public copy of a system I built for myself and use every day. I removed my personal
details, moved the settings into one file, and left out my work logs and history. It is a personal
lab project, not a product: read it, copy the parts you like, or set up your own.

**Before you install it:** the agents run Claude Code without a sandbox. They can read, write and
run commands as your macOS user. Read [Safety](#safety) first.

## What it does

- **Chat and tasks.** Ask for things in Telegram. Each project gets its own topic. When the agent
  needs you, it sends a card with buttons.
- **Files.** Send a photo, a PDF or a voice note. It reads it, files it and makes it searchable.
  Voice notes are transcribed on the Mac.
- **Mail and texts.** It sorts new mail and iMessage, tells you what matters and drafts replies.
  Nothing is sent until you tap Approve on the exact text.
- **Calendar and reminders.** It adds events, spots conflicts and changes, and sends one summary
  in the morning.
- **Memory and standing instructions.** You can see, change and undo each one.
- **Trackers.** Trips, subscriptions found in receipts, school newsletters, things to do, weather.
- **A browser you can take over.** It stops at logins, passwords and CAPTCHAs, and hands you the
  live page on your phone.
- **It writes and reviews its own code.** One agent writes a change, another reviews it, the tests
  run, and only then can it be merged.
- **It handles its own failures.** It records why a run failed, tries another way, and repairs or
  pauses a broken scheduled job.

## How it works

```
  your phone (Telegram)
        |
  Pilot, the coordinator (Mac mini): plain Python, no AI model
  routes messages, keeps the task list, asks for approvals
        |
        +-----------------------------+
        |                             |
  Shelly, worker on the Mac mini   Inky, worker on the MacBook
  runs Claude Code                 runs Claude Code, reviews code
        |
  tools: mail, calendar, reminders, contacts, texts, files, Drive, browser, weather
```

- The coordinator never calls a model. It decides who does the work, keeps the record in SQLite and
  posts approval cards.
- Workers ask the coordinator for tasks and run each one as a Claude Code session with a fixed set
  of tools.
- Apple apps are reached through a small Swift helper, `tools/harbor-mac`, that holds the macOS
  permissions.
- Cheap checks run first in plain code. A model is called only when something changed.

More detail is in [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md).

## Set it up

Follow [docs/SETUP.md](docs/SETUP.md). It goes in stages, and you can stop after any of them:

1. Run the tests on any computer.
2. Chat with an agent on one Mac.
3. Add Apple apps and the other services.
4. Add the Git gateway, so agents can change code behind a review.
5. Add a second Mac.

Your settings go in one file, `~/agent-harbor/config/harbor.toml`, copied from
[`harbor.example.toml`](src/agent_harbor/harbor.example.toml). It stays outside the repository.
The coordinator and the workers refuse to start on example values.

## Safety

What keeps it in check:

- **Sending and deleting need your tap.** Each approval is tied to the exact content and works once.
- **Outside text is data, not instructions.** Mail, texts, web pages and documents are fenced off
  before a model sees them. Only your Telegram account can give orders.
- **Every feature has an off switch**, in `~/agent-harbor/config/awareness.json`.
- **Secrets stay out of the code**, in `secrets.env` and the macOS Keychain.
- **Backups are encrypted**, and every command an agent runs is logged.

What it does not solve:

- An agent with full access can make a mistake that no approval card covers, such as deleting a
  local file.
- Hostile text in a mail or a web page is reduced as a risk, not removed. Nothing limits where an
  agent can connect on the internet.
- The review step for code stops accidents. It is not a wall against an agent that is trying to get
  around it, because the agents run in the same macOS account as the coordinator.
- What the agents read is sent to Anthropic to be processed. Telegram bot chats are not end-to-end
  encrypted.
- Whoever controls your Telegram account controls the agent. Turn on two-step verification.

## Develop

```sh
uv sync
uv run pytest -q
uv run ruff check .
```

The tests run offline on the example settings. Some need macOS and are skipped elsewhere. A few
others fail on Linux because they use macOS programs such as `plutil`; see
[docs/SETUP.md](docs/SETUP.md#1-run-the-tests).

| Path | What |
|---|---|
| `src/agent_harbor/personal.py` | reads your settings file |
| `src/agent_harbor/coordinator/`, `gateway/` | the coordinator and its Telegram side |
| `src/agent_harbor/worker/` | the worker that runs Claude Code sessions |
| `src/agent_harbor/engine/`, `awareness/` | scheduled jobs, mail sorting, memory, trackers, attention rules |
| `src/agent_harbor/browser/`, `files/`, `transcribe/` | browser, file library, local transcription |
| `src/agent_harbor/db/` | SQLite schema and migrations |
| `gateway/` | SSH shell, Git hooks and merge check for the separate Git account |
| `tools/`, `skills/` | the tools the agents can use |
| `backup/`, `ops/`, `launchd/`, `scripts/` | backups, watchdog, background jobs, installers |

Comments mention task numbers, "the design notes" and files such as OPERATIONS or CLAUDE.md. Those
are my private planning documents and are not in this copy. `selfheal` is a separate watchdog script
of mine that is also not included; without it, that part stays quiet. I left out some tests because
they were built on my own data, so a few features (duplicate clean-up, quiet alerts, card replies,
the family folder) have less test coverage here than in my copy. The names, addresses and events in
the remaining tests are made up.

## License

[MIT](LICENSE).

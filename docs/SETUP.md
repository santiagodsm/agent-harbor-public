# Set up Agent Harbor

Do the stages in order and stop where you like. Stages 2 to 5 need macOS.

This guide was written for the public copy. Stage 1, the settings file and the fill-in script were
run from a clean clone on Linux. Stages 2 to 5 follow the scripts I use on my own Macs, but this
exact guide has not yet been run from start to finish on a new Mac. Expect to fix small things.

## What you need

- For stage 1: any Mac or Linux computer with Git and [uv](https://docs.astral.sh/uv/).
- A Mac with Apple silicon that can stay on, called "the mini" here, with your user logged in.
- [Claude Code](https://code.claude.com/docs/en/overview) and an account that can use it. Each agent
  session costs usage.
- A Telegram account with two-step verification.
- [Tailscale](https://tailscale.com) on the Macs and your phone.
- An external drive named `HomeData`, for projects and the file library.
- Optional: a second Mac.

## 1. Run the tests

```sh
git clone <the address of this repository> ~/src/agent-harbor
cd ~/src/agent-harbor
uv sync
uv run pytest -q
```

Nothing personal is needed; the tests use the example settings. They need `zsh`, `git` and
`sqlite3`. On Linux, about ten tests that call macOS programs fail and about 390 are skipped. That
is expected.

## 2. Chat with an agent on one Mac

### 2.1 Create the bot

1. In Telegram, write to `@BotFather`, send `/newbot` and keep the token it gives you.
2. Still in `@BotFather`, open your bot's settings and turn on topics (threaded mode) for private
   chats.
3. Get your numeric user ID, for example from `@userinfobot`.

### 2.2 Install Python and Claude Code

In **System Settings > General > Sharing**, turn on Remote Login for your user. The installer needs
the host keys that this creates.

The installer looks for these exact versions, because macOS privacy permissions belong to one exact
program file.

```sh
brew install uv ffmpeg age
uv python install 3.12.12
curl -fsSL https://claude.ai/install.sh | bash -s 2.1.311
~/.local/bin/claude          # sign in once, then quit
```

To use another Claude Code version, change `PINNED_CLAUDE_VERSION` in `src/agent_harbor/config.py`
and commit it to your copy.

In **System Settings > Privacy & Security > Full Disk Access**, add these two files (press
Cmd+Shift+G in the file window to type a path):

- `~/.local/share/uv/python/cpython-3.12.12-macos-aarch64-none/bin/python3.12`
- `~/.local/share/claude/versions/2.1.311`

Without this, macOS shows a permission window that nobody sees, and the agent hangs.

### 2.3 Fill in your settings

```sh
mkdir -p -m 700 ~/agent-harbor ~/agent-harbor/config
cd ~/src/agent-harbor
cp src/agent_harbor/harbor.example.toml ~/agent-harbor/config/harbor.toml
chmod 600 ~/agent-harbor/config/harbor.toml
open -e ~/agent-harbor/config/harbor.toml
uv run python scripts/configure.py --check
```

`--check` names each value that is still an example. Where to find the less obvious ones:

| Setting | Command |
|---|---|
| `mac_mini.user` | `whoami` |
| `mac_mini.lan_host` | `scutil --get LocalHostName`, then add `.local` |
| `mac_mini.lan_subnets` | your router's network, for example `192.168.1.0/24` |
| `mac_mini.tailscale_ip` | `tailscale ip -4` |
| `mac_mini.tailnet_host` | `tailscale status --json`, the `DNSName` under `Self`, without the last dot |
| `mac_mini.volume_uuid` | `diskutil info /Volumes/HomeData`, the line `Volume UUID` |

With one Mac, set `macbook.user` to the same user as the mini. Without a GitHub mirror, set
`github.user` to any name of yours.

### 2.4 Add the secrets

```sh
umask 077
cat > ~/agent-harbor/config/secrets.env <<EOF
TELEGRAM_BOT_TOKEN=paste-the-bot-token
BACKUP_PASSPHRASE=$(openssl rand -hex 24)
EOF
open -e ~/agent-harbor/config/secrets.env
```

Paste the bot token in the file and save it as plain text. Save the backup passphrase in your
password manager: without it a backup cannot be opened.

### 2.5 Install

The installer takes one exact commit of `main` from a Git repository. For now that is your clone.

```sh
cd ~/src/agent-harbor
export AH_SOURCE=$PWD
export AH_EXPECT_USER=$(whoami)
zsh scripts/install-mini.sh $(git rev-parse main) --no-launchd
```

This copies the app, fills in your settings, builds the Python environment and makes a token for
each worker. Copy the mini worker's token to your Keychain:

```sh
T=$(sed -n 's/^COORDINATOR_API_TOKEN_MINI_WORKER=//p' ~/agent-harbor/config/secrets.env)
print -r -- "add-generic-password -U -a $USER -s agent-harbor-worker-token -T /usr/bin/security -w $T" | security -i
unset T
```

Then start the coordinator and the worker:

```sh
mkdir -p ~/agent-workspaces
zsh scripts/install-mini.sh $(git rev-parse main) --agents coordinator,worker
```

Every step prints PASS or FAIL and stops at the first FAIL. Open your bot in Telegram, press Start
and send `/status`. Then send "hello".

To stop everything: `zsh scripts/install-mini.sh --rollback`. Your data stays.

### 2.6 Turn off what you do not need

The coordinator creates `~/agent-harbor/config/awareness.json` at its first start, with the newest
features set to `false`. **Keep the keys that are there and add yours**: `false` means off, and a
missing key means on for most features. For example, add `"school": false`, `"family_folder": false`,
`"travel": false` and `"subscriptions": false`. Mail sorting, texts and the browser start on.

All keys are in `src/agent_harbor/awareness/switches.py`. Set `family_folder` to `false`: it is a
bridge to a second assistant through a shared Google Drive folder, with example names in the code
(`family_folder*.py`). Keep it only if you want to adapt it. If you do not use `school`, also delete
the `[school]` section and the children in `harbor.toml`.

## 3. Apple apps and other services

In a new Terminal window, first repeat the two `export` lines from 2.5.

**Mail, calendar, reminders, contacts.** Sit at the mini, or use Screen Sharing, because macOS will
ask for permissions. You need the Xcode command line tools (`xcode-select --install`).

```sh
S=~/agent-harbor/app/scripts/install-harbor-mac.sh
zsh $S build ~/agent-harbor/app
zsh $S setup-open 30
zsh $S swap
H=~/agent-harbor/libexec/harbor-mac
$H setup calendars
$H setup reminders
$H setup mail
$H setup contacts
$H setup messages      # only if the agent should send texts
$H setup smtp          # an app-specific password from account.apple.com
zsh $S setup-close
$H status
```

Copy `config/harbor-mac-targets.template.json` to `~/agent-harbor/config/harbor-mac-targets.json`
(`chmod 600`) and put in the names of your own calendars and lists. Until then every calendar and
reminder write is refused. Each rebuild of the helper needs the permissions again, unless you first
create a signing identity with `scripts/harbor-mac-signing.sh`.

Mail reading stays off until you list the accounts it may use. An account ID is the folder name
under `~/Library/Mail/V10/`. Then create the watcher:

```sh
cat > ~/agent-harbor/config/mail-allowlist.json <<EOF
{"enabled": true, "accounts": ["ACCOUNT-ID"], "owner_addresses": ["you@example.com"]}
EOF
chmod 600 ~/agent-harbor/config/mail-allowlist.json
cd ~/agent-harbor/app
~/agent-harbor/venv/bin/python -m agent_harbor.engine.email_admin create-watcher --account ACCOUNT-ID
```

**Files and transcription.** Add them when you install:

```sh
zsh scripts/install-mini.sh $(git rev-parse main) --agents files,transcribe --fetch-transcribe-model
```

The speech model is about 1.6 GB. Files marked as sensitive (identity, health, taxes) wait in the
inbox until there is an encryption key. Make one with `age-keygen`, put the public line (`age1...`)
in `~/agent-harbor/config/files-age-recipients.txt`, and store the private line in the login
Keychain as `agent-harbor-files-age-identity`. Keep a copy in your password manager.

**A separate lane for chat**, so a long task does not block a conversation: `--agents
coordinator,worker,chat`.

**Backups and the permission watcher.** `--agents backup,tcc-watch --run-backup`.

## 4. The Git gateway

This lets agents change code through a review. Skip it if you only want an assistant.

1. In **System Settings > Users & Groups**, create a standard user named `harbor`. In **General >
   Sharing**, allow Remote Login for `harbor` too.
2. Make a copy of the code with your settings filled in, in a folder that `harbor` can read:

   ```sh
   cd ~/src/agent-harbor
   uv run python scripts/configure.py --out /Users/Shared/agent-harbor-setup
   chmod -R go+rX /Users/Shared/agent-harbor-setup
   sudo -u harbor -H /bin/zsh /Users/Shared/agent-harbor-setup/scripts/bootstrap-harbor.sh
   zsh scripts/bootstrap-worker.sh
   ```

   The last two commands print keys and the next steps: a deploy key for each GitHub mirror, and the
   line for the worker that goes in `/Users/harbor/.ssh/authorized_keys`.
3. Let the coordinator ask for merges:

   ```sh
   sudo -u harbor -H /usr/bin/python3 /Users/Shared/agent-harbor-setup/scripts/harbor-authorized-keys.py \
     --coordinator-merge-key "$(awk '{print $1" "$2}' ~/agent-harbor/config/coordinator-merge.pub)"
   ```

4. Seed the main branch once, as `harbor`, from your clone. Repeat for `agent-harbor-sandbox` with
   any small repository:

   ```sh
   git clone --bare ~/src/agent-harbor /Users/Shared/agent-harbor-seed.git
   chmod -R go+rX /Users/Shared/agent-harbor-seed.git
   sudo -u harbor -H git -c safe.directory='*' --git-dir=/Users/harbor/repos/agent-harbor.git \
     fetch /Users/Shared/agent-harbor-seed.git main:main
   ```

5. Delete `/Users/Shared/agent-harbor-setup` and the seed copy. The first one holds your settings.
6. As your user, run `ssh -i ~/.ssh/agent-harbor-worker harbor@localhost` once and accept the host
   key. The worker cannot answer that question by itself.
7. From now on, run the installer without `AH_SOURCE`: it takes `main` from the gateway. Add
   `--enable-dev` to let the mini's worker write and review code. A review must come from a different
   worker, so you need a second Mac, or you approve each merge yourself.

Do not give your user passwordless `sudo` to `harbor`. The installer refuses to turn coding on while
that works, because an agent could then skip the review.

## 5. A second Mac

On the MacBook:

1. Repeat 2.2. Copy your `harbor.toml` to `~/agent-system/config/harbor.toml`.
2. Run `zsh scripts/bootstrap-worker.sh`, and add the key it prints to `harbor` on the mini.
   If the Mac's name does not contain "MacBook", put `AH_WORKER=macbook-worker` before the command.
   Then connect once with `ssh -i ~/.ssh/agent-harbor-worker` to `harbor@` the mini's `.local` name
   and to `harbor@` its Tailscale IP, and accept the host keys.
3. Put the value of `COORDINATOR_API_TOKEN_MACBOOK_WORKER` from the mini in the MacBook's Keychain
   with the command from 2.5.
4. Install and start the worker:

   ```sh
   cd ~/src/agent-harbor
   uv run python scripts/configure.py --out ~/agent-system/src
   uv venv --python 3.12.12 ~/agent-system/worker-venv
   uv pip install --python ~/agent-system/worker-venv/bin/python ~/agent-system/src
   PLIST=~/Library/LaunchAgents/com.agentharbor.worker.plist
   ~/agent-system/worker-venv/bin/agent-harbor worker-plist --home "$HOME" \
     --coordinator-url "http://<the mini's Tailscale IP>:8740" --agent-name inky \
     --template ~/agent-system/src/launchd/com.agentharbor.worker.plist > "$PLIST"
   plutil -lint "$PLIST"
   launchctl bootstrap gui/$(id -u) "$PLIST"
   ```

`/status` in Telegram should now list both workers.

## When something fails

- Logs are in `~/agent-harbor/logs` on the mini and `~/agent-system/logs` on the MacBook.
- "no settings file" or "still has example values": fix `harbor.toml` (2.3).
- A task that hangs on the first use of a folder or app is nearly always a hidden macOS permission
  window. Look at the mini's screen.
- "refuses any other version": Claude Code updated itself. Install the pinned version again.

---
name: muse-cli
description: Manage a personal muse.ai agent from the terminal (send messages, read chats, watch live events, feed/goals/ideas/sessions). Use when asked to message, check, or automate someone's Muse personal AI, work with muse.ai chats/threads/feed/goals outside the browser, or when the muse-cli tool itself needs installing or auth setup.
---

# muse-cli: drive a muse.ai personal agent from the terminal

Assume a bare machine: only this skill is present. No repo clone, no
dependencies, no auth. Work top to bottom; stop at the first step that
fails and report it.

The `muse-cli` package (on PyPI) talks to the muse.ai personal gateway
directly. No browser needed after the one-time cookie export. Every command
prints JSON except the interactive ones: `muse-cli` with no arguments (the
full-screen app on a terminal, else the plain chat), `muse-cli tui` and
`muse-cli chat`. They are for humans. Agents should never run them.

## 1. Install

```bash
curl -fsSL https://raw.githubusercontent.com/nikships/muse-cli/main/install.sh | MUSE_CLI_NO_LAUNCH=1 bash
```

On Windows, in PowerShell:

```powershell
$env:MUSE_CLI_NO_LAUNCH = '1'; irm https://raw.githubusercontent.com/nikships/muse-cli/main/install.ps1 | iex
```

This installs uv if it is missing, the CLI from PyPI with
`uv tool install muse-cli` (its own isolated environment, with a Python uv
provides), this skill (to `~/.agents/skills/muse-cli`), and Bun for the
full-screen app. `MUSE_CLI_NO_LAUNCH=1` keeps the installer from opening the
interactive app; add `MUSE_CLI_NO_BUN=1` to skip Bun. Each step prints a
`uv:`, `muse-cli:`, `skill:` or `bun:` line; `install failed: ...` names the
step that broke. A shell opened before the install may not have the new
command on PATH yet: use the path the installer printed, or open a new
terminal. CLI
only? `uv tool install muse-cli`, `pipx install muse-cli`, or
`pip install muse-cli` all work. The command is `muse-cli` (`muse` clashes
with Muse Code, don't use it). Verify before continuing:

```bash
command -v muse-cli
muse-cli --help >/dev/null && echo cli-ok   # proves the install + deps resolve
```

## 2. Auth

The CLI stores the user's muse.ai browser login at
`~/.config/muse-cli/cookies.txt` (mode 0600). Access and gateway tokens are
cached for 15 minutes in `tokens.json` (mode 0600) and refetched when refused. When a later command fails
with `auth error`, the cookies expired: repeat this step.

Easiest on any system: if the user uses Firefox, ask them to log in at
https://muse.ai/ there and confirm, then run `muse-cli auth export` (no
prompt, no Node.js; Firefox may stay open). Success ends with
`(from firefox (<profile>))`. Force it with `--browser firefox`. Plain
`auth export` already tries Firefox, after Chromium browsers on macOS.

### 2a. macOS: read the browser directly (try this first)

Needs no Node.js and no debugging port. The user must be logged in at
https://muse.ai/ in Chrome, Brave, Arc, Edge or Chromium (any profile; the
browser can be closed). Ask them to confirm, then:

```bash
muse-cli auth export
test -s ~/.config/muse-cli/cookies.txt && echo auth-ok
muse-cli status
```

The first run makes macOS show a dialog asking whether `security` may use the
browser's "Safe Storage" key. Tell the user to click **Allow** (or **Always
Allow**) and wait for them; do not retry in a loop while the dialog is open.
Success is `saved N muse.ai cookies to ... (from chrome (Default))`. The
cookie values are never printed; do not print the cookies file either.

- `no muse.ai login (hatch_sess) in ...`: they are not logged in in any
  supported browser. Ask them to log in at https://muse.ai/ and rerun. The
  cookies file on disk was kept.
- `could not read '... Safe Storage' from the keychain`: they denied the
  dialog or it timed out. Rerun and have them click Allow.
- To target one browser: `muse-cli auth export --browser brave` (also
  `chrome`, `arc`, `edge`, `chromium`). Safari is not supported; use 2d.
- Expired cookies are ignored. Empty or expired `hatch_sess` cookies never
  replace a saved login. Unreadable profiles are skipped if another works.
- Only cookies valid for `muse.ai` are exported, not subdomain-only cookies.
- `cookie database changed while reading ...`: close that browser and rerun
  once. The command retries a changing database at most three times.
- On Linux or Windows without a Firefox login, or if the Mac route is not
  possible, use 2b.

### 2b. Other systems: cookie reader (agent-browser)

```bash
command -v node >/dev/null && node --version
command -v npm >/dev/null && npm --version
command -v agent-browser >/dev/null && agent-browser --version
```

If `agent-browser` is missing and `npm` works:

```bash
npm i -g agent-browser
agent-browser --version   # must print a version
command -v agent-browser  # must print a path
```

`EACCES` from `npm i -g` means npm cannot write its global bin directory.
Stop and tell the user. They fix it with an npm prefix they own
(https://docs.npmjs.com/resolving-eacces-permissions-errors-when-installing-packages-globally)
or by installing with the same rights they use for other global npm tools.
Do not sudo unless they tell you to.

If `node` or `npm` is missing, stop. Tell them to install Node.js LTS from
https://nodejs.org, open a new terminal, and come back. Offer 2d if they
would rather not install Node.

### 2c. Other systems: Chrome, then export

Chrome hides its cookies until remote debugging is on. Walk the user through
this in the Google Chrome window they already use for muse.ai. Needs Chrome
144 or newer. Wait until they confirm, and do not run `auth export` before:

1. Address bar: `chrome://inspect/#remote-debugging`
2. Turn on remote debugging ("Allow remote debugging for this browser instance").
3. Open https://muse.ai/ and log in. Leave that tab in front. The export
   reads the active tab.

Then:

```bash
muse-cli auth export --browser agent-browser
test -s ~/.config/muse-cli/cookies.txt && echo auth-ok
```

If Chrome shows an Allow prompt, they click Allow. If the command failed
before that click, run it once more.

Success is a line like `saved N muse.ai cookies to ~/.config/muse-cli/cookies.txt`.

If it fails, the CLI prints the next step. Map it like this, and do not retry
in a loop:

- "No running Chrome" or "remote-debugging-port": the switch in step 2 is
  off, or they are in a different Chrome. Send them back to the steps above.
  Do not tell them to launch Chrome with `--remote-debugging-port`. That
  opens another profile, and it does not have their muse.ai login.
- "no muse.ai tab": Chrome connected. They still need https://muse.ai/ open
  and in front in that same window.
- "no hatch_sess" / "do not include a valid hatch_sess": the tab is open but
  the login is missing, empty or expired. The cookies file on disk was kept.
- "daemon already running": `agent-browser close`, then `muse-cli auth export --browser agent-browser` once.
- `agent-browser` not found: back to 2b.

### 2d. Copy cookies by hand

Use this when Node is unavailable, the browser is Safari, or the user does not want remote debugging on.

1. They are logged in at https://muse.ai/ in Chrome.
2. DevTools (F12) → Application → Cookies → `https://muse.ai`.
3. Write one line to `~/.config/muse-cli/cookies.txt`. `hatch_sess` is required.
   Separate cookies with `; `:

```
hatch_sess=VALUE; other_name=other_value
```

A Netscape jar (only `muse.ai` rows are read) or `{"hatch_sess": "..."}` JSON also works.

4. `chmod 600 ~/.config/muse-cli/cookies.txt`
5. `test -s ~/.config/muse-cli/cookies.txt && echo auth-ok`, then `muse-cli status`.
   Stop if status fails and report the error text.

## 3. Verify end to end

```bash
muse-cli status    # VM id, chat count, unread, identity: install + auth proven
```

## Several accounts

One install can hold several muse.ai accounts. The original login is the
`default` account; added accounts keep their own cookies/tokens/chat state
under `~/.config/muse-cli/accounts/<id>/`, registered in `accounts.json`.
Never print cookie values from any of them.

```bash
muse-cli accounts list                       # ids, labels, sign-in status, vm ids
muse-cli auth profiles                       # browser profiles holding a muse.ai login
muse-cli accounts sync-chrome                   # MAIN path: auto-import every Chrome profile's muse.ai login as an account (--dry-run previews, writes nothing)
muse-cli accounts add work --browser dedicated  # manual fallback: opens a browser window on work's own profile; user signs in there (waits up to 10 min)
muse-cli accounts add work --profile <p>     # or save that profile's login as account "work"
muse-cli accounts login work --browser dedicated  # re-sign-in in the account's dedicated profile
muse-cli accounts login work --browser default    # fallback: opens muse.ai in the default browser, waits for login to appear/change
muse-cli accounts login work --profile <p>   # refresh one account's login from a profile
muse-cli accounts check                      # probe every account (exit 1 if any is signed out; stderr warns on cookies expiring <7 days)
muse-cli accounts refresh work               # re-read login from work's dedicated browser profile, no window opens
muse-cli accounts auto-approve work safe     # opt-in per account: off | safe (read-only cards) | all (except money/delete/send/credentials/destructive, which always ask) | default (inherit global)
muse-cli accounts auto-approve --all all     # every account + global default at once (explicit only)
muse-cli accounts auto-approve --global all  # global default unset/newly imported accounts inherit (off until set; explicit per-account off is never overridden). Account rows show auto_approve (effective), auto_approve_set (null = unset), auto_approve_source, auto_approve_default
muse-cli doctor [--account work] [--no-probe] # JSON diagnosis + problems[] (exit 1 on missing cookies/signed_out; selected/sole account gets usage + usage_diagnostic, warning problem usage_unavailable on quota failure, --no-probe never fetches usage)
muse-cli accounts usage [--force-rediscover] # plan usage/quota per account (exit 1 if any row errors; quota-unknown rows keep the plan in usage with error_code=quota_unknown, failure rows carry error_stage/error_status/diagnostics with cookie names only)
muse-cli accounts use work                   # make it the default account
muse-cli --account work status               # any command on one account
MUSE_CLI_ACCOUNT=work muse-cli threads       # same, via the environment
muse-cli status --all                        # every account's status, in parallel
muse-cli accounts import --label work < cookies.json  # one account's cookies JSON via stdin (--overwrite to replace)
muse-cli accounts import-connector           # import from muse-ai-connector (~/.muse-bridge)
muse-cli accounts rename work "Work Muse"
muse-cli accounts remove work --purge        # any account incl. default (not the last one); --purge deletes its files
```

Auto-import is the main path: the user signs each account in once in its
own Chrome (Chromium/Brave/Edge/Arc, macOS) or Firefox profile, and the
app detects every profile's muse.ai login on first connect and imports
it in the background (`accounts_updated` event), deduping profiles that
hold the same account by vm_id (newest cookie wins), refreshing known
accounts' cookies, and never deleting anything. Expired/unreadable
profiles are reported in the summary's `skipped` with reasons; cookie
values are never printed. `MUSE_CLI_AUTO_IMPORT=0` disables the startup
scan; `accounts sync-chrome [--dry-run]` runs it on demand and prints
`{imported, updated, skipped}` JSON.
`--browser dedicated` needs no pre-existing browser profile and scans
none: it opens a fresh Chrome/Chromium window (install Google Chrome if
missing) with a profile kept at `accounts/<id>/browser-profile`, waits up
to 10 minutes for the user to sign in at muse.ai in that window, then
exports the cookies over the DevTools protocol. Prefer it when adding an
account interactively; it cannot read another account's profile by mistake.
If the dedicated window will not open, `--browser default` opens
https://muse.ai/ in the user's default browser and polls for the login
to appear or change (an unchanged other-account login is not exported;
the duplicate-VM check still applies). `muse-cli --version` prints the
install path too, to tell a checkout from a stale install.
Health is persisted connector-style: an auth refusal (401/403) marks the
account `signed_out`, a network/gateway failure marks it `unknown` (never a
false sign-out), and `last_checked_at`/`cookie_expires_at` ride along in
account rows. `doctor` is the first stop when an account misbehaves.
Adding an account verifies the exported login's VM against the accounts
already registered: exporting the same muse.ai account twice is refused and
the target account's old login is restored. Each account is a distinct
personal agent (own memory, files, goals, mail); never route a message to a
different account than the user named. In the full-screen app every account
stays connected: `Ctrl+1`…`Ctrl+9`, `/account <name>`, or the Accounts
section of the chat list switches focus, and badges show background unread,
approvals and thinking per account.

## MCP server (manage every account from a coding agent)

`muse mcp` serves the Model Context Protocol over stdio so another
coding agent manages all accounts instead of the user relaying messages:
`muse_status`, `muse_accounts`, `muse_sync_chrome`, `muse_chats`,
`muse_history`, `muse_send` (optional `wait_reply_seconds`),
`muse_wait_reply`, `muse_new_chat`, `muse_approvals`,
`muse_approval_decide`, `muse_usage`, `muse_board`,
`muse_task_update`. Account args take id or label;
chat args take a session_id, title, or "main". Wire it up with
`claude mcp add muse -- muse mcp` (Claude Code) or the equivalent
`mcpServers` JSON / Codex `[mcp_servers.muse]` config; `muse mcp
--demo` serves fake accounts for a smoke test. It acts as the user in
every account — only connect trusted agents, keep auto-approve at
`safe`, and never approve money/delete/send/credential cards without
the user's explicit say-so. Full guide: `docs/MCP.md` in the repo.

## Orchestrator (one account directs the others)

`muse orchestrate` coordinates several accounts toward one goal: one
account decides, workers do the work, a local watchdog relays. The
board (`~/.config/muse-cli/orchestrator.json`) is the source of truth —
each task is pinned to one worker account + one side-chat session, and
snapshots/`muse_board` show open tasks only, so finished work is never
re-nudged. Never guess task state from transcripts; read the board.

```bash
muse orchestrate goal add --title T --objective O [--criteria C] \
  [--orchestrator ACCOUNT] [--max-nudges N] [--max-rounds N] \
  [--max-minutes N] [--quota PERCENT]   # ACCOUNT validated vs registry
muse orchestrate goal list [--status S] # + open/done task counts
muse orchestrate goal show ID           # goal + all its tasks
muse orchestrate goal pause ID          # resume: goal resume ID
muse orchestrate task add --goal ID --account ID --title T --new-chat
muse orchestrate task add --goal ID --account ID --title T --session SID
muse orchestrate task list [--goal ID] [--open]
muse orchestrate task close ID --evidence E [--failed]  # evidence required
muse orchestrate status                 # board summary, connects to nothing
muse orchestrate pause                  # global kill switch; resume undoes it
muse orchestrate run [--dry-run] [--once] [--interval S] [--idle-minutes N]
```

Gotchas: `task add` with neither `--session` nor `--new-chat` is an
error — there is no main-chat default, by design. Closing a task
without `--evidence` is refused everywhere (CLI, MCP
`muse_task_update`, orchestrator decisions). `run` is a local watchdog:
this machine must stay on and awake or coordination pauses (the board
is saved; rerunning resumes). Money/delete/send/credential approvals
are never auto-decided — they land in the board inbox for the user.
Budget limits (`max_nudges`/`max_rounds`/`max_minutes`/`quota_percent`)
stop a goal as `budget_limited` instead of spending silently. Via MCP,
use `muse_board` (open tasks only unless `include_done`) and
`muse_task_update {task_id, status?, evidence?, note?}`. Full guide:
`docs/ORCHESTRATOR.md` in the repo.

## Everyday commands

```bash
muse-cli threads                                        # main chat + side chats (session_ids)
muse-cli history --limit 5                              # recent main-chat messages
muse-cli history --thread <session-id> --limit 5        # one side chat
muse-cli search "query" --limit 10                      # search messages across chats (--thread for one)
muse-cli send "message" --wait 120                      # send + wait for the reply
muse-cli send "message" --thread <session-id> --wait 0  # fire and forget to a side chat
muse-cli watch --timeout 60                             # tail live agent events
muse-cli watch --thread <session-id>                    # tail one side chat
muse-cli files --limit 20                               # images/videos the agent produced
muse-cli download <seq|message-id|sandbox://...> -o DIR # save them locally
muse export --chat <session-id|main>                # whole conversation -> Markdown (attachments in sibling folder)
muse --account work export --out notes.json --dir DIR  # JSON; --format md|json|html, --no-attachments skips files
muse-cli history --limit 3 --download DIR               # save files from these messages
muse-cli send "make an image of X" --wait 300 --download DIR
muse-cli activity --limit 20                            # recent agent activity log
muse-cli feed --limit 5                                 # also: feed-status, feed-prompt
muse-cli goals                                          # one goal: muse-cli goal <id>; actions: goal-actions <id>
muse-cli ideas                                          # one idea: muse-cli idea <id>
muse-cli unread
muse-cli seen <thread-id>
muse-cli tasks                                          # scheduled tasks (id, enabled, pausable, schedule, next_run)
muse-cli task-runs --job <task-id> --limit 5            # what recent runs did
muse-cli connectors --connected                         # integrations (--search Q, or one: connector <id>)
muse-cli connector-webhooks <id>                        # webhook sources (--account <account-id>)
muse-cli spaces                                         # list your Muse Spaces
muse-cli space-side-chat <slug-or-id>                   # show the side chat linked to a Space
muse-cli space-share <slug>                             # share status (--settings, --review)
muse-cli space-export <slug> -o DIR/                    # download a Space as standalone HTML (trailing / creates dir)
muse-cli space-template tables <slug>                   # inspect template tables (110 s default timeout)
muse-cli space-template card <link>                     # preview a template gallery card
muse-cli voices --search calm --limit 5                 # voice catalog; --gender F|M|N --accent --tone
muse-cli voice                                          # current voice
muse-cli email                                          # Muse Mail mailbox + threads
muse-cli email-thread <thread-id>                       # also: email-message <id>
muse-cli email-attachment <message-id> <index> -o DIR
muse-cli peers                                          # Trusted Network status / connected agents
muse-cli peers-suggestions [--search Q]                 # also: peers-inbox, peers-invite-link <id>
muse-cli nodes                                          # paired devices
muse-cli travelers                                      # saved traveler profiles
muse-cli avatar                                         # avatar assets (--videos for avatar videos)
muse-cli export-data -o DIR                             # full data export ZIP (can be hundreds of MB)
```

Management (visible side effects, confirm with the user first when destructive):

```bash
muse-cli feed-react <unit-id> love
muse-cli idea-exec <idea-id>                      # the agent acts on the idea (real work)
muse-cli task-run <task-id>                       # runs a scheduled task now (real work)
muse-cli task-pause <task-id>                     # pause a recurring task; task-resume <id>, task-delete <id>
muse-cli delete-turn <message-id> [--thread ID]   # delete a conversation turn
muse-cli delete-message <message-id> [--thread ID]# delete one message (when enabled on the VM)
muse-cli connector-reconnect <id> [--account ID]  # get an OAuth reconnect URL
muse-cli space-rename <slug> "new name"
muse-cli space-side-chat <slug-or-id> --set <id>  # link a side chat (--clear to unlink)
muse-cli space-template publish <slug>            # publish a Space template; withdraw <slug> to unpublish
muse-cli peers-accept <delivery-id>               # also: peers-connect <id>, peers-confirm <id>
muse-cli node-rename <node-id> "name"
muse-cli session-start --title "x"                # new side chat
muse-cli session-rename <id> "title"              # also: pin, unpin, archive, unarchive, delete
muse-cli wake
```

## Escape hatch

`muse-cli raw <method> --body '{...}' [--param k=v] [--query k=v] [-o FILE]`
calls any of the 457 gateway methods in `routes.json`. Prefer the named
commands above; use raw only for methods with no wrapper.

## Gotchas

- Muse can pause a requested action for human approval. Direct the user to
  the Muse app or the full-screen terminal picker (`F2` to reopen). Review
  the details and scope before choosing; changed requests require a new
  selection, and expired requests cannot be answered. A card with no
  choices is not actionable.
- `Ctrl+T` (or clicking **Call Muse**) calls Muse over ICE-TCP and `Ctrl+T`
  again hangs up. Starting needs the chat
  view open with no overlay; hanging up works anywhere. Run
  `MUSE_CLI_VOICE_COSMOS=0 muse-cli tui` to check the audio path with local
  loopback. Both modes need the `voice` extra on Python 3.11+: the one-line
  installers include it, and otherwise the first call installs it before
  connecting (`pip install 'muse-cli[voice]'` by hand).
  macOS uses the default microphone and speaker with built-in echo
  cancellation (allow microphone access for the terminal); Windows takes the
  same path but is untested. Cosmos uses temporary echo-cancel devices on
  compatible Linux setups and
  falls back to the regular devices when unavailable. Check
  `~/.config/muse-cli/tui.log` for echo-cancellation setup errors.
- `send` returns `{"sent": true, "reply": {...}}`, polling history until the
  reply lands (up to `--wait`). If `reply` is missing, the agent was slower
  than the wait: the message still landed, confirm with `history`. The reply
  is matched as a genuine answer, not background chatter.
- `send --wait 0` is fire-and-forget (no polling).
- `send --download DIR` keeps waiting after the reply until the thread has been
  quiet for 15 s (so it always takes at least that long), because generated
  images and videos arrive as separate messages after the text. The wait stops
  at `--wait`; if that comes first the result has a `download_note` and files
  may be missing.
- `idea-exec --thread` may be ignored by the server; the run can land in the
  main chat.
- Muse Mail, the Trusted Network (`peers`), Space templates, and single-message
  deletion are enabled per account/VM. `email` failing with
  `email_not_enabled` or `email_upstream_rejected` (`emailMailboxNotFound`,
  exit 3) means the account has no Muse Mail, not a broken install. `peers`
  prints `availability: "disabled"` and a note when the Trusted Network is off.
- `delete-turn` deletes a whole turn and works on current VMs;
  `delete-message` deletes one message when enabled (otherwise exits 3 with
  `chat.delete_message is disabled`).
- `connector-reconnect` on a multi-account connector (such as `github` or
  `gmail`) requires `--account <account-id>` (get ids from `connector <id>`).
- `space-side-chat` accepts either a Space UUID or its slug from `spaces`.
  `space-template tables` defaults to the server's 110 s timeout.
- `export-data` writes the user's entire agent data (workspace, chats) to
  disk. It takes about 20 s for a few hundred MB. Run it only when asked, and
  keep the ZIP private.
- Running `muse-cli` with no command opens the full-screen app (or the plain
  chat without Bun) and blocks on the terminal. From an agent, always pass an explicit command such as `status` or
  `send`.
- In `muse-cli tui`, users press `Ctrl+G` (or click the 🎙 in the message box)
  to dictate, and the same again to stop or cancel. Microphone audio is sent
  to Voyager for transcription and the final text is inserted for editing.
  On macOS and Windows it opens the microphone through PortAudio from the
  `voice` extra, installed on first use, and macOS needs microphone access for
  the terminal. Linux uses `arecord` (alsa-utils), or PortAudio without it.
  Dictation errors appear in the TUI.
- `history` without `--thread` reads the main chat only.
- `export` writes the whole conversation (paginated, not just `--limit`
  messages) and prints `{path, dir, format, messages, attachments, bytes}`
  as JSON. Default file name is `muse-export-YYYYMMDD-HHMM-<chat title>.md`
  in `$MUSE_CLI_EXPORT_DIR`, else `~/Downloads`, else the cwd; existing
  files are never overwritten (`-2`, `-3`, ...). Attachments download into
  a sibling folder named after the file (caps: 100 files, 50 MB each,
  200 MB total; failures are noted in the export, not fatal) unless
  `--no-attachments`. Credential-shaped text (tokens, `password=...`,
  cookies) is redacted in the export.
- Agent media shows up as `sandbox://workspace/...` paths, often in a
  separate `delta.presentation` event after the text reply. `download` looks
  up a message id or seq in the last `--limit` messages (main chat unless
  `--thread`); existing files are skipped unless `-f`.
- The gateway API is unversioned. Whole classes of calls failing at once means
  the protocol drifted: see `docs/PROTOCOL.md` for the re-derivation notes,
  don't guess at crypto or framing.
- A WebSocket upgrade HTTP 502, 503, or 504 is retried automatically. It is
  not an expired login. In the full-screen app, press R to retry or L to read
  the browser login again if needed.
- Respect rate limits. Writes (send, react, execute, session ops) act as the
  user in their agent: announce them before running, never loop them.
- A stderr line `A new release of muse-cli is available` is an upgrade
  notice, not a failed command. Upgrade with `muse-cli update`, which also refreshes this skill
  (`muse-cli update --skill` refreshes only the skill). The check
  runs at most once a day, shows updates in the full-screen app too, and never
  changes the install by itself. `MUSE_NO_UPDATE_CHECK=1` silences it.

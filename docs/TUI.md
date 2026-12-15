# The full-screen app (`muse-cli tui`)

`muse-cli tui` (and bare `muse-cli` on an interactive terminal) opens a
full-screen app built on [OpenTUI](https://github.com/anomalyco/opentui).
`muse-cli chat` stays the plain, line-by-line chat for screen readers and
dumb terminals.

## Architecture

```
muse-cli tui  (Python launcher, muse_cli/tui.py)
   │  prepares the app in ~/.cache/muse-cli/tui/<hash>, then runs
   ▼
bun src/main.tsx  (OpenTUI + React, muse_cli/tui/)  ── owns the terminal
   │  spawns, talks JSON lines over pipes
   ▼
python -m muse_cli.bridge  (muse_cli/bridge.py)  ── owns the Gateway
```

- The TypeScript app owns the terminal. It never talks to muse.ai itself.
- The bridge is the only process with a `Gateway`. It runs one account
  runtime per registered muse.ai account (`accounts.py` registry), each on
  its own worker thread, so every account's WebSocket has exactly one
  consumer while accounts connect, poll and send in parallel. A supervisor
  routes each request by its `account_id` param (absent = the focused
  account) and tags every event with `account_id`. Every account keeps a
  live `chat.subscribe` for realtime working status; background accounts
  poll unread/approvals/idle history at a slower cadence, sends always
  poll fast, and `sessions.list` runs every 3 s for all accounts.
  One account signing out or going offline never blocks the others.
  Requests are handled concurrently (one thread per request line, responses
  matched by `id` and may arrive out of order): a minutes-long dedicated
  login or usage lookup never queues `account_add`, `account_remove`,
  `ping`, or another account's requests behind it. Ordering is preserved
  per account, because each account's requests still serialize on its
  runtime queue. `shutdown`/EOF answers immediately and exits after a
  short grace period even if a login is still waiting.
  Dictation and voice calls are global singletons (one microphone): starting
  one while another account owns audio is a `bad_request`, and stop routes
  to the owning account. Dictation
  starts the recorder on its worker and buffers audio while fetching a token
  and handshaking with Voyager. The bridge can stop and reap the recorder
  while that worker is waiting on the network.
- The bridge keeps its protocol on the original stdout file descriptor and
  points `sys.stdout` and fd 1 at stderr, so a stray `print()` from a CLI
  helper can never corrupt the protocol. The app writes the bridge's stderr
  to `~/.config/muse-cli/tui.log`.
- OpenTUI parses the transcript's Markdown natively. The app adds a language
  label and frame to fenced blocks through `renderBlock`; it leaves the
  Markdown source unchanged while a reply streams.
- The message box always shows a mic. `Ctrl+G` or a click on it starts
  dictation, and the same again stops recording and waits for the final
  transcript. It cancels during startup or while waiting for the final
  transcript; `Ctrl+G` does so even with an overlay open. The command palette
  offers **Dictate a message** and **Stop dictation**. The mic blinks red with
  `REC` while recording and shows a yellow `…` during startup and
  transcription. Microphone audio is sent to Voyager, partial text appears
  above the box, and the final text is inserted for editing. Failures appear
  as an error toast.
- Dictation opens the microphone the way a call does. Linux with `arecord`
  (alsa-utils) records through it; everything else opens the default input
  device through PortAudio at 48 kHz and resamples to 16 kHz. PortAudio comes
  with the `voice` extra, which the bridge installs on first use and reports
  as an `installing` dictation event meanwhile. macOS needs microphone access
  for the terminal; without it the card records zeros, which the bridge
  reports as a microphone error.
- Drag over text to select it; releasing the mouse copies it and toasts
  `Copied N chars` (`MUSE_CLI_COPY_ON_SELECT=0` turns auto-copy off).
  `Ctrl+Shift+C` (or `Cmd+C` where the terminal reports it) copies the
  selection again, and `Ctrl+Shift+Insert` copies it or, with nothing
  selected, opens a message picker (also `Ctrl+K` → **Copy a message…**);
  `Enter` or a click copies a whole message, Markdown source included.
  The app captures the mouse, so the outer terminal's own selection never
  sees a plain drag: hold `Shift` while dragging to select with the
  terminal instead (WezTerm's default mouse-reporting bypass). Copying
  writes every clipboard that can take it — the host clipboard on a local
  session (plus `pbcopy` on macOS) and OSC 52 to the terminal — so it
  still lands when a multiplexer such as herdr or tmux drops OSC 52
  (tmux: `set -g allow-passthrough on`). Over SSH only OSC 52 is used,
  since the host clipboard would be the remote machine's. OSC 52 is never
  acknowledged, so that path alone cannot confirm the clipboard changed.
- `Ctrl+T`, or a click on **Call Muse** in the status bar, calls Muse over
  ICE-TCP. Press it again (or click **Hang up**) to cancel or hang up, even with
  an overlay open. Starting needs the chat view open with no overlay. The status bar shows
  the call's state. Run
  `MUSE_CLI_VOICE_COSMOS=0 muse-cli tui` for local microphone loopback through
  WebRTC. Audio calls need the `voice` extra on Python 3.11+. The one-line
  installers include it; otherwise the first call installs it (`extras.py`,
  with pip or uv, pinned to the running version) and reports the `installing`
  state meanwhile. `pip install 'muse-cli[voice]'` does the same by hand.
  On macOS, calls open the default microphone and speaker through PortAudio and
  cancel echo in-process, so laptop speakers work; allow microphone access for
  your terminal. Windows takes the same path but is untested. On Linux, Cosmos
  uses temporary PulseAudio echo-cancel devices when `arecord`,
  `aplay`, and `pactl` support that route. An explicit `ALSA_CONFIG_PATH` selects
  its own route. If echo cancellation cannot start, the call uses the regular
  devices and logs the setup error to `~/.config/muse-cli/tui.log`. Linux
  without `arecord` and `aplay` uses PortAudio (`libportaudio2`).
- The status line in the footer row directly under the composer tracks
  the focused account (the orchestrator account in the Orchestrator tab):
  just `@alias` (a short label when the account has no alias), a 4-cell
  quota bar with percent used (green, yellow from 80%, red from 95%,
  `∞ unlimited`), realtime working/idle/approval state with its real
  elapsed time, time until the quota resets, plan, other accounts'
  unread and approvals, and the auto-approve policy `aa:off|safe|all`
  (`aa:off` in red — it is why F2 appears; a backend global default that
  disagrees is spelled out, e.g. `aa:off (global:all)`; clicking the
  segment opens the every-account status).
  It shares the one footer line with the key hints, and the hints yield
  first: below ~130 footer cells their labels hide (phone icon only,
  bare `Ctrl+K`/`F1` keys) and below ~100 the call and Tab hints hide
  entirely; status segments then shorten before dropping, keeping
  quota, activity and reset longest. It costs no transcript height.
  Clicking a known quota opens the usage detail. Quota refreshes every
  5 minutes and shortly after a turn finishes (throttled per account,
  failures retry with backoff and log stage/code/status/reason to
  `~/.config/muse-cli/tui.log`); a failed refresh keeps the last
  number, marked `stale`, and an unknown quota shows the short real
  reason when the bridge classified it — `quota ! 409 hash · Ctrl+U`,
  `quota ! auth · Ctrl+U`, `quota ! parse · Ctrl+U`,
  `quota ! timeout · Ctrl+U` — shortening to bare `quota !` when
  narrow. A known plan with an unknown quota is a settled fallback
  (plan segment plus the failure, detail/overview read
  "plan · quota unavailable" with reason and next step), never
  endless loading. `Ctrl+U` (clicking that segment, or the palette's
  **Retry quota refresh**) force-retries at once with
  `force_rediscover: true`, bypassing backoff and throttle; regular
  refreshes never force, and a repeated same-code failure backs off
  far longer (30 s, then 2m/4m/8m, capped 15m) with log lines only
  at repeat milestones, so a stuck route/hash neither spams the log
  nor toasts in a loop.
- Pending approvals open the picker automatically — after a refresh, so
  the backend re-judges auto-approve before anything is presented for a
  manual decision. A bar above the message box shows the first pending
  action, the number of requests when more than one is waiting, and why
  the first card was not auto-approved ("Không tự duyệt: … [aa:off]"),
  from the backend's `auto_approve_reason`/`auto_approve_blocked_reason`
  when sent, otherwise inferred from the account's policy and the card.
  The picker shows each card's `aa:` badge, the same reason line, the
  session ID when supplied, the server's card, and the options and
  scopes. Use `↑`/`↓` to move between approvals, `PgUp`/`PgDn` to scroll
  details, and `←`/`→` to choose an option. `Enter` sends the selection
  only while the same request is current and all choices fit; resize or
  use the Muse app if they do not fit. `r` refreshes (re-checking
  auto-approve on every account with a card), `Esc` closes, and `F2`
  reopens — also refresh-first, across all accounts with waiting cards,
  not just the focused one; if the refresh clears everything it toasts
  that instead of opening an empty picker, and a failed refresh still
  opens with the last known cards. The Orchestrator needs-you list/detail
  and its `a`/`d` keys follow the same rule (refresh that account first;
  a card auto-approved in the meantime is never decided twice), entering
  the Orchestrator tab refreshes waiting cards, and a decided card is
  remembered for ten minutes so a stale pending list or needs-you inbox
  item cannot resurrect it. Known deadlines clear requests locally even
  if the approval service is unavailable or Muse disconnects.
- Auto-approve policy is visible everywhere an account is: sidebar row,
  status line, `/accounts` cards (plus an every-account summary line),
  Orchestrator workers, palette, `@mention` rows and slash autocomplete
  all carry `aa:off|safe|all`, with `aa:off` red/bold. `/auto-approve`
  with no argument opens a status detail listing every account's
  effective policy (off accounts marked), the backend global default
  when one is sent, and both ways on: `/auto-approve all <account>` per
  account, `/auto-approve all --all-accounts` (also `safe`/`off`, flag
  first or last; `/auto-approve global all` is the same) for every
  account (autocomplete suggests policies, `--all-accounts`, `global`,
  and each account with its badge). Overview cards keep the `aa:` badge
  in a never-truncated slot beside the pill plus a wrapped policy line
  (off cards name the fleet command), and offline/usage errors are
  humanized with the next step — a gateway 400 reads as a likely-expired
  session with "mở profile để đăng nhập lại rồi Rescan", never a raw
  payload; the source profile, cookie expiry and Mở profile/Rescan
  button stay on the card.
  `safe` auto-approves read-only cards; `all` everything except the
  never-list (money, delete, send/post, credentials/permissions,
  destructive shell), which always asks. An `auto_approved` event
  removes the card everywhere and toasts once per burst (the count
  grows in place; the bridge's twin log line does not toast again).
- The account list is one line per account (signed-out/offline accounts
  add a small second line, below): a status icon, the label, then
  usage, unread, the auto-approve badge `aa:off|safe|all` (`aa:off` red
  and bold, clicking it shows every account's policy), `^N`, `✎` rename and `✕` remove (long labels also carry their `@alias`). The icon is an animated
  braille spinner with elapsed time while working (tool/browser tasks spin
  too), `⚠` waiting for approval, `●` idle, `✕` offline, `!` sign-in needed,
  `◌` connecting; the label truncates before the icon or the right-hand
  badges do. The fleet summary above the list (and in the header, minus the
  idle tail) is icon + count, e.g. `⠋2 · ⚠1 · ●4`. `F1` explains the icons;
  `/accounts` overview cards keep the full wording ("working 2m",
  "⚠ approval", "idle", …). The spinner ticks about every 120 ms inside the
  sidebar only, and only while some account is working. An account that
  cannot connect (offline or sign-in needed) gets a wrapped sub-line under
  its row naming the exact browser profile its login came from —
  "Chrome · Trading Age (Profile 3)", at most two lines — with a
  **Mở profile** button that opens that profile at muse.ai and waits in
  the `/login` picker (auto-importing once signed in). With no recorded
  source profile it says "chưa rõ profile —" and the button is **Rescan**,
  opening the picker. Online accounts stay one line. The `/accounts`
  overview cards likewise show the source profile and login email on
  every card, plus the failure reason and the same open-profile button
  on broken accounts.
- `/export [tên] [--format md|json|html]` (either composer, or
  **Export this chat to a file** in the palette) writes the open chat
  to a file through the bridge's `export_chat`. No name = the bridge
  generates one; a name ending in `.md`/`.json`/`.html` implies that
  format (the extension is stripped before sending, never doubled);
  `--format` may come before or after the name, as `--format json` or
  `--format=json`. An unknown format/flag, a second name token, or a
  format disagreeing with the extension toasts the usage and sends
  nothing. Typing `/export ` suggests running it bare, the three
  formats, and example names (`my-chat.md`, `my-chat.json`); Enter
  fills a suggestion, except the **Export ngay** row and a complete
  command, which run. While it runs a progress toast stays up (a
  second `/export` of the same chat is refused rather than racing the
  file; the request deadline is 10 minutes, so a chat with thousands
  of messages does not false-error), then it rewrites itself with the
  absolute path, message/attachment counts and size, plus a clickable
  **Mở thư mục ↗** that opens the containing folder with the system
  opener (`open`/`start`/`xdg-open`, the `openUrl` mechanism). A
  failure toasts the bridge's reason. In the Orchestrator composer it
  exports the orchestrator account's pinned session (passed
  explicitly when known) and also leaves the result as a system line
  in that transcript.
- `Ctrl+R` (or **Quote a message…** in the palette) opens a picker of the
  chat's messages. `Ctrl+R` with text selected within one transcript message
  quotes that entire message; a selection across messages opens the picker.
  A quote preview, using the file label or name for attachment-only messages,
  sits above the message box until you send from it or press `Esc`. The send
  passes the target's ID as `in_reply_to` (see PROTOCOL.md). The reply shows
  the quoted message above its bubble, also after a restart if the quoted
  message is in the loaded page.

From 60 columns, `Tab` opens a full-width chat picker when the list isn't
docked. Only Chat docks the list automatically, at 144 columns or wider. Use
`Esc` or `Tab` to return to the view, or `Ctrl+B` to pin the list.
The dock groups chat names and unread counts by pin and recency. Click
**Switch chat** above the transcript, **Browse all** in the dock, or run
**Browse all chats** from the command palette for exact recency and longer
names without resizing the transcript.

In Tasks, select a schedule to see its latest runs, press `p` to pause or
resume a pausable schedule, or open a single run to see its full explanation.
The list uses short summaries for common diagnostics.
Consecutive runs with the same outcome and explanation share one note while
keeping each timestamp, grouped by day when all outcomes match.

### Orchestrator tab

The **Orchestrator** tab is a view on the local orchestrator board
(`~/.config/muse-cli/orchestrator.json`): goals with status and budget
usage, open tasks pinned to their worker account and side chat, the
unresolved inbox (questions for you, budget stops, never-list
approvals handed back to a human), and whether the kill switch
(`muse orchestrate pause`) is on. The board is the source of truth —
the tab reflects changes made by the watchdog
(`muse orchestrate run`), the CLI, or an MCP client alike, and
finished tasks drop out of the open list instead of being re-reported.
Layout is chat-centric: the CHAT panel is the largest, in the
center, with a GOALS rail on the left and a compact NEEDS YOU
column on the right (≥118 columns); at 84–117 the goals/needs
stack in one side column beside the chat, and below that
everything stacks with the composer pinned. The summary-bar chips
are clickable toggles. Goals default to active only (pursuing,
drafting, or holding a working/waiting task) — `f` shows all,
`g` (or clicking the header/strip) collapses the rail. The
WORKERS panel is hidden by default; `w` shows it (each row shows
the account's auto-approve policy, `aa:off|safe|all`, as does the
sidebar account row and the `/accounts` overview). `Tab` cycles
goals → needs-you → chat (workers join the cycle while shown),
`↑↓` selects, `Enter`/click on a goal, task or worker opens its
detail view (breadcrumb + `Esc` back, selection preserved); `p`
pauses or resumes a goal, `n` nudges a task, `x` closes a task,
and `Shift+P` is the kill switch. The footer hints follow the
focused region.
Accounts, goals and tasks carry short `@alias` tags (from the
bridge `alias` field / board `account_aliases`, derived locally
when absent) shown beside long names in lists, chat and
autocomplete; `/alias @old new` in the orchestrator composer
renames one (bridge action `set_alias`). Typing `@` in either
composer (main chat or orchestrator, at any cursor position, and
from any Orchestrator panel, which seeds the chat box) opens
suggestions immediately — accounts first (alias + name + status +
policy, from the account list even with an empty board or no
orchestrator picked yet), then Needs-You items, goals and open
tasks; `↑↓`, `Tab`/`Enter` or click inserts `@alias` keeping the
text after the cursor, `Esc` closes, and known mentions are
highlighted in the transcript. `/goal @<account> <ask>` shows a
"→ worker" chip naming the tagged worker before sending.
Needs-You items are two-line summaries with stable codes
(`@n1`, `@n2`, …; bridge `code` when present). `Enter`/click
opens the full wrapped, scrollable detail: inbox items get a
reply box (or type `@n1 <text>` in chat to reply to that item),
approvals keep Approve/Deny (`a`/`d` in the list, buttons in the
detail, both refresh-first as above) and always show why the card
was not auto-approved ("Không tự duyệt: … [aa:…]") in the list and
the detail — the bridge's `auto_approve_reason` /
`auto_approve_blocked_reason` when provided, otherwise inferred
from policy/card; `n` nudges, `r` resolves.
The CHAT panel talks to the orchestrator account in its pinned
session (never its main chat): `i` or `/` jumps into the composer,
`Esc` returns to the panels, and `/goal [--fast] [@worker]
<description>`, `/status`, `/login`, `/alias`,
`/export [tên] [--format md|json|html]` (exports this pinned
orchestrator session), `/pause` and `/resume` autocomplete like the
main composer. Ask→Goal: a
drafting goal (badge `✎ drafting`) can carry a question card (at
most 4 questions; options clickable or number-keyed while the
composer is empty, free-text box per question, recommended option
marked `★ khuyến nghị`) and a spec card (objective, scope in/out,
criteria, constraints, assumptions split Bạn/AI, open questions)
with **Duyệt / Sửa / Huỷ** buttons; answers and decisions go back
as bridge actions (`answer_questions`, `approve_spec`,
`cancel_spec`; proposal-backed cards reuse
`create_goal_proposal`/`dismiss_proposal`, and Sửa seeds the
composer with an edit request). `/goal --fast` skips the
questions and marks the spec fast. Watchdog decision
prompts/JSON are filtered out of the transcript, your messages
show unwrapped, the audit log renders as short activity lines,
and a goal the orchestrator proposes shows as a confirm card
(`Enter` creates it on the board, `Esc` dismisses — nothing is
created until you confirm). With no orchestrator account
configured, the chat panel is an account picker that saves the
choice to the board. Detail views carry the actions: goal
pause/resume, add task (worker + new or existing session), edit
budget, close goal; task open-worker-chat in its exact session,
nudge, send instruction, close with evidence; worker quota, held
tasks and open chat.
`/login` (main or orchestrator composer, or the palette) opens a
browser-profile picker: each profile gets two or three wrapped lines —
the full profile name and browser ("Trading Age · Chrome"), then the
profile directory, sign-in state, matching account (`@alias Label`),
identity name and email, then the error when the profile cannot be read
— never ellipsised, since a truncated "Chrome Profile …" row does not
say which profile in the browser it is. The list scrolls (↑↓, PgUp/PgDn,
mouse) when there are many profiles. Picking a signed-in profile imports it
(`login_profile_import`); picking a signed-out one opens it for
sign-in (`login_profile_open`) and waits, with Rescan (auto-imports
once the login lands; the picker also re-checks every 4 s) and
Cancel (`login_profile_cancel`). The sidebar `⟳ Import` auto-scan
is unchanged, and on a bridge without the `login_profile_*`
methods the picker says so and offers that fallback. All new
fields (`alias`, `code`, `drafting`, `spec`, `questions`, login
profiles) are optional on the wire: the TUI derives aliases/codes
locally and hides cards it has no data for, so an older bridge
still renders.
Bridge methods: `orchestrate_board`, `orchestrate_chat`,
`orchestrate_chat_send`, `orchestrate_detail`, `orchestrate_action`
(see the methods table). Design, CLI and policy:
[docs/ORCHESTRATOR.md](ORCHESTRATOR.md).

### Launcher

- Finds Bun (`bun` on PATH, else `~/.bun/bin/bun`). Bun 1.3.14 or later.
- Copies `muse_cli/tui` (without `node_modules`) to
  `~/.cache/muse-cli/tui/<hash>` where `<hash>` covers every shipped file,
  then runs `bun install --frozen-lockfile` there once. Later launches reuse
  it. `MUSE_CLI_TUI_DIR=<dir>` runs a checkout in place instead (development).
- Runs `bun <dir>/src/main.tsx` with the terminal inherited, and sets
  `MUSE_CLI_PYTHON=<sys.executable>` so the app can start the bridge with
  `[$MUSE_CLI_PYTHON, -m, muse_cli.bridge]` (plus `--demo` in demo mode).
- Exit code: the app's.
- Bare `muse-cli` opens the app when stdin and stdout are terminals, Bun is
  available and `MUSE_CLI_UI` is not `plain`; otherwise the plain chat.
  `muse-cli tui` without Bun offers to install it on a terminal and falls
  back to the plain chat when declined.
- `muse-cli tui --demo` (or `MUSE_CLI_DEMO=1`) runs the bridge with made-up
  data and never touches muse.ai. Screenshots and tests use it. Its fake
  gateway (`muse_cli/demo.py`) answers with the real server's shapes, and a
  reply streams in word by word. `MUSE_CLI_DEMO_SPEED=N` plays every demo
  delay N times faster; in demo mode `idle` comes 3 s after the last reply.
  The three demo accounts start in different states so the account list is
  visibly alive: Personal idle, Work waiting on an approval, and Research
  working on a reply started about two minutes earlier.

## Bridge protocol

Newline-delimited JSON, UTF-8, one object per line.

App to bridge (request):

```json
{"id": 7, "method": "history", "params": {"session_id": null, "limit": 40}}
```

Bridge to app (response, exactly one per request id):

```json
{"id": 7, "result": {...}}
{"id": 7, "error": {"kind": "gateway", "message": "...", "status": 404}}
```

Error `kind`: `auth` (no or expired login), `not_found` (deleted chat),
`gateway`, `timeout`, `connection` (transient wire failure; sends retry
twice after reconnecting, with a history check so an ambiguous send is
never duplicated), `bad_request` (unknown method or bad params),
`internal`. A gateway error whose body carries the server's reason uses its
message and code (for example `email_not_enabled` or `emailMailboxNotFound`).
The app treats those Mail codes as an unavailable inbox rather than a failure
to retry.

Bridge to app (event, no id):

```json
{"event": "message", "data": {...}}
```

### Shapes

`Chat`: `{"session_id": str|null, "title": str}`. `session_id: null` is the
main chat.

`Session`: `{"session_id", "title", "is_thread", "pinned", "archived",
"updated_at_ms", "unread"}`. The main chat has `session_id: null` here too,
so its `Session` opens with `open` as is.

`Approval`:

```json
{"id": "approval-…", "session_id": "…"|null,
 "title": "Allow {assistant} to perform this action on your GitHub account?",
 "action": "Post a GitHub issue comment",
 "summary": "…",
 "details": [{"label": "Action", "value": "Post a GitHub issue comment"}],
 "expires_at_ms": 1794117896436, "revision": 7,
 "options": [
   {"kind": "allow_once", "label": "Allow", "scope": null},
   {"kind": "allow_always_scoped", "label": "Always allow this site",
    "scope": "destination_domain"},
   {"kind": "deny", "label": "Deny", "scope": null}]}
```

Optional auto-approve annotations ride on the row when the bridge sends
them: `auto_approve_reason` (alias `auto_approve_blocked_reason`, with
`auto_approve_blocked_code`), `auto_approve_policy`, `auto_approve_risk`.
All are optional; without them the TUI infers the reason from the
account's effective policy and the card's options.
`title`, `action`, `summary` and `details` come from the server's `display`
card. `options` is the server's `decision_options`: `kind` goes back as
`decision`, `label` is what the picker shows, and `scope` goes back as
`always_scope`. `expires_at_ms` is the request's expiry when the server
provides one; `revision` goes back as `expected_message_revision`. Options
with the same kind but different scopes are distinct. An explicit empty
list offers no decisions; older responses that omit the field get Allow
once and Deny.

`Message`:

```json
{"seq": 26693, "id": "assistant-msg-…", "role": "user"|"assistant",
 "text": "markdown text", "at_ms": 1794117896436,
 "final": true, "push": false, "reply_to": null,
 "files": [{"path": "sandbox://…", "kind": "image", "mime": "image/png",
            "label": "…", "byte_len": 1234}],
 "choices": [{"id": "widget-…", "options": ["Yes", "Not now"], "selected": null}],
 "card": null, "widget": false}
```

- `at_ms` is the effective display/sort stamp. For assistant and widget
  messages it is the newest of `occurred_at_ms` and
  `display_text_updated_at_ms` (top level or payload): a reply's seq and
  `occurred_at_ms` date from its turn start, but its text may finalize
  after later user follow-ups, and the updated stamp is when it last
  changed. A user message keeps `occurred_at_ms`, with the updated stamp
  only as fallback. Message lists (`open`, `history`, cached opens) come
  in effective order — `at_ms`, then `seq` — so such a reply lands after
  the follow-ups it finalized behind; a message with no stamp keeps its
  seq place among its neighbours instead of jumping to the head.
- `final` is false while the assistant is still writing (no `status`, or
  only an in-flight one such as `streaming`/`in_progress`; only a terminal
  status is final). An empty such draft becomes no message at all, but the
  bridge still counts it as work (below).
- `push` is true for proactive assistant messages: their
  `reply_to_message_id` points at the message itself. The bridge's send
  tracker and `cli.is_reply` both use that self-reference check.
- `reply_to` is the `message_id` this message quotes, or null. Pushes report
  null, since their self-reference is not a quote.
- Only `message.user` and `message.assistant` events with text, files or
  choices become messages, plus `delta.presentation` events (below).
- A `delta.presentation` event is something the agent shows after its text:
  an image or file (`files`, empty `text`), or a link, connector, finished
  space, browser task or note (`card`: `{"id", "kind", "title", "subtitle",
  "url", "status"}`). These messages have `widget: true`; they never count as
  the reply, and the app draws them as part of the assistant message before
  them. A widget that changes (a browser task finishing) comes back with a new
  `seq` but the same `card.id`; only the latest is kept. Kinds with nothing
  to show (`voice_options`) are skipped.
- `choices` come from `payload.widgets` of kind `option` (quick replies);
  `selected` is `state.data.selectedText`. Their `[hatch_widget:…]` or
  `[[hatch_widget:…]]` placeholder is removed from `text`. The app sends a
  picked option as a normal message.
- A user's own uploads come from `payload.metadata.attachments` (a bare
  `workspace/…` path, given a `sandbox://` prefix), and their
  `[image:<mime> <path>]` placeholder is removed from `text`.

### Events

| event        | data | when |
| ------------ | ---- | ---- |
| `ready`      | `{"version", "demo"}` | first line, before any connection |
| `connection` | `{"state": "connecting"\|"online"\|"offline"\|"auth_needed", "detail"}` | connection state changes |
| `account_status` | `{"id", "account_id", "connection", "working", "thinking", "working_since", "last_activity_at", "activity", "activity_label", "pending_approvals", "approvals", "unread", "status_seq"}` | the account's working/activity snapshot changed (connection, working start/end, activity, approvals or unread); deduped, so polls do not spam it. `status_seq` only rises per account; the app drops events/rows with an older seq so a stale poll snapshot cannot turn the spinner off |
| `message`    | `{"session_id", "message": Message}` | a new final message in the active chat (user or assistant), ordered by seq |
| `draft`      | `{"session_id", "message": Message}` | the assistant's in-progress reply changed (`final: false`) |
| `thinking`   | `{"session_id", "since_ms"}` | after `send`, until the first reply |
| `idle`       | `{"session_id", "replied": bool}` | the agent went quiet after a send (10 s after the last reply, or 300 s with no reply) |
| `unread`     | unread-count payload | every 15 s while online |
| `approvals`  | `{"pending": [Approval]}` | a pending approval appeared, changed or cleared (pushed via `approvals.snapshot` trigger, polled every 3 s focused / 6 s background as fallback). `pending` is already auto-approve-filtered; a background account's new card toasts with its not-auto-approved reason |
| `auto_approved` | `{"id", "action"?, "title"?, "risk"?, "policy"?}` | the backend auto-decided a card; the app removes it everywhere, remembers it against stale lists, and toasts once per burst (the twin `log` line is suppressed) |
| `dictation`  | `{"recording_id", "state": "installing"\|"recording"\|"partial"\|"done"\|"error"}` | the voice extra is being added, first microphone audio, live or final transcript, or failure |
| `voice_call` | `{"attempt_id", "state": "connecting"\|"installing"\|"active"\|"ended"\|"error", "reason"?, "message"?, "kind"?}` | a call changed state; `ended` and `error` end it. `installing` means the voice extra is being added, and `connecting` follows. `kind` is `"auth"` when the login expired. |
| `log`        | `{"level", "text"}` | notices worth a toast |

`partial` and `done` dictation events carry `text`. An `error` event carries
`message` and `kind` (`auth` for a missing or refused login, `dictation` for
microphone and Voyager failures). Events can arrive before the start reply.
The app matches them by `recording_id` and ignores events after cancellation.

Account rows (the `accounts` method, and `account_status` events) carry
the working/status contract: `working` (bool; `thinking` is its alias) is
true account-wide, not just in the open chat — while a send from this app
is in flight, an assistant draft/pending reply is unfinished (empty
drafts included), a message card shows an active tool/browser task, or
the newest user message in a chat has no final assistant reply after it
yet (a turn started on web/phone/MCP, and the silent stretches between
messages while tools/subagents run; proactive pushes do not answer it,
and an unanswered message with no session activity for over two hours
stops counting). Detection: the tracker polls the open chat as below,
The primary signal is realtime: one persistent `chat.subscribe` per
account delivers `agent.status` (`activity_code: "working"` — the web
app's "is working") and `task.status` as they happen, and
`sessions.updated`/`approvals.snapshot` trigger immediate probes. As the
account-wide fallback every account also polls `sessions.list` (every
3 s, background included, staggered per account at connect) — a chat
whose `updated_at_ms`/`snippet`/`status` changed, that was updated in
the last 30 minutes when first seen, or that is already known working
(re-probed every 3 s) gets a history probe (at most three per poll)
whose newest
events are scanned for draft/card/unanswered evidence. A final reply
answers the turn and clears working at once; evidence merely sliding
out of the history window keeps a two-minute grace. `sessions.list`
status `active` is the session lifecycle, never work by itself. `working_since` is the epoch-ms start of that work (null when not
working) and `last_activity_at` the epoch-ms of the latest message, draft,
approval or connection activity (null before any). `activity` is one of
`working`, `tool`, `browser`, `approval`, `idle`, `offline`, `auth`,
`connecting`, with a short `activity_label` (`working`, `running tool`,
`browser task`, `waiting approval`, `idle`, `offline`, `sign-in needed`,
`connecting`). Priority: auth/offline/connecting from the connection, then
`approval` when `pending_approvals` (alias `approvals`) is non-zero, then
tool/browser only when the newest draft/message card actually shows it
(kind/title/status), then `working`, then `idle`. `unread` is unchanged.

Each account runtime tracks one active chat (`open` for that account). It
polls that chat's history: every 1 s from `send` until `idle`, every
2 s while that chat is working, otherwise every 4 s (8 s in the
background), and emits `message` for every final
message newer than the last one it reported. That covers proactive pushes
too. A poll failure never kills the loop; three failures in a row emit
`connection` `offline` and the bridge reconnects with backoff. Every event
carries `account_id`; chat identity is the pair (`account_id`, `session_id`)
because every account's main chat is `session_id: null`.

### Methods

| method | params | result |
| ------ | ------ | ------ |
| `connect` | `{"account_id"?}` | `{"account_id", "vm_id", "chat": Chat, "identity", "accounts": [Account], "active_account_id"}`; focuses that account, uses its `chat.json` for the last chat. An already-online account with a fresh identity answers from cache (`"cached": true`) without reconnecting or refetching identity, so switching is instant. A sign-in failure returns `auth_error` (or `connection_error`) with the account list instead of an error, so other accounts stay usable |
| `accounts` | `{}` | `{"accounts": [Account], "active_account_id"}`; Account rows carry label, status, connection, vm_id, identity_name, last_used_at, last_checked_at, has_cookies, cookie_expires_at (epoch seconds, null for session/no cookie), usage_percent (cached, may be null), unread, approvals, pending_approvals, thinking, working, working_since, last_activity_at, activity, activity_label, and the login source when recorded: login_browser (bridge id), login_profile (profile directory), login_profile_name (display name in the browser), login_email. The TUI spells the source out ("Chrome · Trading Age (Profile 3)") under offline/sign-in accounts and on overview cards, with a button reopening that exact profile |
| `account_check` | `{"account_id"?}` | sign-in probe for one account |
| `account_add` | `{"label"}` | registers a new account and starts its runtime; the app then runs `login` for it |
| `account_remove` | `{"account_id", "purge"?}` | `{"accounts", "active_account_id"}`; stops that account's runtime and unregisters it (`purge` also deletes its files). Removing the focused account moves focus to the first remaining one. Refuses only removing the last remaining account (the default account can be removed while others remain). Demo accounts are removed in memory |
| `account_rename` | `{"account_id", "label"}` | `{"accounts", "active_account_id"}`; renames in the registry and live runtime (demo: in memory) |
| `account_auto_approve` | `{"account_id", "policy": "off"\|"safe"\|"all"}` | sets that account's opt-in approval automation (registry `auto_approve`, default off) and applies it to waiting cards. safe = read-only-looking cards; all = everything except the never-list (money, delete, send/post, credentials/permissions, destructive shell), which always asks. Auto-decisions use `allow_once` only (never a persistent scope), emit `auto_approved` + a log toast, and are kept in the backend's approval history. `{global: true, policy}` (or `scope: "global"`, or no `account_id`) sets the global default unset and newly imported accounts inherit, applying live to accounts without their own policy — an explicit per-account off is never overridden by the default alone; `{account_id, policy: "default"}` clears one account back to inheriting. Account rows carry the effective `auto_approve`, the account's own `auto_approve_set` (null = unset), `auto_approve_source` (`account` \| `global_default`) and `auto_approve_default`; accounts/connect/board payloads may also carry the default at top level (the TUI reads `auto_approve_default` / `auto_approve_global` / `global_auto_approve` defensively). `/auto-approve <policy> --all-accounts` (or `global <policy>`) in the TUI sends `{global: true, all_accounts: true, scope: "global", policy}`, sets the default and brings every current account to that policy, so it really means no account still asks; on an older bridge without the global form it falls back to the per-account `account_auto_approve` loop |
| `account_usage` | `{"account_id"?, "force_rediscover"?}` | `{"account_id", "label", "usage": Usage\|null, "error": str\|null, "error_code"?, "error_status"?, "error_stage"?, "error_reason"?, "diagnostics"?}`; plan usage/quota for that account (see PROTOCOL.md), cached 5 minutes per account. Never raises: failures come back in `error` with the structured `error_*` fields and safe flat `diagnostics` (the TUI re-filters credential-shaped keys/values before logging or showing them), and `usage` may still accompany the error when the plan is known but quota is not (`quota_known: false` — shown as plan + quota unavailable, not loading). `force_rediscover: true` is sent only by an explicit retry (Ctrl+U, clicking a failed quota, palette) and asks the bridge to re-discover the quota route/hash instead of reusing its cached discovery; regular refreshes omit it. Account rows also carry `usage_percent` when a fresh cached value exists (null = unlimited or not checked yet); rows never fetch |
| `login_profiles` | `{"account_id"?}` | `{"profiles": [{"browser", "browser_label"?, "profile", "profile_name"?, "login_state"?, "error"?, "logged_in"?, "account_id"?, "account_label"?, "account_alias"?, "identity_name"?, "identity_email"?, "expires"?}]}`; browser profiles for the `/login` picker (no cookie values, nothing decrypted). `profile` is the profile directory ("Profile 3") and `profile_name` the name shown in the browser ("Trading Age"); `login_state` is `signed_in`/`signed_out`/`unknown` (`logged_in`, aliases `has_login`/`signed_in`, mirrors it) and `error` says why an unreadable profile cannot be used. The `account_*` fields name the matching account and `identity_name`/`identity_email` whose login it is, when known; the TUI tolerates rows without any of them |
| `login` | `{"account_id"?, "browser"?, "profile"?}` | `{"ok": bool, "log": str, "accounts", "active_account_id"}`; runs `auth export` for that account with its output captured, reconnects on success. `browser`/`profile` pick the exact browser profile holding this account's login (from `login_profiles`); omitted keeps the auto newest-login choice, which for a second account usually lands on the first account and is refused as a duplicate. `browser: "dedicated"` opens a browser window on the account's own profile (`accounts/<id>/browser-profile`, kept and reused) and waits up to 10 minutes for sign-in at muse.ai there, then exports — the picker's first row |
| `login_profile_import` | `{"browser", "profile", "id"?}` | `{"ok", "accounts"?, "active_account_id"?, "account"?}`; import the signed-in profile as an account (the `/login` picker's Enter on a signed-in row) |
| `login_profile_open` | `{"browser", "profile", "id"?}` | `{"ok", "waiting"?}`; open the signed-out profile in its browser for muse.ai sign-in; the picker waits and re-lists via `login_profiles` (Rescan), auto-importing once `logged_in` flips |
| `login_profile_cancel` | `{"browser", "profile", "id"?}` | `{"ok"}`; best-effort cancel of a waiting sign-in (picker Cancel/Esc) |
| `sessions` | `{"archived": false}` | `{"sessions": [Session]}`; main chat first, then pinned, then by `updated_at_ms` desc. `archived: true` also lists archived chats |
| `open` | `{"session_id": str\|null, "title": str, "limit": 40}` | `{"chat": Chat, "messages": [Message], "cached"?}`; sets the active chat and saves `chat.json`. With `"cached": true`, a chat with cached history (kept current by background polls) returns immediately with `"cached": true` and refreshes via poll events; `"refresh": true` forces a history fetch. `not_found` for a deleted chat |
| `history` | `{"limit": 40, "before_seq": int?}` | `{"messages": [Message]}` for the active chat |
| `send` | `{"text": str, "in_reply_to"?: str, "attachments"?: [{"filename", "mime_type", "data_base64"}]}` | `{"sent": true, "baseline": seq}`; optional `in_reply_to` is the quoted message's ID; attachments are pasted images (PNG/JPEG/GIF/WebP, ≤4, ≤10 MB each, text may be empty with them). Emits `thinking`, `draft`, `message`, `idle` events |
| `approvals` | `{"account_id"?}` | `{"pending": [Approval]}`; force a sentinel read for that account (default focused) and re-run auto-approve, returning only cards still needing the user. F2, the approval bar, needs-you detail/`a`/`d`, entering the Orchestrator tab, and changing a policy all call this before presenting/deciding a card |
| `voice_call_start` | `{"attempt_id": str}` | `null`. The bridge reports call state through `voice_call` events. |
| `voice_call_stop` | `{"attempt_id": str}` | `{"stopping": bool}`. True means teardown is underway and a `voice_call` event follows. False means the call has already ended. |
| `approval_decide` | `{"id": str, "decision": str, "revision"?: int, "scope"?: str}` | `{"ok": true}`; `decision` is the chosen option's `kind`; `scope` goes back as `always_scope` |
| `new_chat` | `{"title": str?}` | `{"chat": Chat}`; also makes it active |
| `session_op` | `{"op": "rename"\|"pin"\|"unpin"\|"archive"\|"unarchive"\|"delete", "session_id", "title"?}` | server result |
| `status` | `{}` | `{"vm_id", "sessions", "unread", "identity"}` |
| `feed` | `{"limit": 50}` | `{"units": [{"id", "title", "date", "edition", "summary", "reaction", "emoji", "kicker", "category", "source", "why"}]}` |
| `feed_react` | `{"unit", "reaction": "like"\|"love"\|"dislike"}` | server result |
| `goals` | `{}` | `{"goals": [{"id", "title", "status", "subtitle"}]}` |
| `goal` | `{"id"}` | server result |
| `ideas` | `{}` | `{"ideas": [{"id", "title", "section", "summary"}]}` |
| `idea` | `{"id"}` | server result |
| `idea_exec` | `{"id"}` | server result (runs in the active chat) |
| `tasks` | `{}` | `{"tasks": [...same rows as cmd_tasks]}` |
| `task_runs` | `{"job": str?, "limit": 10}` | `{"runs": [...same rows as cmd_task_runs]}` |
| `task_pause` | `{"id": str}` | server result (`tasks.pause`) |
| `task_resume` | `{"id": str}` | server result (`tasks.resume`) |
| `email` | `{}` | `{"mailbox", "threads": [...same rows as cmd_email]}` |
| `email_thread` | `{"id"}` | `{"messages": [...same rows as _email_message]}` |
| `files` | `{"limit": 200}` | `{"files": [{"seq", "message_id", "path", "kind", "mime", "label", "byte_len"}]}` for the active chat, newest first, uploads and presented files included |
| `download` | `{"path", "dir"?}` | `{"rows": [...save_resources rows]}`; default dir `~/Downloads/muse` |
| `export_chat` | `{"name"?, "format"?: "md"\|"json"\|"html", "session_id"?: str\|null}` | `{"path", "dir", "format", "messages", "attachments", "bytes"}`; writes one chat to a file on this machine and reports where it landed. Absent `name` = generated, absent `format` = the bridge default, absent `session_id` = the focused account's open chat (the Orchestrator composer passes the orchestrator account + its pinned session when known). The TUI strips a `.md`/`.json`/`.html` extension from `name` and sends it as `format`, so the file is never `name.json.json`; its request deadline is 10 minutes for very long chats |
| `image_preview` | `{"path"}` | `{"data": base64, "mime", "bytes"}`; PNG/JPEG/GIF/WebP only, capped at 8 MiB, cached per account runtime. The TUI renders it inline (see Images) |
| `dictation_start` | `{"recording_id": str}` | `{"starting": true}`; starts asynchronous setup and reports the outcome in `dictation` events |
| `dictation_stop` | `{"recording_id": str, "cancel"?: bool}` | `{"stopping": true}` after stopping the recorder, while the worker drains PCM and waits for the final transcript. `cancel: true` abandons that recording and returns `{"stopping": false}` |
| `orchestrate_board` | `{}` | `{"board", "accounts"}`; board = `{paused, orchestrator_account, orchestrator_session_id, goals, tasks, inbox, account_aliases?}`; optional alias/spec fields: account/goal/task `alias`, goal `status: "drafting"` + `spec`/`questions`, inbox `code` (`"n1"`), `title`, `detail`, `auto_approve_reason` / `auto_approve_blocked_reason` (also on approvals), and a global auto-approve default (`auto_approve_default`, see `account_auto_approve`) |
| `orchestrate_chat` | `{}` | `{"board", "accounts", "chat": {"account_id", "session_id", "messages": [{"seq", "role", "text", "at_ms", "final"}], "activity": [{"ts_ms", "text"}], "proposal": {"hash", "goal", "tasks"} \| null}}`; decision prompts/JSON and the board-context wrapper are filtered out; viewing never creates the session |
| `orchestrate_chat_send` | `{"text"}` | `{"ok", "baseline", "session_id", "account_id", "board"}`; creates+pins the orchestrator session on first send, wraps the text with a pursuing/open-only snapshot plus account ids/labels |
| `orchestrate_detail` | `{"kind": "goal"\|"task"\|"worker", "id"}` | `{"board", "accounts", "detail": {"kind", "goal"?, "task"?, "account"?, "tasks", "audit": [{"ts_ms", "text"}], "latest_reply": {"text", "at_ms", "seq"} \| null, "sessions": [{"session_id", "title"}]}}` |
| `orchestrate_action` | `{"action", …}` | `{"ok": true, "board", …}`; actions: `pause_all`, `resume_all`, `pause_goal`, `resume_goal`, `resolve_inbox`, `close_task` (evidence), `nudge_task`, `set_orchestrator`, `create_goal_proposal` (`proposal`, returns `goal_id`), `dismiss_proposal` (`hash`), `add_task` (returns `task_id`), `update_goal_budget`, `close_goal`, `add_goal` (returns `goal_id`), `set_alias` (`kind: "account"|"goal"|"task"`, the matching `account_id`/`goal_id`/`task_id`, `alias`), `reply_inbox` (`inbox_id`, `code`, `text`), `answer_questions` (`goal_id`?, `answers: [{question_id, question, answer}]`, `text`), `approve_spec`/`cancel_spec` (`goal_id`?, `spec`?, `hash`?), `edit_spec` |
| `ping` | `{}` | `{"pong": true}` |
| `shutdown` | `{}` | `{}`, then the bridge closes every gateway and exits 0 |

Account health is persisted to the registry connector-style: an auth
refusal (AuthError or gateway 401/403) marks the account `signed_out`, a
network/gateway failure marks it `unknown` — never a false sign-out — and
a successful connect/check marks it `signed_in` with `last_checked_at`.

Every other method accepts `account_id` in params and acts on that account
(default: the focused one). `approval_decide` must carry the approval's
account; the app aggregates pending approvals across accounts, each labelled
with its account.

The bridge also exits when its stdin closes.

### Images in the terminal

Image files in a message render inline above their download chip, using
OpenTUI's native `<image>` renderable (PNG/JPEG/WebP/GIF decode in the
native layer). Bytes come from the bridge's `image_preview` method —
sandbox paths are not reachable from the TUI — and are cached per path
for the session. A failed preview just leaves the chip.

Protocol selection (`src/terminal-image.ts`): OpenTUI supports kitty
graphics, sixel, and a Unicode quadrant-block fallback, and probes the
terminal itself, so the default is `auto` except where env detection is
more reliable than probing:

- **WezTerm, kitty, Ghostty** (direct): kitty graphics. WezTerm also
  speaks iTerm2 OSC 1337 and sixel, but OpenTUI has no OSC 1337 path.
- **herdr** (multiplexer): blocks by default. herdr only passes kitty
  graphics through and only with `[experimental] kitty_graphics = true`
  in `~/.config/herdr/config.toml`; with that enabled, set
  `MUSE_CLI_IMAGE_PROTOCOL=kitty` (or herdr's `PI_FORCE_IMAGE_PROTOCOL=kitty`)
  for real pixels.
- **tmux**: blocks (kitty passthrough misplaces images).
- **iTerm2**: blocks (no kitty graphics; sixel sizing is unreliable).

Override with `MUSE_CLI_IMAGE_PROTOCOL=auto|kitty|sixel|blocks|off`;
`off` restores chip-only transcripts. OpenTUI's own
`OPENTUI_IMAGE_PROTOCOL` / `OPENTUI_GRAPHICS=false` also apply under
`auto`.

The preview box follows the image's real aspect ratio (read from the
bytes) and fills the chat column up to 96×30 cells on a card background.
Blocks are only 2×2 subpixels per cell with no dither/background options
in OpenTUI, so a small box made detailed or dark images look sparse;
in herdr the app toasts the kitty_graphics hint once when an image
renders as blocks.

### Pasting images into the composer

Screenshot to the clipboard, then **Ctrl+V** in the message box stages the
image as a chip with a thumbnail above the composer; Enter sends it with
the text (or alone), Esc or the chip's ✕ unstages it, at most 4 images of
at most 10 MB each (PNG/JPEG/GIF/WebP). Dragging an image file onto the
terminal works too: the bracketed-paste path is recognised and attached
instead of inserted as text, as is `/attach <path>`; `/paste-image` is
Ctrl+V as a command. Ordinary text paste is untouched.

Why a key of our own: with an image on the clipboard the terminal has no
text to bracketed-paste, so Cmd+V reaches the app as nothing. Ctrl+V (or
Cmd+V when the terminal reports Super) makes the app read the host
clipboard itself — OpenTUI's native clipboard service, with an osascript
PNG-pasteboard fallback on macOS and wl-paste/xclip on Linux. Over SSH
the clipboard belongs to the remote machine, so nothing is read. Staged
images are per account, like drafts. The bridge validates mime/size and
sends them as `chat.stream` attachment items ahead of the text item.

# Orchestrator: one account directs the others

`muse orchestrate` lets one muse.ai account (the **orchestrator**)
direct your other accounts (the **workers**) toward a goal, without you
relaying messages account by account. A local watchdog watches the
workers, wakes the orchestrator only when something happened, and
carries out its decisions through policy checks in code — budget,
dedupe, an approval never-list, evidence-required closes, and a global
kill switch.

The command is `muse` (the `muse-cli` alias works everywhere too).

## Two layers of goals

There are two different "goals" in muse-cli, and they are not the same
thing:

- **Native goals** (`muse goals`, the Goals tab) live inside one
  muse.ai account. Only that account's Muse pursues them, and there
  is no API here to create a native goal — or a cron/scheduled task —
  inside *another* account.
- **Orchestrator goals** (`muse orchestrate goal …`) live on a local
  board on this machine. They span accounts: the orchestrator account
  decides, worker accounts do the work in their own chats, and the
  watchdog is the bus between them.

An orchestrator goal can *use* a worker's native features (its Muse
may create its own goals/crons when asked in chat), but the board goal
itself is local state, not a server object.

## Architecture

```
                ┌────────────────────────────────────────────┐
                │  this machine (must stay on and awake)     │
                │                                            │
  you ──CLI/TUI/MCP──▶  board  ~/.config/muse-cli/          │
                │    orchestrator.json        (source of     │
                │    orchestrator-audit.jsonl  truth + log)  │
                │         ▲            │                     │
                │         │ snapshot   │ actions             │
                │    watchdog (muse orchestrate run)         │
                │         │  bus: bridge Supervisor          │
                └─────────┼────────────┼─────────────────────┘
                          │            │
              decision    │            │  send / approvals / new chat
              (JSON)      ▼            ▼
                orchestrator      worker accounts
                account           (one side chat per task)
                (decides)         (do the work)
```

- **Board** — goals, tasks and an inbox, persisted as
  `~/.config/muse-cli/orchestrator.json`, with an append-only audit log
  next to it (`orchestrator-audit.jsonl`). Every surface (CLI, TUI tab,
  MCP tools, watchdog) reads and writes the same board.
- **Watchdog** — `muse orchestrate run`. Each tick it collects events
  from the pinned worker sessions, and only if something happened does
  it ask the orchestrator for a decision. It executes the decision
  through the policy checks below; the orchestrator never sends
  anything itself.
- **Orchestrator account** — a normal muse.ai account. It receives a
  snapshot and replies with one JSON decision (schema below). Its own
  chat history is *not* state; if it forgets, the board still knows.
- **Worker accounts** — each task is pinned to exactly one worker
  account and one side-chat `session_id`. Messages for a task only ever
  go to that chat.

### The board is the source of truth

This is the design rule everything else follows:

- A task is **pinned to account + session** when created. There is no
  main-chat default: `task add` requires `--session SID` or
  `--new-chat`. (Pinning to "whatever chat is open" is how tasks used
  to land in the wrong conversation and get nudged forever.)
- The **snapshot** sent to the orchestrator contains only *pursuing*
  goals and their *open* tasks, plus the events that just happened.
  Done/failed tasks are not in it, so a finished task can never be
  re-asked about, re-nudged, or re-reported from a stale transcript —
  the original bug this design fixes.
- Transcripts are evidence, not state. Task state changes only through
  the board (CLI, TUI, MCP `muse_task_update`, or a watchdog-executed
  `close_task` action), and closing requires evidence.

Goal statuses: `drafting`, `pursuing`, `paused`, `achieved`, `unmet`,
`budget_limited`. Task statuses: `open`, `working`,
`waiting_approval`, `blocked`, `done`, `failed` (the first four are
"open").

## Aliases and @tags

Every account, goal and task gets a very short stable alias on the board,
derived from its label/title (`Ship Q3 report` → `@sqr`, `Personal Main`
→ `@pm`; collisions get a numeric suffix, `@sqr2`). Aliases are unique
across accounts, goals and tasks, persist on the board (account aliases
in the board's `account_aliases` registry), and survive label changes.
Rename one with `Board.set_alias(kind, id, alias)` — uniqueness is
validated in code, and `@n1`, `@n2`, … are reserved for Needs-You codes
(below). Goal lists and chat snapshots carry `alias`/`tag` (`@sqr`), and
anywhere a goal/task id is accepted the alias works too.

Mentioning a tag filters what the orchestrator sees:
`Board.build_snapshot(events, tags=[...])` (or `parse_tags(text)` from a
chat message) — `@goal`/`@task` focuses that goal (a task tag also
filters to that task), `@account` filters accounts/tasks to that worker,
and `@n1` filters Needs-You to that item.

## Context isolation per goal

Goals never share context. Each goal has a durable **context packet** on
the board: objective, spec/acceptance criteria, task states, the last 10
decisions, evidence from closed tasks, open questions, budget/usage, and
a compressed `summary` that every decision round rewrites (the decision
JSON `summary` field). A snapshot for one goal's events contains only
that goal's packet, its open tasks and events, a compact list of
available accounts (alias, working/offline, pending approvals, and a
contention warning if the worker already holds a pursuing task on
another goal), and other goals as one line each — alias, status and task
counts only, never titles, objectives or task detail.

Each goal also has its own orchestrator chat session
(`orchestrator_session_id` on the goal), so decision rounds and chat for
one goal never land in another goal's transcript. Chat follows the
selected goal (`Board.select_goal` / `build_chat_context(text)`), unless
the message @tags a different goal/task/account.

## Ask → goal: drafting and spec

A short or vague ask does not start work immediately.
`Board.create_goal_from_ask(prompt)` creates the goal as `drafting`
with a spec/contract on the board — objective, scope in/out, acceptance
criteria, constraints, assumptions (each marked `user`-confirmed vs
`ai_proposed`), and open questions — plus a structured question set
(at most 4 questions, 2–4 options each, free text allowed, with a
recommendation). The watchdog never nudges a drafting goal. Answering
(`answer_questions`) turns answers into user-confirmed assumptions;
approving (`approve_goal_spec(goal_id, tasks=[...])`) flips the goal to
`pursuing` and splits it into tasks — task specs with a `session_id` are
pinned immediately, the rest come back as `planned_tasks` for the UI to
start side chats. A drafting goal cannot be moved to `pursuing` any
other way. `/goal --fast` (`fast=True`) skips the questions, records
that as a `fast_mode` assumption on the spec, and pursues immediately.

The approved spec lives in the goal's context packet, and every task
carries its relevant spec slice + acceptance criteria
(`task_brief` / `format_task_brief`) for the worker and any evaluator.

## Needs-You: @n1, @n2, …

Everything that needs you — an `ask_user` question, a budget stop, a
never-list approval — lands in the board inbox with a short stable code:
`@n1`, `@n2`, … Codes are never reused, even after resolving. The full
text stays on the board (`get_needs_you("@n1")`); lists
(`list_needs_you()`) carry only the code and a one-line summary.
Replying by code routes back to the exact place it came from:
`resolve_needs_you("@n1", reply="…")` returns a `worker_message` route
(account + pinned session + task) or, for approvals,
`resolve_needs_you("@n2", decision="approve"|"deny")` returns an
`approval_decision` route. The board records the resolution; the
bridge/UI executes the route.

## The tick loop

`muse orchestrate run [--interval SECONDS] [--idle-minutes N]` ticks
every `--interval` seconds (default 60). One tick:

1. Reload the board. If the kill switch is on (`orchestrate pause`),
   report `paused` and do nothing.
2. Collect events from every open task of every pursuing goal:
   - `worker_reply` — a new final reply in the pinned session (with a
     short excerpt; `last_seen_seq` advances so it fires once);
   - `approval_waiting` — the worker is blocked on permission cards;
   - `worker_idle` — no activity for `--idle-minutes` (default 30).
   Task statuses on the board are updated to match
   (`working`/`waiting_approval`/`blocked`).
3. Enforce budgets (below). A goal that hits a limit becomes
   `budget_limited` and lands in the inbox for you.
4. If there are no events, stop — the orchestrator is not woken and no
   quota is spent. Otherwise events are grouped by goal and each goal
   gets its own context-isolated snapshot and decision round in its own
   orchestrator session. Drafting goals produce no events. An
   unparseable reply gets one repair round, then a Needs-You item.
5. Execute each decision's actions through policy (below), audit every
   executed/blocked action under its goal, store the decision summary
   in the goal's context packet, and count the round against that
   goal's budget only.

`--once` runs a single tick and prints its report as JSON
(`{paused, dry_run, events, actions_executed, actions_blocked, errors,
decision_round}`). `--dry-run` collects events and prints the snapshot
that *would* be sent, but sends nothing and spends no orchestrator
round. Ctrl-C stops the loop cleanly (exit 130); the board is saved
after every change, so rerunning resumes where it left off.

## Decision protocol

The orchestrator replies with **only** one JSON object:

```json
{"goal_id": "goal-1", "summary": "compressed state of this goal",
 "actions": [ … ]}
```

`goal_id` is mandatory and must match the goal whose events triggered
the round — a decision for the wrong goal is rejected before any action
runs. `summary` is mandatory too: it replaces the goal's stored context
summary. Actions that touch a task or account outside the decision's
goal are blocked in code; `create_task` is the one exception, and it may
only create inside the decision's goal (bringing a new account in is
fine, but if that worker already holds a pursuing task on another goal
the executed action carries a `worker_contention` warning, as does a
goal proposal card).

Allowed actions (anything else is rejected and sent back for repair):

| Action | Fields | Effect |
|---|---|---|
| `send_message` | `task_id`, `text` | Send `text` to that task's pinned account+session. Counts as a nudge. |
| `decide_approval` | `account_id`, `approval_id`, `decision` (`approve`/`deny`) | Decide a pending card — unless it is on the never-list (below). |
| `close_task` | `task_id`, `evidence`, optional `status` (`done`/`failed`) | Close the task. Evidence is mandatory. |
| `create_task` | `goal_id`, `account_id`, `title`, optional `session_id`, `initial_message` | Pin a new task to a worker; without `session_id` a new side chat is started there. |
| `ask_user` | `text`, optional `goal_id`, `task_id` | Put a question in the board inbox for you. |
| `noop` | — | Do nothing this round. |

Example:

```json
{"goal_id": "goal-1", "summary": "Numbers verified; draft in progress",
 "actions": [
  {"type": "close_task", "task_id": "task-1",
   "evidence": "Worker linked the final doc and tests pass (seq 42)"},
  {"type": "send_message", "task_id": "task-2",
   "text": "Please verify the numbers in section 2 and report evidence."},
  {"type": "ask_user", "goal_id": "goal-1",
   "text": "Two workers disagree on the deadline; which one wins?"}
]}
```

The orchestrator is told to reference only ids present in the snapshot
and never invent account or session ids. The watchdog validates again
in code before executing anything — the prompt is guidance, the checks
are the boundary.

## Policy: what code enforces

- **Never-list approvals.** Cards involving money, deletion, sending
  messages, or credentials are never decided by the orchestrator, even
  if it asks. The action is blocked, the card is handed to you via the
  board inbox, and you decide it in the app/TUI as usual. (This is the
  same never-list as per-account auto-approve; keep worker
  auto-approve at `safe` so routine read-only cards don't stall work.)
- **Cross-goal isolation.** A decision round is bound to one goal:
  wrong-`goal_id` decisions are rejected, and `send_message` /
  `close_task` / `decide_approval` / `ask_user` actions touching another
  goal's tasks or accounts are blocked and audited under the decision's
  goal. Budgets, quota thresholds, rounds and nudges are accounted per
  goal, never shared.
- **Budget.** Each goal caps how far the watchdog may go:
  `max_nudges` (default 20), `max_rounds` of orchestrator decisions
  (default 50), `max_minutes` wall-clock, and `quota_percent` of the
  orchestrator account's plan quota. Hitting any limit sets the goal
  `budget_limited`, stops its tasks, and adds an inbox item — it never
  silently keeps spending.
- **Dedupe.** The identical message to the same task is sent at most
  once per 24 h; an approval or idle task that already woke the
  orchestrator does not re-wake it every tick; a worker reply fires
  once (`last_seen_seq`). Combined with open-only snapshots, finished
  or already-handled work stays quiet.
- **Evidence-required closes.** No surface can close a task without
  evidence: not the CLI (`--evidence` is required), not MCP
  (`muse_task_update` refuses), not the orchestrator (`close_task`
  without evidence is invalid). "Done" always carries its proof.
- **Kill switch.** `muse orchestrate pause` stops the watchdog from
  sending or deciding anything (ticks report `paused`) until
  `muse orchestrate resume`. One goal can be paused on its own with
  `goal pause <id>`.
- **Dry-run.** `run --dry-run --once` shows the events and snapshot
  without sending, deciding, or spending an orchestrator round — use
  it before trusting a new goal.
- **Audit log.** Every goal/task change, decision round, and
  executed/blocked action is appended to
  `~/.config/muse-cli/orchestrator-audit.jsonl`. If you wonder why a
  worker got a message, the answer is in there.

## CLI

All subcommands print JSON. Board-only commands never connect to an
account; only `task add --new-chat` and `run` do. `muse orchestrate
--help` (and each subcommand's `--help`) has the full text.

```bash
# Goals
muse orchestrate goal add --title T --objective O [--criteria C] \
    [--orchestrator ACCOUNT] [--max-nudges N] [--max-rounds N] \
    [--max-minutes N] [--quota PERCENT]
muse orchestrate goal list [--status pursuing|paused|achieved|unmet|budget_limited]
muse orchestrate goal show ID          # goal + all its tasks
muse orchestrate goal pause ID         # pause one goal
muse orchestrate goal resume ID

# Tasks (pinned to one worker account + one side chat)
muse orchestrate task add --goal ID --account ID --title T --session SID
muse orchestrate task add --goal ID --account ID --title T --new-chat
muse orchestrate task list [--goal ID] [--open]
muse orchestrate task close ID --evidence E [--failed]

# Board / watchdog
muse orchestrate status                # paused, orchestrator, goal
                                       # counts, open tasks, inbox
muse orchestrate pause                 # global kill switch
muse orchestrate resume
muse orchestrate run [--dry-run] [--once] [--interval SECONDS] \
    [--idle-minutes N]
```

Notes:

- `--orchestrator ACCOUNT` is validated against the account registry
  (id or label; unknown accounts are a clear error listing the known
  ids) and makes that account the board's orchestrator. Worker
  `--account` is validated the same way.
- `task add` without `--session`/`--new-chat` is an error, never a
  main-chat fallback. Find a session id with
  `muse --account <worker> threads`.
- `goal list` includes `open_tasks`/`done_tasks` counts per goal.
- `status` works offline: no account connection, safe to script.

## TUI: the Orchestrator tab

The full-screen app has an **Orchestrator** tab showing the same board:
goals with their status and budget usage, open tasks pinned to their
worker account+session, the unresolved inbox (questions, budget stops,
never-list approvals handed to you), and whether the kill switch is on.
It is a view on the board file, so it stays correct whether the
watchdog, the CLI, or an MCP client made the last change. See
[docs/TUI.md](TUI.md).

### Chat with the orchestrator, proposals, and detail

The tab also has a chat with the orchestrator account, in the same
pinned session the watchdog uses for decision rounds. The bridge
(`orchestrate_chat`) filters that transcript back to a conversation:
watchdog decision/repair prompts and pure-JSON decisions are hidden,
your messages show without their board-context wrapper, and an
activity feed under the chat renders the audit log as short lines
("Sent to worker …", "Closed task … — evidence: …", "Asked you: …").
Viewing the chat never creates the session; the first message
(`orchestrate_chat_send`) does, pinning it on the board. Each message
you send is wrapped with a compact snapshot (pursuing goals and open
tasks only, plus the account id/label list), so the orchestrator
answers about the current board, not its memory of it.

Ask it to create a goal and it replies conversationally, ending with
one fenced proposal block:

````
```orchestrator-proposal {"goal": {"title": …, "objective": …,
"done_criteria": …}, "tasks": [{"account_id": …, "title": …,
"initial_message": …}]} ```
````

Nothing exists until you confirm the proposal card in the UI:
confirming (`create_goal_proposal`) creates the goal, starts a new
side chat per task on its worker account, pins the tasks, and sends
each initial message; dismissing retires that exact proposal (by the
sha256 of its canonical JSON) so it stops showing. The same surface
can pick the orchestrator account (changing it resets the pinned
session), add a goal or a task (existing session or new chat), edit a
goal's budget, and close a goal as achieved/unmet.

Goal, task, and worker rows open a detail view (`orchestrate_detail`):
the goal with its tasks, a task with its goal, its latest final worker
reply, and the worker's sessions (for pinning another task), or a
worker account with its tasks and sessions — each with the audit
activity filtered to just that goal, task, or account.

## MCP: board tools

`muse mcp` exposes the board to coding agents (13 tools total; see
[docs/MCP.md](MCP.md)):

- `muse_board` `{include_done?}` — paused, orchestrator account, goals,
  tasks (**open only** unless `include_done` is true) and the
  unresolved inbox, plus a compact summary. Read-only.
- `muse_task_update` `{task_id, status?, evidence?, note?}` — record
  progress, or close as `done`/`failed` (evidence required, refused
  without it).

The MCP server's instructions tell the connected agent the board is
the source of truth for multi-account goals — check `muse_board`
instead of guessing task state from transcripts. In demo mode
(`muse mcp --demo`) the board is a seeded in-memory one (one goal, one
open and one done task) and never touches the real board file.

## Try it: one goal, two workers

You need three registered accounts (`muse accounts list`): say
`personal` orchestrates, `work` and `research` work.

```bash
# 1. Create the goal, naming the orchestrator and a budget.
muse orchestrate goal add \
  --title "Ship the Q3 report" \
  --objective "Research the numbers, draft the report, verify every figure" \
  --criteria "Final doc linked; every number checked against source" \
  --orchestrator personal --max-nudges 40 --max-rounds 30 --quota 80
# → {"id": "goal-1", "status": "pursuing", …}

# 2. Pin one task per worker. --new-chat starts a side chat on the
#    worker; the task is pinned to it from then on.
muse orchestrate task add --goal goal-1 --account research \
  --title "Collect and verify the Q3 numbers" --new-chat
muse orchestrate task add --goal goal-1 --account work \
  --title "Draft the report from the verified numbers" --new-chat

# 3. Look at the board (no account connection needed).
muse orchestrate status
muse orchestrate goal show goal-1

# 4. Dry-run one tick: see the snapshot, send nothing.
muse orchestrate run --dry-run --once

# 5. Run the watchdog. Keep this machine on and awake; Ctrl-C stops.
muse orchestrate run

# 6. While it runs: watch the Orchestrator tab in `muse tui`, or
muse orchestrate status
muse orchestrate task list --open

# 7. Stop everything immediately if needed; resume when ready.
muse orchestrate pause
muse orchestrate resume

# 8. Close a task yourself when you have the proof (evidence required).
muse orchestrate task close task-1 \
  --evidence "Numbers verified against source, linked in chat seq 42"
```

The orchestrator wakes on worker replies, approval waits, and idle
workers; it nudges, creates follow-up tasks, closes finished ones with
evidence, and asks you (inbox) when it is stuck, over budget, or facing
a never-list approval.

## Limits

- **This machine must stay on.** The watchdog is a local process
  (`muse orchestrate run`, or the app while it is open). Closing the
  lid, sleeping, or quitting pauses coordination. The board is saved,
  so resuming is just running it again — but nothing coordinates while
  it is off. There is no cloud component.
- **Logins expire.** Worker and orchestrator accounts use the same
  saved browser logins as everything else. An expired cookie shows up
  as an offline/auth task and an inbox item, not silent failure;
  re-sign-in with `muse accounts login <id>` (or
  `muse accounts sync-chrome`) and the next tick picks it up.
- **The orchestrator spends quota.** Every decision round is a real
  message on the orchestrator account. Budgets (`--max-rounds`,
  `--quota`) exist for this; the watchdog only wakes it on events, but
  a chatty goal still costs. Pick an orchestrator account whose quota
  you are willing to spend on coordination.
- **Evidence is mandatory.** Tasks cannot be closed on a bare claim of
  done, by anyone. If a worker cannot produce proof, the task stays
  open (or closes as `failed` with the reason as evidence).
- **No native goal/cron creation in other accounts.** The board goal
  is local. The watchdog cannot create a native Goals-tab goal or a
  scheduled task inside a worker account by API; it can only ask that
  account's Muse in chat, like you would.
- **Approvals still reach humans.** Money/delete/send/credential
  cards are never auto-decided. A goal that needs one waits in the
  inbox until you decide it.

# MCP server: a coding agent manages your Muse accounts

`muse mcp` is a [Model Context Protocol](https://modelcontextprotocol.io)
server over stdio. Point a coding agent at it — Claude Code, Codex, Cursor,
OpenCode, or any MCP client — and that agent can manage **every** muse.ai
account you have registered: see accounts and chats, send messages as you,
wait for and read replies, decide approvals, and check usage. You stop
relaying messages account by account; the coding agent does it. It can
also read and update the orchestrator board (`muse_board`,
`muse_task_update`) — see [docs/ORCHESTRATOR.md](ORCHESTRATOR.md).

```bash
muse mcp          # real accounts (auto-imports Chrome profiles on start)
muse mcp --demo   # made-up demo accounts, no login, for trying it out
```

Stdout is protocol only (newline-delimited JSON-RPC 2.0); logs go to
stderr. The server is local: it runs as you, with your saved logins, and
never returns cookie or token values through any tool.

## Install into a coding agent

Claude Code:

```bash
claude mcp add muse -- muse mcp
```

Codex (`~/.codex/config.toml`):

```toml
[mcp_servers.muse]
command = "muse"
args = ["mcp"]
```

Cursor / OpenCode / other JSON-config clients:

```json
{
  "mcpServers": {
    "muse": { "command": "muse", "args": ["mcp"] }
  }
}
```

If `muse-cli` is not on the client's PATH, use the absolute path
(`which muse-cli`). Restart the client, then ask it e.g. *"check all my
Muse accounts and summarize anything waiting"*.

## Tools

Account arguments accept the account **id or label** (case-insensitive).
Chat arguments accept a `session_id` from `muse_chats`, a chat title, or
`"main"`; omitted means the main chat. Every tool returns
`structuredContent` plus a short text summary; failures come back as
`isError` with a clean message.

| Tool | What it does |
|---|---|
| `muse_status` | Every account at a glance: connection, working/thinking (with `working_since`), `activity`/`activity_label`, `last_activity_at`, unread, approvals waiting, usage %, plus working/approval/idle totals. The monitoring call. |
| `muse_accounts` | All accounts with id, label, identity, sign-in status, working/activity, pending approvals, auto-approve policy and the same totals. |
| `muse_sync_chrome` | Auto-import muse.ai logins from Chrome-family profiles (`dry_run` to preview). |
| `muse_chats` | One account's chats: session_id, title, pinned/archived, unread. |
| `muse_history` | Recent messages of a chat, with `seq` for `muse_wait_reply`. |
| `muse_send` | Send a message as you. `wait_reply_seconds` waits for the final reply and returns its text; on timeout returns `timed_out` + `after_seq` to keep waiting. |
| `muse_wait_reply` | Wait for the next final assistant message after `after_seq`. Includes pending approvals on timeout, since they often block the reply. |
| `muse_new_chat` | Start a side chat, returns its `session_id`. |
| `muse_approvals` | Pending permission approvals, one account or all. |
| `muse_approval_decide` | `approve` / `deny` one approval (least-privilege option first: one-time allow beats a permanent scope). |
| `muse_usage` | Plan usage/quota per account (percent used, `null` = unlimited, reset time). |
| `muse_board` | The orchestrator board: `paused` (kill switch), `orchestrator_account`, goals, tasks and the unresolved inbox. Tasks are pinned to one worker account + side-chat session; **open tasks only** by default (`include_done: true` also returns done/failed). Read-only. |
| `muse_task_update` | Update one board task: `status` (`open`/`working`/`waiting_approval`/`blocked`/`done`/`failed`), `note`, `evidence`. Closing as done/failed **requires evidence** and is refused without it. |

For multi-account goals the board is the source of truth, not any
transcript: the server instructions tell the connected agent to check
`muse_board` before guessing task state, and to close tasks only with
evidence via `muse_task_update`. Finished tasks are hidden by default
so they are never re-reported. With `--demo`, the board is a seeded
in-memory one (one goal, one open and one done task); the real board
file is never touched. Full design: [docs/ORCHESTRATOR.md](ORCHESTRATOR.md).

Account rows in `muse_status`/`muse_accounts` carry the bridge's
working/status fields: `working` (bool; `thinking` is its alias),
`working_since` and `last_activity_at` (epoch ms, null when none),
`activity` (`working`, `tool`, `browser`, `approval`, `idle`, `offline`,
`auth` or `connecting`), `activity_label`, `pending_approvals` (alias
`approvals`) and `unread`. `totals` adds `working`, `approval_accounts`
(accounts with a waiting approval; `approvals` is the total card count)
and `idle`, keeping `thinking` for compatibility. The text summary leads
with a totals line (`1 working · 1 approval · 1 idle`) and each account
line shows its activity label plus how long it has been working, e.g.
`Research (research): online, working 2m, unread 0, approvals 0`.

Requests run concurrently — a `muse_send` waiting minutes for a reply does
not block `muse_status` — while work for one account still serializes on
that account's runtime, exactly like the full-screen app. Sends keep the
bridge's reconnect/retry with duplicate protection.

A typical delegation loop for the coding agent:

1. `muse_status` — who is online, working (and for how long), idle, or
   blocked on an approval.
2. `muse_send` with `wait_reply_seconds: 180` per account that needs work.
3. `muse_approvals` + `muse_approval_decide` when a reply stalls.
4. `muse_history` to catch up on anything it did not send itself.

## Safety

This server gives the connected coding agent **your** power inside every
Muse account: it can read transcripts, send messages as you, and approve
permission cards. Treat it like handing over the app itself.

- Only connect agents you trust, on your own machine. There is no network
  listener and no auth token — stdio access *is* the credential.
- The server's instructions tell the agent never to approve money,
  deletion, outbound-message or credential cards without your explicit
  say-so, but that is guidance to the model, not a hard boundary. The
  hard boundary is the per-account auto-approve policy, which never
  covers those cards; keep it at `safe`
  (`muse-cli accounts auto-approve <id> safe`) so routine read-only cards
  do not stall delegated work, and dangerous ones still reach a human —
  you in the app, or the coding agent asking you first.
- Cookies and tokens are never exposed through tools, and tool results
  are scrubbed of credential-shaped fields before they leave the process.

## Protocol notes

Tools-only server, standard library only. It answers `initialize`
(protocol versions `2025-11-25`, `2025-06-18`, `2025-03-26`,
`2024-11-05`), `ping`, `tools/list`, `tools/call`, and empty
`resources/list` / `prompts/list` for clients that probe them.
Notifications are never answered. On stdin EOF the server gives in-flight
calls a short grace period, then exits.

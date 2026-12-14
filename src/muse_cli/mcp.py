"""MCP server: let another coding agent manage every muse.ai account.

`muse-cli mcp` speaks the Model Context Protocol over stdio (JSON-RPC 2.0,
newline-delimited) so Claude Code, Codex, Cursor, OpenCode and friends can
list accounts/chats, send messages as the user, wait for replies, decide
approvals and read usage across all registered accounts. It is a thin layer
over the same Supervisor the TUI bridge uses: one runtime per account,
connected and monitored in parallel, with the bridge's send retry and
duplicate protection underneath.

Implemented with the standard library only: a tools-only MCP server needs
initialize, ping, tools/list and tools/call, and hand-rolled JSON-RPC keeps
the install light and the behavior auditable. Stdout carries protocol only;
every log line goes to stderr. No tool ever returns cookie or token values.
"""
import json
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor

from . import __version__
from .bridge import BadRequest, Supervisor, isolate_stdout, log_exception

# Newest first. The client's version is echoed when we speak it, otherwise
# we answer with our newest and the client decides whether to continue.
PROTOCOL_VERSIONS = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")

INSTRUCTIONS = (
    "You manage the user's muse.ai accounts through these tools. Each "
    "account is a separate personal Muse with its own memory, chats, mail "
    "and approvals; never assume state carries between accounts. Start "
    "with muse_status or muse_accounts to see every account (working, "
    "activity and pending approvals included), then "
    "muse_send (with wait_reply_seconds) to message one and read its "
    "reply, muse_history to catch up, and muse_approvals when a reply "
    "seems blocked. Sending and approval decisions act as the user: only "
    "send what the user asked for, and never approve money, deletion, "
    "outbound-message or credential cards without the user's explicit "
    "say-so in this conversation. "
    "For multi-account goals, the orchestrator board is the source of "
    "truth, not any transcript: call muse_board to see goals and their "
    "open tasks (each pinned to one worker account and one side-chat "
    "session; finished tasks are not shown unless include_done is set), "
    "and muse_task_update to record progress or close a task — closing "
    "as done or failed requires evidence, never a bare claim. Do not "
    "guess task state from chat history when the board can tell you."
)

_ACCOUNT = {
    "type": "string",
    "description": "Account id or label, exactly as muse_accounts shows "
                   "(label matching is case-insensitive).",
}
_CHAT = {
    "type": "string",
    "description": "Chat session_id from muse_chats, a chat title, or "
                   "\"main\" for the main chat. Omit for the main chat.",
}


def _tool(name, title, description, properties, required=(),
          read_only=False, destructive=False):
    return {
        "name": name,
        "title": title,
        "description": description,
        "inputSchema": {
            "type": "object",
            "properties": properties,
            "required": list(required),
            "additionalProperties": False,
        },
        "annotations": {
            "title": title,
            "readOnlyHint": read_only,
            "destructiveHint": destructive,
            "idempotentHint": read_only,
            "openWorldHint": True,
        },
    }


TOOLS = [
    _tool("muse_status", "All accounts status",
          "Overview of every muse.ai account for monitoring: connection, "
          "working/thinking with working_since, activity/activity_label, "
          "last_activity_at, unread count, pending approvals, usage "
          "percent and auto-approve policy, plus working/approval/idle "
          "totals. Call this first, and to poll whether any account "
          "needs attention.",
          {}, read_only=True),
    _tool("muse_accounts", "List accounts",
          "List every registered muse.ai account with id, label, identity, "
          "sign-in status, connection, working/activity, unread, pending "
          "approvals and cached usage percent. Use the id or label in "
          "the other tools.",
          {}, read_only=True),
    _tool("muse_sync_chrome", "Auto-import Chrome accounts",
          "Scan Chrome-family browser profiles for muse.ai logins and "
          "import each as an account (refreshing cookies for accounts "
          "already known). Use when the user signed a new account into a "
          "Chrome profile. dry_run previews without writing.",
          {"dry_run": {"type": "boolean",
                       "description": "Preview only; change nothing."}}),
    _tool("muse_chats", "List chats",
          "List one account's chats (main chat first, then side chats) "
          "with session_id, title, pinned/archived and unread counts.",
          {"account": _ACCOUNT,
           "include_archived": {"type": "boolean",
                                "description": "Include archived chats."}},
          required=("account",), read_only=True),
    _tool("muse_history", "Read chat history",
          "Read recent messages of one chat on one account, oldest first. "
          "Each message has seq (pass the last seq as after_seq to "
          "muse_wait_reply), role, text and final flag.",
          {"account": _ACCOUNT, "chat": _CHAT,
           "limit": {"type": "integer", "minimum": 1, "maximum": 200,
                     "description": "Messages to return (default 40)."}},
          required=("account",), read_only=True),
    _tool("muse_send", "Send a message",
          "Send a message to one account's Muse as the user. With "
          "wait_reply_seconds > 0, waits for the assistant's final reply "
          "and returns its text; on timeout returns timed_out=true with "
          "after_seq so muse_wait_reply can continue waiting. This acts "
          "as the user inside that account — only send what they asked.",
          {"account": _ACCOUNT, "chat": _CHAT,
           "text": {"type": "string", "description": "Message text."},
           "wait_reply_seconds": {
               "type": "integer", "minimum": 0, "maximum": 3600,
               "description": "Wait this long for the reply "
                              "(default 0 = return once sent; 120 is a "
                              "good default when you need the answer)."}},
          required=("account", "text")),
    _tool("muse_wait_reply", "Wait for a reply",
          "Wait for the next final assistant message in a chat, after "
          "after_seq when given (otherwise after the newest message "
          "right now). Returns timed_out=true instead of erroring when "
          "nothing arrives in time; pending approvals are included "
          "because they often block the reply.",
          {"account": _ACCOUNT, "chat": _CHAT,
           "timeout_seconds": {"type": "integer", "minimum": 1,
                               "maximum": 3600,
                               "description": "Default 120."},
           "after_seq": {"type": "integer", "minimum": 0,
                         "description": "Only replies with seq greater "
                                        "than this count."}},
          required=("account",), read_only=True),
    _tool("muse_new_chat", "Start a new chat",
          "Start a new side chat on one account and return its "
          "session_id for muse_send/muse_history.",
          {"account": _ACCOUNT,
           "title": {"type": "string",
                     "description": "Optional chat title."}},
          required=("account",)),
    _tool("muse_approvals", "Pending approvals",
          "List pending permission approvals, for one account or all of "
          "them. Each row shows what the Muse wants to do and the "
          "decision options; decide with muse_approval_decide.",
          {"account": _ACCOUNT}, read_only=True),
    _tool("muse_approval_decide", "Decide an approval",
          "Approve or deny one pending approval on one account. This is "
          "an explicit decision as the user; the account's auto-approve "
          "policy is separate and never covers money/delete/send/"
          "credential cards. Do not approve such cards unless the user "
          "explicitly told you to in this conversation.",
          {"account": _ACCOUNT,
           "approval_id": {"type": "string",
                           "description": "id from muse_approvals."},
           "decision": {"type": "string", "enum": ["approve", "deny"]}},
          required=("account", "approval_id", "decision"),
          destructive=True),
    _tool("muse_usage", "Usage quota",
          "Plan usage/quota for one account, or every account when "
          "omitted: percent used (null = unlimited only when "
          "quota_known is true), plan, reset time, and safe error "
          "diagnostics when quota is unavailable.",
          {"account": _ACCOUNT}, read_only=True),
    _tool("muse_board", "Orchestrator board",
          "The orchestrator board, the source of truth for "
          "multi-account goals: paused (kill switch), "
          "orchestrator_account, goals, tasks and the unresolved "
          "inbox. Tasks are pinned to one worker account and one "
          "side-chat session each. By default only open tasks are "
          "returned — finished work is never re-reported; pass "
          "include_done=true to also see done/failed tasks. Check "
          "this before guessing task state from transcripts.",
          {"include_done": {"type": "boolean",
                            "description": "Also return done/failed "
                                           "tasks (default false: "
                                           "open tasks only)."}},
          read_only=True),
    _tool("muse_task_update", "Update a board task",
          "Record progress on one orchestrator-board task: set its "
          "status (open, working, waiting_approval, blocked, done, "
          "failed), attach a note, or record evidence. Closing as "
          "done or failed requires evidence — quote the proof (a "
          "result, a link, a test run), not a bare claim; without "
          "evidence the call is refused. Get task ids from muse_board.",
          {"task_id": {"type": "string",
                       "description": "Task id from muse_board."},
           "status": {"type": "string",
                      "enum": ["open", "working", "waiting_approval",
                               "blocked", "done", "failed"],
                      "description": "New task status."},
           "evidence": {"type": "string",
                        "description": "Proof for done/failed "
                                       "(required to close); may "
                                       "also be recorded early."},
           "note": {"type": "string",
                    "description": "Short progress note."}},
          required=("task_id",)),
]

_SECRET_KEYS = ("cookie", "token", "password", "secret", "authorization",
                "hatch_sess")


def _clean(value):
    """Drop anything credential-shaped before it leaves the process."""
    if isinstance(value, dict):
        return {k: _clean(v) for k, v in value.items()
                if not any(s in k.lower() for s in _SECRET_KEYS)}
    if isinstance(value, list):
        return [_clean(v) for v in value]
    return value


_ACTIVITY_LABELS = {
    "working": "working", "tool": "running tool",
    "browser": "browser task", "approval": "waiting approval",
    "idle": "idle", "offline": "offline", "auth": "sign-in needed",
    "connecting": "connecting",
}


def _pending(row):
    value = row.get("pending_approvals")
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        value = row.get("approvals")
    return int(value) if isinstance(value, (int, float)) \
        and not isinstance(value, bool) else 0


def _is_working(row):
    if isinstance(row.get("working"), bool):
        return row["working"]
    return bool(row.get("thinking")
                or row.get("activity") in ("working", "tool", "browser"))


def _is_idle(row):
    if row.get("activity") == "idle":
        return True
    return (row.get("connection") == "online" and not _is_working(row)
            and not _pending(row)
            and row.get("activity") not in ("approval", "tool", "browser",
                                            "working"))


def _activity_label(row):
    label = row.get("activity_label")
    if isinstance(label, str) and label:
        return label
    if row.get("activity") in _ACTIVITY_LABELS:
        return _ACTIVITY_LABELS[row["activity"]]
    connection = row.get("connection")
    if connection == "auth_needed":
        return "sign-in needed"
    if connection in ("offline", "connecting"):
        return connection
    if _pending(row):
        return "waiting approval"
    if _is_working(row):
        return "working"
    return "idle" if connection == "online" else (connection or "connecting")


def _working_duration(row, now_ms):
    since = row.get("working_since")
    if not _is_working(row) or not isinstance(since, (int, float)) \
            or isinstance(since, bool):
        return None
    seconds = max(0, int((now_ms - since) / 1000))
    if seconds < 60:
        return f"{seconds}s"
    minutes = seconds // 60
    if minutes < 60:
        return f"{minutes}m"
    hours, minutes = divmod(minutes, 60)
    if hours < 24:
        return f"{hours}h" + (f" {minutes}m" if minutes else "")
    days, hours = divmod(hours, 24)
    return f"{days}d" + (f" {hours}h" if hours else "")


def _totals(rows):
    return {
        "accounts": len(rows),
        "online": sum(1 for r in rows if r.get("connection") == "online"),
        "working": sum(1 for r in rows if _is_working(r)),
        # Kept for compatibility; thinking is an alias of working.
        "thinking": sum(1 for r in rows if (
            r["thinking"] if isinstance(r.get("thinking"), bool)
            else _is_working(r))),
        "approval_accounts": sum(1 for r in rows if _pending(r)),
        "approvals": sum(_pending(r) for r in rows),
        "unread": sum(r.get("unread") or 0 for r in rows),
        "idle": sum(1 for r in rows if _is_idle(r)),
    }


def _totals_line(totals):
    return (f"{totals['working']} working · "
            f"{totals['approval_accounts']} approval · "
            f"{totals['idle']} idle")


def _account_line(row, now_ms, include_status=False):
    duration = _working_duration(row, now_ms)
    activity = _activity_label(row) + (f" {duration}" if duration else "")
    head = f"{row.get('label')} ({row.get('id')}"
    if include_status:
        head += f", {row.get('status')}"
    return (f"{head}): {row.get('connection')}, {activity}"
            f", unread {row.get('unread') or 0}"
            f", approvals {_pending(row)}"
            + (f", usage {row['usage_percent']}%"
               if row.get("usage_percent") is not None else ""))


class ToolError(Exception):
    pass


def _demo_board(board_cls):
    """A minimal in-memory board for `muse mcp --demo`: one goal with
    an open task and a done one, so muse_board's open-only default is
    visible. Never touches the real board file or muse.ai."""
    board = board_cls(path=None)
    goal = board.add_goal(
        "Demo goal", "Show how the orchestrator board tracks work",
        done_criteria="Open task closed with evidence",
        orchestrator_account="personal")
    board.set_orchestrator("personal")
    board.add_task(goal["id"], "work", "demo-session-work",
                   "Draft the demo summary")
    done = board.add_task(goal["id"], "research", "demo-session-research",
                          "Collect the demo numbers")
    board.close_task(done["id"], "Numbers collected in the demo chat",
                     status="done")
    return board


class McpServer:
    """Tools over a bridge Supervisor; transport-agnostic and testable."""

    def __init__(self, supervisor, poll_seconds=2.0, clock=time.monotonic,
                 sleep=time.sleep, wall=time.time, board=None):
        self.sup = supervisor
        self.poll_seconds = poll_seconds
        self.clock = clock
        self.sleep = sleep
        self.wall = wall
        # Injected board (tests, embedding); None means the real board
        # under the CLI config dir, or a seeded in-memory one in demo.
        self._injected_board = board
        self._demo_board = None
        self._tools = {t["name"]: t for t in TOOLS}

    def _board(self):
        """The orchestrator board; imported lazily to avoid a cycle
        (orchestrator imports the bridge, the bridge imports the CLI).

        A fresh Board per call for real accounts: the board file is
        shared with the CLI and the watchdog, so a cached copy would
        go stale and could overwrite their updates. The demo board is
        in-memory and must persist across calls, so it is cached.
        """
        if self._injected_board is not None:
            return self._injected_board
        from .orchestrator import Board
        if getattr(self.sup, "demo", False) is True:
            if self._demo_board is None:
                self._demo_board = _demo_board(Board)
            return self._demo_board
        from . import cli
        return Board(cli.CONFIG_DIR)

    # -- account / chat resolution -------------------------------------

    def _accounts(self):
        return self.sup.dispatch("accounts", {})

    def _resolve_account(self, wanted):
        if not isinstance(wanted, str) or not wanted.strip():
            raise ToolError("'account' must be an account id or label")
        rows = self._accounts()["accounts"]
        for row in rows:
            if row.get("id") == wanted:
                return row
        lowered = wanted.strip().lower()
        matches = [r for r in rows
                   if (r.get("label") or "").lower() == lowered
                   or (r.get("identity_name") or "").lower() == lowered]
        if len(matches) == 1:
            return matches[0]
        if len(matches) > 1:
            raise ToolError(
                f"account '{wanted}' is ambiguous; use an id: "
                + ", ".join(r["id"] for r in matches))
        known = ", ".join(f"{r['id']} ({r.get('label')})" for r in rows)
        raise ToolError(f"unknown account '{wanted}' (known: {known})")

    def _resolve_chat(self, account_id, chat):
        """(session_id, title); session_id None is the main chat."""
        if chat is None or (isinstance(chat, str)
                            and chat.strip().lower() in ("", "main",
                                                         "main chat")):
            return None, "main chat"
        if not isinstance(chat, str):
            raise ToolError("'chat' must be a session_id, title or \"main\"")
        sessions = self.sup.dispatch(
            "sessions", {"account_id": account_id, "archived": True}
        )["sessions"]
        for row in sessions:
            if row.get("session_id") == chat:
                return chat, row.get("title")
        lowered = chat.strip().lower()
        matches = [r for r in sessions
                   if (r.get("title") or "").lower() == lowered]
        if len(matches) == 1:
            return matches[0].get("session_id"), matches[0].get("title")
        if len(matches) > 1:
            raise ToolError(f"chat title '{chat}' is ambiguous; use a "
                            "session_id from muse_chats")
        raise ToolError(f"unknown chat '{chat}' on this account; "
                        "list chats with muse_chats")

    def _open(self, account_id, session_id, title, limit=40):
        return self.sup.dispatch("open", {
            "account_id": account_id, "session_id": session_id,
            "title": title, "limit": limit})

    @staticmethod
    def _message(row):
        return {k: row.get(k) for k in
                ("seq", "id", "role", "text", "at_ms", "final", "push",
                 "files", "choices") if row.get(k) not in (None, [], False)
                or k in ("seq", "role", "text", "final")}

    # -- tools ----------------------------------------------------------

    def call_tool(self, name, args):
        """(structured, summary_text); raises ToolError on failure."""
        if name not in self._tools:
            raise ToolError(f"unknown tool '{name}'")
        if args is None:
            args = {}
        if not isinstance(args, dict):
            raise ToolError("tool arguments must be an object")
        allowed = set(self._tools[name]["inputSchema"]["properties"])
        unknown = set(args) - allowed
        if unknown:
            raise ToolError(f"unknown argument(s): {', '.join(sorted(unknown))}")
        for key in self._tools[name]["inputSchema"]["required"]:
            if args.get(key) is None:
                raise ToolError(f"'{key}' is required")
        handler = getattr(self, "_t_" + name.removeprefix("muse_"))
        try:
            structured, summary = handler(args)
        except ToolError:
            raise
        except Exception as e:
            raise ToolError(str(e) or type(e).__name__) from None
        return _clean(structured), summary

    def _t_status(self, args):
        data = self._accounts()
        rows = data["accounts"]
        totals = _totals(rows)
        now_ms = int(self.wall() * 1000)
        lines = [_account_line(r, now_ms) for r in rows]
        return ({"accounts": rows,
                 "active_account_id": data.get("active_account_id"),
                 "totals": totals},
                f"{totals['accounts']} account(s), {totals['online']} "
                f"online, {totals['approvals']} approval(s) waiting.\n"
                f"{_totals_line(totals)}\n"
                + "\n".join(lines))

    def _t_accounts(self, args):
        data = self._accounts()
        rows = data["accounts"]
        totals = _totals(rows)
        now_ms = int(self.wall() * 1000)
        lines = [_account_line(r, now_ms, include_status=True)
                 for r in rows]
        return ({**data, "totals": totals},
                f"{len(rows)} account(s):\n{_totals_line(totals)}\n"
                + "\n".join(lines))

    def _t_sync_chrome(self, args):
        dry = args.get("dry_run", False)
        if not isinstance(dry, bool):
            raise ToolError("'dry_run' must be a boolean")
        result = self.sup.dispatch("accounts_sync_chrome",
                                   {"dry_run": dry})
        summary = result.get("summary") or {}
        counts = {k: len(summary.get(k) or [])
                  for k in ("imported", "updated", "skipped")}
        return ({"summary": summary, "accounts": result.get("accounts"),
                 "dry_run": dry},
                f"Chrome sync{' (dry run)' if dry else ''}: imported "
                f"{counts['imported']}, updated {counts['updated']}, "
                f"skipped {counts['skipped']}.")

    def _t_chats(self, args):
        acct = self._resolve_account(args["account"])
        archived = args.get("include_archived", False)
        if not isinstance(archived, bool):
            raise ToolError("'include_archived' must be a boolean")
        result = self.sup.dispatch("sessions", {
            "account_id": acct["id"], "archived": archived})
        sessions = result["sessions"]
        return ({"account": acct, "chats": sessions},
                f"{len(sessions)} chat(s) on {acct.get('label')}: "
                + "; ".join(f"{s.get('title')} "
                            f"[{s.get('session_id') or 'main'}]"
                            for s in sessions))

    def _history(self, account_id, session_id, title, limit):
        opened = self._open(account_id, session_id, title, limit)
        return opened.get("chat") or {"session_id": session_id,
                                      "title": title}, \
            [self._message(m) for m in opened.get("messages") or []]

    def _t_history(self, args):
        acct = self._resolve_account(args["account"])
        session_id, title = self._resolve_chat(acct["id"], args.get("chat"))
        limit = args.get("limit", 40)
        if isinstance(limit, bool) or not isinstance(limit, int) \
                or not 1 <= limit <= 200:
            raise ToolError("'limit' must be an integer from 1 to 200")
        chat, messages = self._history(acct["id"], session_id, title, limit)
        last = messages[-1] if messages else None
        return ({"account": acct, "chat": chat, "messages": messages},
                f"{len(messages)} message(s) in {chat.get('title')} on "
                f"{acct.get('label')}"
                + (f"; last seq {last['seq']} ({last['role']})."
                   if last else "."))

    def _wait_reply(self, acct, session_id, title, after_seq, timeout):
        """Poll history for a final assistant message past after_seq."""
        deadline = self.clock() + timeout
        latest = None
        while True:
            _chat, messages = self._history(acct["id"], session_id, title, 40)
            for m in messages:
                if (m.get("seq") or 0) <= after_seq:
                    continue
                if m.get("role") != "assistant":
                    continue
                latest = m
                if m.get("final") and (m.get("text") or m.get("files")):
                    return {"timed_out": False, "reply": m,
                            "after_seq": m["seq"]}
            remaining = deadline - self.clock()
            if remaining <= 0:
                pending = []
                try:
                    pending = self.sup.dispatch(
                        "approvals", {"account_id": acct["id"]})["pending"]
                except Exception:
                    pass
                return {"timed_out": True, "reply": latest,
                        "after_seq": after_seq,
                        "pending_approvals": pending}
            self.sleep(min(self.poll_seconds, remaining))

    def _t_send(self, args):
        acct = self._resolve_account(args["account"])
        text = args["text"]
        if not isinstance(text, str) or not text.strip():
            raise ToolError("'text' must be a non-empty string")
        wait = args.get("wait_reply_seconds", 0)
        if isinstance(wait, bool) or not isinstance(wait, int) \
                or not 0 <= wait <= 3600:
            raise ToolError("'wait_reply_seconds' must be an integer "
                            "from 0 to 3600")
        session_id, title = self._resolve_chat(acct["id"], args.get("chat"))
        # Open first so the send lands in the requested chat, not
        # whichever chat this account last had open.
        self._open(acct["id"], session_id, title, 1)
        sent = self.sup.dispatch("send", {"account_id": acct["id"],
                                          "text": text})
        baseline = sent.get("baseline") or 0
        result = {"account": acct,
                  "chat": {"session_id": session_id, "title": title},
                  "sent": True, "after_seq": baseline}
        if not wait:
            return result, (f"Sent to {acct.get('label')} "
                            f"({title}); after_seq={baseline}.")
        waited = self._wait_reply(acct, session_id, title, baseline, wait)
        result.update(waited)
        if waited["timed_out"]:
            return result, (f"Sent to {acct.get('label')}, but no final "
                            f"reply within {wait}s; continue with "
                            f"muse_wait_reply after_seq={baseline}.")
        reply = waited["reply"]
        return result, (f"{acct.get('label')} replied:\n"
                        f"{reply.get('text') or ''}")

    def _t_wait_reply(self, args):
        acct = self._resolve_account(args["account"])
        timeout = args.get("timeout_seconds", 120)
        if isinstance(timeout, bool) or not isinstance(timeout, int) \
                or not 1 <= timeout <= 3600:
            raise ToolError("'timeout_seconds' must be an integer "
                            "from 1 to 3600")
        after = args.get("after_seq")
        if after is not None and (isinstance(after, bool)
                                  or not isinstance(after, int)
                                  or after < 0):
            raise ToolError("'after_seq' must be a non-negative integer")
        session_id, title = self._resolve_chat(acct["id"], args.get("chat"))
        if after is None:
            _chat, messages = self._history(acct["id"], session_id, title, 40)
            after = max([m.get("seq") or 0 for m in messages] or [0])
        waited = self._wait_reply(acct, session_id, title, after, timeout)
        result = {"account": acct,
                  "chat": {"session_id": session_id, "title": title},
                  **waited}
        if waited["timed_out"]:
            return result, (f"No final reply from {acct.get('label')} "
                            f"within {timeout}s "
                            f"({len(waited['pending_approvals'])} approval(s) "
                            "pending).")
        return result, (f"{acct.get('label')} replied:\n"
                        f"{waited['reply'].get('text') or ''}")

    def _t_new_chat(self, args):
        acct = self._resolve_account(args["account"])
        title = args.get("title")
        if title is not None and not isinstance(title, str):
            raise ToolError("'title' must be a string")
        result = self.sup.dispatch("new_chat", {
            "account_id": acct["id"], "title": title})
        chat = result.get("chat") or {}
        if title and chat.get("session_id") and chat.get("title") != title:
            try:
                self.sup.dispatch("session_op", {
                    "account_id": acct["id"], "op": "rename",
                    "session_id": chat["session_id"], "title": title})
                chat = {**chat, "title": title}
            except Exception:
                pass  # the chat exists; its title is cosmetic
        return ({"account": acct, "chat": chat},
                f"New chat on {acct.get('label')}: {chat.get('title')} "
                f"[{chat.get('session_id')}].")

    def _approvals_for(self, acct):
        result = self.sup.dispatch("approvals",
                                   {"account_id": acct["id"]})
        return [{**row, "account_id": acct["id"],
                 "account_label": acct.get("label")}
                for row in result.get("pending") or []]

    def _t_approvals(self, args):
        if args.get("account"):
            accounts = [self._resolve_account(args["account"])]
        else:
            accounts = self._accounts()["accounts"]
        pending, errors = [], []
        with ThreadPoolExecutor(max_workers=min(8, len(accounts) or 1)) as ex:
            futures = {ex.submit(self._approvals_for, a): a for a in accounts}
            for future, acct in futures.items():
                try:
                    pending.extend(future.result())
                except Exception as e:
                    errors.append({"account_id": acct["id"],
                                   "error": str(e)})
        lines = [f"{r['account_label']}: {r.get('title')} "
                 f"[{r.get('id')}]" for r in pending]
        return ({"pending": pending, "errors": errors},
                f"{len(pending)} approval(s) waiting."
                + ("\n" + "\n".join(lines) if lines else ""))

    def _t_approval_decide(self, args):
        acct = self._resolve_account(args["account"])
        decision = args["decision"]
        if decision not in ("approve", "deny"):
            raise ToolError("'decision' must be \"approve\" or \"deny\"")
        pending = self._approvals_for(acct)
        row = next((r for r in pending if r.get("id") == args["approval_id"]),
                   None)
        if row is None:
            raise ToolError("that approval is no longer waiting on "
                            f"{acct.get('label')}; refresh muse_approvals")
        options = row.get("options") or []
        if decision == "approve":
            # Least privilege first: a one-time allow beats a permanent
            # scope, even for an explicit decision.
            option = next((o for o in options
                           if o.get("kind") in ("allow_once", "allow")), None) \
                or next((o for o in options
                         if str(o.get("kind", "")).startswith("allow")), None)
        else:
            option = next((o for o in options
                           if o.get("kind") in ("deny", "reject")), None)
        if option is None:
            raise ToolError(f"approval offers no {decision} option: "
                            + ", ".join(str(o.get("kind")) for o in options))
        params = {"account_id": acct["id"], "id": row["id"],
                  "decision": option["kind"],
                  "revision": row.get("revision")}
        if option.get("scope"):
            params["scope"] = option["scope"]
        self.sup.dispatch("approval_decide", params)
        return ({"account": acct, "approval_id": row["id"],
                 "decision": decision, "option": option, "ok": True},
                f"{decision.capitalize()}d on {acct.get('label')}: "
                f"{row.get('title')}")

    def _t_usage(self, args):
        if args.get("account"):
            accounts = [self._resolve_account(args["account"])]
        else:
            accounts = self._accounts()["accounts"]

        def fetch(acct):
            row = self.sup.dispatch("account_usage",
                                    {"account_id": acct["id"]})
            return {"account_id": acct["id"], "label": acct.get("label"),
                    "usage": row.get("usage"), "error": row.get("error"),
                    "error_code": row.get("error_code"),
                    "error_status": row.get("error_status"),
                    "error_stage": row.get("error_stage"),
                    "error_reason": row.get("error_reason"),
                    "diagnostics": row.get("diagnostics")}

        with ThreadPoolExecutor(max_workers=min(8, len(accounts) or 1)) as ex:
            rows = list(ex.map(fetch, accounts))
        lines = []
        for r in rows:
            usage = r.get("usage") or {}
            percent = usage.get("percent_used")
            if percent is not None:
                detail = f"{percent}% used"
            elif usage and usage.get("quota_known") is not False \
                    and not r.get("error"):
                detail = "unlimited"
            elif usage:
                plan = usage.get("plan")
                detail = (f"{plan} · quota unavailable" if plan
                          else "quota unavailable")
                if r.get("error_code"):
                    detail += f" ({r['error_code']})"
            else:
                detail = f"error: {r.get('error')}"
            lines.append(f"{r['label']}: {detail}")
        return {"usage": rows}, "\n".join(lines) or "No accounts."

    def _t_board(self, args):
        include_done = args.get("include_done", False)
        if not isinstance(include_done, bool):
            raise ToolError("'include_done' must be a boolean")
        board = self._board()
        public = board.public()
        goals = board.list_goals()
        # Open tasks only by default: a finished task must never be
        # re-reported (or nudged) just because it is still on record.
        tasks = board.list_tasks(open_only=not include_done)
        inbox = board.list_inbox(unresolved_only=True)
        open_tasks = [t for t in tasks
                      if t.get("status") not in ("done", "failed")]
        lines = [
            f"Board {'PAUSED (kill switch on)' if public.get('paused') else 'running'}; "
            f"orchestrator: {public.get('orchestrator_account') or 'not set'}; "
            f"{len(goals)} goal(s), {len(open_tasks)} open task(s), "
            f"{len(inbox)} unresolved inbox item(s)."]
        for goal in goals:
            mine = [t for t in open_tasks
                    if t.get("goal_id") == goal.get("id")]
            lines.append(f"- goal {goal.get('id')} [{goal.get('status')}] "
                         f"{goal.get('title')}: {len(mine)} open task(s)")
            for task in mine:
                lines.append(
                    f"  - task {task.get('id')} [{task.get('status')}] "
                    f"{task.get('title')} "
                    f"({task.get('account_id')}/{task.get('session_id')})")
        if not goals:
            lines.append("No goals yet; add one with "
                         "`muse orchestrate goal add`.")
        return ({"paused": bool(public.get("paused")),
                 "orchestrator_account":
                     public.get("orchestrator_account"),
                 "orchestrator_session_id":
                     public.get("orchestrator_session_id"),
                 "goals": goals, "tasks": tasks, "inbox": inbox},
                "\n".join(lines))

    def _t_task_update(self, args):
        task_id = args["task_id"]
        if not isinstance(task_id, str) or not task_id.strip():
            raise ToolError("'task_id' must be a task id from muse_board")
        task_id = task_id.strip()
        status = args.get("status")
        if status is not None and status not in (
                "open", "working", "waiting_approval", "blocked",
                "done", "failed"):
            raise ToolError("'status' must be one of: open, working, "
                            "waiting_approval, blocked, done, failed")
        evidence = args.get("evidence")
        note = args.get("note")
        for key, value in (("evidence", evidence), ("note", note)):
            if value is not None and not isinstance(value, str):
                raise ToolError(f"'{key}' must be a string")
        if status is None and evidence is None and note is None:
            raise ToolError("nothing to update: pass status, evidence "
                            "and/or note")
        board = self._board()
        if status in ("done", "failed"):
            if not evidence or not evidence.strip():
                raise ToolError(
                    f"closing task {task_id} as {status} requires "
                    "evidence: quote the proof (a result, a link, a "
                    "test run), not a bare claim")
            task = board.close_task(task_id, evidence.strip(),
                                    status=status)
            if note is not None:
                task = board.update_task(task_id, note=note) or task
        else:
            fields = {}
            if status is not None:
                fields["status"] = status
            if evidence is not None:
                fields["evidence"] = evidence
            if note is not None:
                fields["note"] = note
            task = board.update_task(task_id, **fields)
        task = task or board.get_task(task_id)
        summary = (f"Task {task.get('id')} [{task.get('status')}] "
                   f"{task.get('title')}")
        if task.get("evidence"):
            summary += f"\nEvidence: {task['evidence']}"
        if task.get("note"):
            summary += f"\nNote: {task['note']}"
        return {"task": task}, summary

    # -- JSON-RPC -------------------------------------------------------

    def handle(self, message):
        """One JSON-RPC message in, response dict or None out."""
        if isinstance(message, list):  # older clients may batch
            if not message:
                return _rpc_error(None, -32600, "empty batch")
            replies = [r for r in (self.handle(m) for m in message)
                       if r is not None]
            return replies or None
        if not isinstance(message, dict) \
                or message.get("jsonrpc") != "2.0" \
                or not isinstance(message.get("method"), str):
            rid = message.get("id") if isinstance(message, dict) else None
            return _rpc_error(rid, -32600, "invalid request")
        method, rid = message["method"], message.get("id")
        params = message.get("params") or {}
        if not isinstance(params, dict):
            return _rpc_error(rid, -32602, "params must be an object")
        if rid is None:  # notification: never answered
            return None
        try:
            if method == "initialize":
                wanted = params.get("protocolVersion")
                version = wanted if wanted in PROTOCOL_VERSIONS \
                    else PROTOCOL_VERSIONS[0]
                result = {
                    "protocolVersion": version,
                    "capabilities": {"tools": {"listChanged": False}},
                    "serverInfo": {"name": "muse-cli",
                                   "title": "Muse accounts",
                                   "version": __version__},
                    "instructions": INSTRUCTIONS,
                }
            elif method == "ping":
                result = {}
            elif method == "tools/list":
                result = {"tools": TOOLS}
            elif method == "tools/call":
                result = self._call(params)
            elif method == "resources/list":
                result = {"resources": []}
            elif method == "prompts/list":
                result = {"prompts": []}
            else:
                return _rpc_error(rid, -32601,
                                  f"method not found: {method}")
        except ToolError as e:
            return _rpc_error(rid, -32602, str(e))
        except Exception as e:
            log_exception(f"mcp {method} failed", e)
            return _rpc_error(rid, -32603, str(e) or type(e).__name__)
        return {"jsonrpc": "2.0", "id": rid, "result": result}

    def _call(self, params):
        name = params.get("name")
        if not isinstance(name, str) or name not in self._tools:
            raise ToolError(f"unknown tool '{name}'")
        try:
            structured, summary = self.call_tool(
                name, params.get("arguments"))
        except ToolError as e:
            return {"content": [{"type": "text", "text": str(e)}],
                    "structuredContent": {"error": {"message": str(e)}},
                    "isError": True}
        return {"content": [{"type": "text", "text": summary}],
                "structuredContent": structured,
                "isError": False}


def _rpc_error(rid, code, message):
    return {"jsonrpc": "2.0", "id": rid,
            "error": {"code": code, "message": message}}


def serve(server, stdin, stdout):
    """Stdio transport: newline-delimited JSON-RPC, thread per request.

    A muse_send waiting minutes for a reply must not block muse_status
    for the other accounts, so requests run concurrently and responses
    may arrive out of order (clients match by id). Per-account work
    still serializes on each runtime's queue inside the supervisor.
    """
    write_lock = threading.Lock()
    workers = []
    workers_lock = threading.Lock()

    def send(payload):
        line = json.dumps(payload, ensure_ascii=False,
                          separators=(",", ":"), default=str)
        with write_lock:
            stdout.write(line + "\n")
            stdout.flush()

    def run(message):
        try:
            reply = server.handle(message)
        except BaseException as e:
            log_exception("mcp request failed", e)
            rid = message.get("id") if isinstance(message, dict) else None
            reply = _rpc_error(rid, -32603, str(e) or type(e).__name__) \
                if rid is not None else None
        if reply is not None:
            try:
                send(reply)
            except (BrokenPipeError, OSError):
                pass

    for raw in stdin:
        raw = raw.strip()
        if not raw:
            continue
        try:
            message = json.loads(raw)
        except ValueError as e:
            send(_rpc_error(None, -32700, f"parse error: {e}"))
            continue
        thread = threading.Thread(target=run, args=(message,),
                                  daemon=True, name="muse-mcp-request")
        with workers_lock:
            workers[:] = [t for t in workers if t.is_alive()]
            workers.append(thread)
        thread.start()
    # EOF: the client is gone; give in-flight calls a brief grace so a
    # send already dispatched can land, then let the process exit.
    deadline = time.monotonic() + 5
    for thread in workers:
        thread.join(timeout=max(0, deadline - time.monotonic()))


def main(demo=False):
    """Run the MCP server on stdio until the client closes stdin."""
    protocol_stdout = isolate_stdout()  # stray prints go to stderr
    print(f"muse-cli mcp: serving {len(TOOLS)} tools over stdio"
          + (" (demo accounts)" if demo else ""), file=sys.stderr,
          flush=True)

    def emit(name, data):
        # Account events are for the TUI; here they are operator log.
        if name in ("log", "accounts_updated", "auto_approved"):
            print(f"muse-cli mcp: {name}: {data}", file=sys.stderr,
                  flush=True)

    supervisor = Supervisor(emit, demo=demo)
    try:
        serve(McpServer(supervisor), sys.stdin, protocol_stdout)
    finally:
        supervisor.close()
        try:
            protocol_stdout.close()
        except OSError:
            pass

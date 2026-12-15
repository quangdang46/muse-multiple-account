"""JSON-lines bridge between the full-screen app and the gateway.

Run as `python -m muse_cli.bridge [--demo]`. The app (muse_cli/tui) spawns it
and talks to it over pipes; docs/TUI.md is the protocol.
"""
import argparse
import base64
import binascii
import contextlib
import importlib
import io
import json
import os
import queue
import re
import sys
import threading
import time
import traceback

from . import (__version__, accounts as account_store, audio, browsers,
               build_stamp, cli, export as chat_export, extras, media,
               usage as usage_store)
from .chat import QUIET, WAIT, is_not_found, load_state, save_state
from .dictation import Dictation, DictationError, card_recorder
from .gateway import (AuthError, GatewayError, TransientError, fetch_voyager_token,
                      is_transient, load_cookies)
from .orchestrator import (Board, BoardError, activity_text, parse_proposal,
                           proposal_hash, validate_proposal)
from .voice_call import VoiceCall, VoiceCallError, VoiceGateway, cosmos_call


def _reload_media():
    # media.py was imported without aiortc, so its tracks are not real ones.
    importlib.invalidate_caches()
    importlib.reload(media)
    ice_tcp = sys.modules.get("muse_cli.ice_tcp")
    if ice_tcp is not None:
        importlib.reload(ice_tcp)

SEND_POLL = 1      # seconds between history reads from `send` until `idle`
WORKING_POLL = 2   # tracked-chat history cadence while it is working
IDLE_POLL = 4      # tracked-chat history cadence while idle (focused;
                   # background doubles it, see interval())
UNREAD_POLL = 15   # seconds between unread-count reads while online
# The realtime signal is chat.subscribe: agent.status activity_code
# "working" (the web app's "is working"), task.status, sessions.updated
# and approvals.snapshot arrive as they happen on the multiplexed
# gateway socket. sessions.list remains the account-wide fallback for
# work the subscription does not name (side chats): 3 s for every
# account, focused or background, is one small call per gateway, and a
# history probe follows only for sessions whose fingerprint changed.
SESSIONS_POLL = 3  # seconds between sessions.list reads while online
# approvals.snapshot pushes trigger an immediate read; this poll is the
# fallback when the subscription is down. egress.approvals is large, so
# background accounts read it at half this cadence.
APPROVAL_POLL = 3  # seconds between sentinel approval reads while online
POLL_LIMIT = 40    # events per poll; a tool/card burst can pass 20 in 16 s
WORKING_REPROBE = 3     # re-read a working non-tracked chat this often (s),
                        # in case sessions.list stops changing before it ends
WORKING_GRACE_MS = 120_000       # keep working this long after the last
                                 # draft/card evidence if the newest user
                                 # message still has no final reply and the
                                 # evidence merely slid out of the window
WORKING_ACTIVITY_FRESH_MS = 45 * 60_000  # draft/card/unanswered evidence
                                 # with no changed activity for longer than
                                 # this is abandoned/unknown, not work in
                                 # flight. Repeatedly observing the same
                                 # evidence (or a fresh sessions.updated_at
                                 # from a title/read change) does not
                                 # refresh it; genuinely fresh activity in
                                 # a turn older than this still counts, and
                                 # its since_ms stays the actual turn start.
WORKING_PROBE_RECENT_MS = WORKING_ACTIVITY_FRESH_MS  # at first sight, probe
                                 # sessions updated within this window
IDENTITY_TTL = 300  # seconds a fetched identity stays fresh for `connect`
HISTORY_CACHE_MAX = 1000  # events kept per chat for instant account switches
FAILS_OFFLINE = 3  # poll failures in a row before going offline
SEND_RETRIES = 2   # reconnect+retry attempts after a transient send failure
SEND_BACKOFF = (0.5, 1.5)  # seconds between send attempts
KEEPALIVE_IDLE = 45  # reconnect proactively after this long with no traffic
BACKOFF_MAX = 60
DOWNLOADS = os.path.join("~", "Downloads", "muse")

METHODS = ("connect", "accounts", "account_check", "account_add", "account_remove", "account_rename", "account_auto_approve", "account_usage", "accounts_sync_chrome", "account_refresh", "login", "login_profiles", "login_profiles_list", "login_profile_import", "login_profile_open", "login_profile_open_cancel", "login_profile_cancel", "sessions", "open", "history", "send", "new_chat",
           "session_op", "status", "feed", "feed_react", "goals", "goal", "ideas", "idea",
           "idea_exec", "tasks", "task_runs", "task_pause", "task_resume", "email", "email_thread",
           "files", "download", "export_chat", "image_preview", "approvals", "approval_decide", "dictation_start", "dictation_stop",
           "voice_call_start", "voice_call_stop", "orchestrate_board",
           "orchestrate_action", "orchestrate_chat", "orchestrate_chat_send",
           "orchestrate_detail", "ping", "shutdown")
SESSION_OPS = ("rename", "pin", "unpin", "archive", "unarchive", "delete")
REACTIONS = ("like", "love", "dislike")
FILE_KEYS = ("seq", "message_id", "path", "kind", "mime", "label", "byte_len")
# Pasted/dropped images ride chat.stream as attachment items ahead of the
# text item ({type, mime_type, data_base64, filename}); the server caps a
# file at 10 MB, the same limit the phone/web upload path enforces.
ATTACH_MAX_BYTES = 10 * 1024 * 1024
ATTACH_MAX_COUNT = 4
ATTACH_MIMES = ("image/png", "image/jpeg", "image/gif", "image/webp")

ACTIVITY_LABELS = {
    "working": "working",
    "tool": "running tool",
    "browser": "browser task",
    "approval": "waiting approval",
    "idle": "idle",
    "offline": "offline",
    "auth": "sign-in needed",
    "connecting": "connecting",
}
_CARD_TERMINAL = {
    "completed", "complete", "done", "stopped", "failed", "failure",
    "error", "cancelled", "canceled", "succeeded", "success", "finished",
    "idle", "aborted", "denied", "expired",
}
_CARD_ACTIVE = {
    "running", "in_progress", "pending", "queued", "active", "started",
    "starting", "working", "thinking", "browsing", "executing",
    "processing", "waiting", "in_flight", "streaming",
}
# Assistant message statuses that end a reply. Anything else on a
# message.assistant event (no status at all, "streaming", "in_progress",
# ...) is a draft still being written, even with no text yet.
_ASSISTANT_FINAL = _CARD_TERMINAL | {"final", "sent", "delivered"}


def _norm_status(value):
    """'In Progress' / 'in-progress' -> 'in_progress'; '' when absent."""
    if not isinstance(value, str):
        return ""
    return re.sub(r"[^a-z]+", "_", value.lower()).strip("_")


def _status_words(value):
    status = _norm_status(value)
    return status, set(status.split("_")) if status else set()


def _is_terminal_status(value):
    status, words = _status_words(value)
    return status in _CARD_TERMINAL or bool(words & _CARD_TERMINAL)


def _is_active_status(value):
    status, words = _status_words(value)
    return status in _CARD_ACTIVE or bool(words & _CARD_ACTIVE)


def _assistant_is_final(ev):
    """True when a message.assistant event is a finished reply."""
    status = _norm_status(_payload(ev).get("status"))
    return status in _ASSISTANT_FINAL or _is_terminal_status(status)


def _now_ms():
    return int(time.time() * 1000)


def _valid_ms(value, now_ms=None):
    """An epoch-ms timestamp worth trusting, or None (clock-skew guard)."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    value = int(value)
    if value <= 0 or value > (now_ms or _now_ms()) + 60_000:
        return None
    return value


def _card_activity(card, assume_active=False):
    """'browser'/'tool' when a message card actually shows that work.

    Only an explicitly active card counts on its own; while the account is
    already known to be working (sending/draft), a browser/tool card with
    no terminal status is enough to name the activity. Anything else is
    not invented.
    """
    if not isinstance(card, dict):
        return None
    kind = str(card.get("kind") or "").lower()
    title = str(card.get("title") or "").lower()
    status, words = _status_words(card.get("status"))
    if _is_terminal_status(status):
        return None
    active = _is_active_status(status)
    if not active and not assume_active:
        return None
    text = f"{title} {status.replace('_', ' ')}"
    if ("browser" in kind or "browsing" in kind or status == "browsing"
            or re.search(r"\bbrowser (task|running)\b|\bbrowsing\b", text)):
        return "browser"
    if (any(word in kind for word in (
            "tool", "function_call", "shell", "terminal", "command",
            "subagent", "agent_task", "background_task", "exec"))
            or re.search(r"\b(running|executing|using|calling) (a |the )?tool\b"
                         r"|\btool (call|running|execution)\b", text)):
        return "tool"
    return None


class BadRequest(Exception):
    pass


def log_exception(context, exc=None):
    """Traceback to stderr (the app's tui.log); never raises itself.

    The bridge must outlive any single request, background sync, or
    account runtime: failures are logged here and answered as protocol
    errors instead of taking the process (and every account) down.
    """
    try:
        if exc is None:
            exc = sys.exc_info()[1]
        print(f"muse-cli bridge: {context}: "
              f"{type(exc).__name__ if exc else 'error'}: {exc}",
              file=sys.stderr, flush=True)
        if exc is not None and exc.__traceback__ is not None:
            traceback.print_exception(type(exc), exc, exc.__traceback__,
                                      file=sys.stderr)
            sys.stderr.flush()
    except Exception:
        pass


_hooks_installed = False


def install_exception_hooks():
    """Log uncaught main/thread exceptions instead of dying silently."""
    global _hooks_installed
    if _hooks_installed:
        return
    _hooks_installed = True
    prev_sys, prev_thread = sys.excepthook, threading.excepthook

    def sys_hook(exc_type, exc, tb):
        if issubclass(exc_type, KeyboardInterrupt):
            return prev_sys(exc_type, exc, tb)
        log_exception("uncaught exception", exc)

    def thread_hook(args):
        if issubclass(args.exc_type, SystemExit):
            return
        name = args.thread.name if args.thread else "?"
        log_exception(f"uncaught exception in thread {name}", args.exc_value)

    sys.excepthook = sys_hook
    threading.excepthook = thread_hook


def _stamped(result):
    """Result plus the build stamp (version + install paths).

    Between releases every install reports the same version, so the
    paths are how the app footer tells a checkout from a stale install.
    """
    stamp = build_stamp()
    return {**result, **stamp, "build": stamp}


def _payload(ev):
    return ev.get("payload") if isinstance(ev.get("payload"), dict) else {}


# Placeholders the web app swaps for UI: an inline widget, and a file the user attached.
_WIDGET_RE = re.compile(r"[ \t]*\[\[?hatch_widget:[^\]\s]+\]\]?")
_UPLOAD_RE = re.compile(r"[ \t]*\[(?:image|video|audio|file|document):[^\]\s]+ [^\]]+\]")


def uploads(p):
    meta = p.get("metadata") if isinstance(p.get("metadata"), dict) else {}
    rows = []
    for a in meta.get("attachments") or []:
        path = a.get("path") if isinstance(a, dict) else None
        if not isinstance(path, str) or not path:
            continue
        mime = a.get("mime_type") or ""
        rows.append({"path": path if "://" in path else "sandbox://" + path.lstrip("/"),
                     "kind": mime.split("/")[0] if mime.split("/")[0] in ("image", "video", "audio") else "file",
                     "mime": mime or None, "label": a.get("filename"), "byte_len": a.get("bytes_len")})
    return rows


def choices(p):
    """Option widgets (quick replies) attached to a message."""
    rows = []
    for w in p.get("widgets") or []:
        if not isinstance(w, dict) or w.get("kind") != "option":
            continue
        opts = [o for o in (w.get("data") or {}).get("options") or [] if isinstance(o, str) and o]
        if not opts:
            continue
        picked = ((w.get("state") or {}).get("data") or {}).get("selectedText")
        rows.append({"id": w.get("widget_id"), "options": opts,
                     "selected": picked if isinstance(picked, str) and picked else None})
    return rows


def _stamp(value):
    """A usable epoch-ms stamp, or None (missing/zero/garbage)."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return value if 0 < value < float("inf") else None


def _effective_at_ms(ev, p, latest):
    """The stamp a message sorts and displays by.

    An assistant reply's seq/occurred_at_ms date from when its turn
    started, but the text may only finalize after the user already
    sent follow-ups; display_text_updated_at_ms is when the text last
    changed, so assistant/widget messages use the newest stamp and
    land after those follow-ups instead of jumping above them. A user
    message is sent once: occurred_at_ms, updated only as fallback.
    """
    occurred = _stamp(ev.get("occurred_at_ms"))
    updated = [s for s in (_stamp(ev.get("display_text_updated_at_ms")),
                           _stamp(p.get("display_text_updated_at_ms")))
               if s is not None]
    if latest:
        stamps = ([occurred] if occurred is not None else []) + updated
        return max(stamps) if stamps else None
    if occurred is not None:
        return occurred
    return max(updated) if updated else None


def to_message(ev):
    """Map one chat.history event to a protocol Message, or None."""
    name = ev.get("event_name")
    if name == "delta.presentation":
        return _presentation(ev)
    if name not in ("message.user", "message.assistant"):
        return None
    p = _payload(ev)
    row = cli.fmt_event(ev)
    files = [{k: r.get(k) for k in FILE_KEYS[2:]} for r in cli.event_resources(ev)]
    for f in uploads(p):
        if f["path"] not in [x["path"] for x in files]:
            files.append(f)
    picks = choices(p)
    text = row["text"] or ""
    if picks:
        text = _WIDGET_RE.sub("", text)
    if files:
        text = _UPLOAD_RE.sub("", text)
    text = text.strip()
    if not text and not files and not picks:
        return None
    assistant = name == "message.assistant"
    mid = row["message_id"]
    reply_to, self_reference = cli.reply_relation(ev, p)
    return {"seq": ev.get("seq"), "id": mid,
            "role": "assistant" if assistant else "user", "text": text,
            "at_ms": _effective_at_ms(ev, p, assistant),
            # A reply still being written has no status yet, or only an
            # in-flight one (streaming/in_progress/...): only a terminal
            # status is final. An empty such draft maps to None above;
            # Tracker/scan_events still count it as work from the raw event.
            "final": not assistant or _assistant_is_final(ev),
            "push": assistant and self_reference,
            "reply_to": reply_to,
            "files": files, "choices": picks, "card": None, "widget": False}


def _text(v):
    return _plain(v) or None


def _num(v):
    return v if isinstance(v, int) and not isinstance(v, bool) else None


def _preview(v):
    """A readable field from a payload preview, never a JSON dump."""
    if isinstance(v, str):
        return _text(v)
    if isinstance(v, dict):
        for k in ("action_label", "action_description", "title", "summary", "description",
                  "display_name", "action", "name"):
            s = _text(v.get(k))
            if s:
                return s
    return None


def _option(x):
    if isinstance(x, str):
        if not x:
            return None
        return {"kind": x, "label": x.replace("_", " "), "scope": None}
    if not isinstance(x, dict):
        return None
    # kind is the documented field; older/other payload generations
    # have carried the decision value as id/decision/value/type. The
    # original string is kept verbatim: it goes back as `decision`.
    kind = (_text(x.get("kind")) or _text(x.get("id"))
            or _text(x.get("decision")) or _text(x.get("value"))
            or _text(x.get("type")))
    if not kind:
        return None
    label = _text(x.get("label_text")) or _text(x.get("label"))
    lab = x.get("label") if isinstance(x.get("label"), dict) else {}
    scope = (_text(x.get("scope")) or _text(x.get("always_scope"))
             or _text(lab.get("scope")))
    return {"kind": kind, "label": label or _text(lab.get("kind")) or kind.replace("_", " "), "scope": scope}


def _approval_expired(deadline, now_ms):
    return deadline is not None and 0 < deadline <= now_ms


def _rows(items):
    for row in items or []:
        if not isinstance(row, dict):
            continue
        label, value = _text(row.get("label")), _text(row.get("value"))
        if label and value:
            yield {"label": label, "value": value}


def _details(display):
    doc = display.get("request_preview_document")
    blocks = doc.get("blocks") if isinstance(doc, dict) else None
    rows = []
    for block in blocks or []:
        if isinstance(block, dict):
            rows.extend(_rows(block.get("rows")))
    return rows or list(_rows(display.get("detail_rows")))


def approval_row(a, now_ms):
    """Map one sentinel approval to the row the app draws."""
    if not isinstance(a, dict):
        return None
    status = a.get("status")
    if status is not None and status != "pending":
        return None
    aid = _text(a.get("approval_id"))
    if not aid:
        return None
    exp = _num(a.get("request_expires_at_ms") or a.get("expires_at_ms"))
    if _approval_expired(exp, now_ms):
        return None
    display = a.get("display") if isinstance(a.get("display"), dict) else {}
    scope = a.get("scope") if isinstance(a.get("scope"), dict) else {}
    host, method, path = _text(a.get("host")), _text(a.get("method")), _text(a.get("path"))
    preview_src = a.get("payload_preview") or a.get("payload")
    preview_action = _preview(preview_src)
    summary = (_text(display.get("short_explanation")) or _text(display.get("purpose_summary"))
               or _text(display.get("rich_explanation")) or _text(display.get("scope_summary"))
               or _text(a.get("purpose_summary")) or _text(a.get("short_explanation"))
               or _text(a.get("rich_explanation")) or preview_action
               or _text(display.get("reason")) or _text(a.get("reason")) or "")
    action = (_text(display.get("action_description")) or _text(display.get("action_label"))
              or _text(a.get("action_description")) or _text(a.get("action_label")) or preview_action)
    if not action and host:
        action = f"{method + ' ' if method else ''}{host}{path or ''}"
    action = (action or _text(display.get("display_name")) or _text(a.get("display_name"))
              or _text(display.get("reason")) or _text(a.get("reason")) or "Approval needed")
    question = display.get("permission_question")
    title = _text(question.get("text")) if isinstance(question, dict) else None
    if title:
        name = summary.split(" wants ", 1)[0] if " wants " in summary else "Muse"
        title = title.replace("{assistant}", name)
    title = title or _text(display.get("summary_title")) or action
    raw_opts = a.get("decision_options")
    opts = []
    if isinstance(raw_opts, list):
        seen = set()
        for x in raw_opts:
            o = _option(x)
            if o is not None:
                key = o["kind"], o["scope"]
                if key not in seen:
                    seen.add(key)
                    opts.append(o)
    elif "decision_options" not in a:
        opts = [{"kind": "allow_once", "label": "Allow"}, {"kind": "deny", "label": "Deny"}]
    rev = _num(a.get("message_revision"))
    if rev is not None and rev < 0:
        rev = None
    session = (_text(a.get("session_scope_id")) or _text(a.get("session_id"))
               or _text(scope.get("session_scope_id")) or _text(scope.get("session_id")))
    return {"id": aid, "session_id": session, "title": title, "action": action,
            "summary": summary, "details": _details(display), "expires_at_ms": exp,
            "revision": rev, "options": opts}


def normalize_approvals(d, now_ms):
    """Keep the pending, unexpired approvals; the newest row wins per id."""
    if not isinstance(d, dict):
        return []
    rows = d.get("pending_approvals")
    if not isinstance(rows, list):
        rows = d.get("pending")
    if not isinstance(rows, list):
        rows = []
    newest = {}
    for a in rows:
        if not isinstance(a, dict):
            continue
        aid = _text(a.get("approval_id"))
        if not aid:
            continue
        at = _num(a.get("requested_at_ms")) or 0
        if aid not in newest or at >= newest[aid][0]:
            newest[aid] = (at, a)
    out = []
    for _, raw in sorted(newest.values(), key=lambda x: x[0]):
        row = approval_row(raw, now_ms)
        if row is not None:
            out.append(row)
    return out



# --- auto-approve policy -------------------------------------------------
# Opt-in (registry: per-account auto_approve off|safe|all, unset accounts
# inherit auto_approve_default, itself off until set). Unlike
# muse-ai-connector, which clicks "Always allow" on every non-money
# card, this never grants a persistent scope (allow-once only, even
# under `all`) and a hard never-list always asks the user.
#
# The never-list is deliberately narrow: money movement, real deletion,
# sending/posting to other people, credentials, permission changes and
# truly destructive shell. Each category needs the risky verb *and* its
# object. Bare domain nouns must not veto ordinary work — "run tests
# for the payment module", "edit billing.py", "fix the checkout flow",
# "edit the password reset flow", "grep -rn secret src", "npm publish
# --dry-run", "xoá dòng import thừa" (delete a redundant import line)
# and a long build shell with `rm -rf dist` are exactly the cards
# `all` exists to approve, and matching them is why auto-approve=all
# still left the user pressing F2. Conversely the command detail row
# is the command itself, so it is scanned for credential reads and
# destructive shell even when the headline is a generic "run a shell
# command" (`cat ~/.ssh/id_rsa` must not slip through as read-only).
_NEVER_PATTERNS = (
    ("money", re.compile(
        r"\b(?:purchase|buy)\s+(?:a|an|the|this|that|your|my|\$|€|£|\d)|"
        r"\bpay\s+(?:\$|€|£|\d|for\b|the\b|your\b|now\b|invoice\b|bill\b)|"
        r"\bpay\s*[?.!]|"
        r"\bpayment\s+of\s+[\$€£\d]|"
        r"(?:make|send|submit|process)\s+(?:a\s+)?payment\b|"
        r"(?:complete|confirm|finish)\s+(?:the\s+)?checkout\b|"
        r"\bcheckout\s+(?:now|total)\b|"
        r"\bsubscribe\s+to\b|"
        r"(?:place|confirm|complete|submit)\s+(?:the\s+|an?\s+)?order\b|"
        r"charge\s+(?:your|the|a)\s+(?:card|account)\b|\bcharge\s+[\$€£]|"
        r"wire transfer|transfer\s+(?:money|funds|[\$€£])|"
        r"(?:add|update|change|remove|replace|enter|use|save)\b[^.\n]{0,40}"
        r"(?:payment method|billing (?:method|address|info\w*)|"
        r"credit card|debit card)\b|"
        r"\brefund\s+(?:the|a|an|your|\$|€|£|\d)|"
        r"thanh toán\s+(?:hoá|hóa|tiền|cho|bằng|\d)|mua hàng|chuyển tiền|"
        r"đặt hàng", re.I)),
    ("deletion", re.compile(
        r"^\s*(?:delete|erase|wipe|purge|destroy)\b"
        r"(?!\s+(?:the\s+|a\s+)?(?:unused|duplicate|dead|redundant|stale|"
        r"line|import|comment|code)\b)|"
        r"\b(?:delete|remove|erase|trash|purge|wipe|destroy)\s+"
        r"(?:the\s+|a\s+|an\s+|all\s+|this\s+|that\s+)?"
        r"(?:file|folder|director\w*|account|message|e-?mail|document|"
        r"photo|image|video|branch|repository|repo|database|table|record|"
        r"event|task|chat|conversation|contact|user|member|post|comment|"
        r"issue|page|note|backup|everything|data)\b|"
        r"\bdrop\s+(?:table|database)\b|\btruncate\s+table\b|"
        r"\bgit\s+branch\s+-D\b|"
        r"(?:xoá|xóa)\s+(?:thư mục|tệp|file|tài khoản|dữ liệu|e-?mail|"
        r"tin nhắn|bản ghi|bài viết|hình ảnh)", re.I | re.M)),
    ("outbound_send", re.compile(
        r"\bsend\s+(?:an?\s+|the\s+)?(?:\w+\s+){0,2}?"
        r"(?:e-?mail|message|text|sms|dm|notification|letter)\b|"
        r"\bsend\s+(?:an?\s+)?invite\b|"
        r"^\s*(?:e-?mail|message|text|dm)\s+(?![\w-]*\s*:)\w+|"
        r"\bpost\s+(?:to|on)\b|"
        r"\bpost\b[^.\n]{0,40}\b(?:comment|message|update|tweet)\b|"
        r"\bpublish\s+(?:to|the|this|a|an|your)\b|"
        r"\binvite\s+(?:a\s+|an\s+|the\s+)?"
        r"(?:user|member|collaborator|people|someone|guest)\b|"
        r"\binvite\s+\S+\s+to\b|"
        r"\b(?:reply|respond)\s+to\s+(?:the\s+|a\s+|an\s+)?"
        r"(?:e-?mail|message|comment|customer|thread)\b|"
        r"gửi\s+(?:e-?mail|tin nhắn|thư)|đăng\s+(?:bài|tin)\b", re.I | re.M)),
    ("credentials", re.compile(
        r"(?:access|reveal|show|display|read|copy|export|use|enter|type|"
        r"input|fill|paste|change|reset|share|send|retrieve|view)\b"
        r"[^.\n]{0,40}"
        r"(?:password|credentials?|api[_ -]?key|secret|access token|"
        r"private key|mật khẩu)|"
        r"id_rsa|id_ed25519|\.ssh/|credentials file|password value",
        re.I)),
    ("permission_change", re.compile(
        r"(?:grant|revoke)\b[^.\n]{0,40}(?:access|permission|role)|"
        r"\bshare\s+(?:the\s+|a\s+|this\s+)?"
        r"(?:document|file|folder|page|sheet|drive|calendar|repo|"
        r"repository|project|workspace)\b[^.\n]{0,40}\bwith\b|"
        r"\bshare\b[^.\n]{0,60}\bwith\s+(?:the team|everyone|public|all)\b|"
        r"make\s+(?:it\s+|this\s+)?public|"
        r"change\s+(?:the\s+)?permissions?\b|"
        r"add\s+(?:a\s+)?(?:collaborator|member)\b",
        re.I)),
    ("destructive", re.compile(
        # rm -rf of a specific build dir is routine; of /, ~, $HOME, *,
        # . or .. it is the real thing. Plain `rm file` in a shell card
        # is likewise routine cleanup, not a deletion card.
        r"\brm\s+-\w*[rf]\w*\s+(?:--\s+)?"
        r"(?:/(?:\s|$|etc\b|usr\b|var\b|home\b|root\b|boot\b|sys\b|proc\b)|"
        r"~(?:/|\s|$)|"
        r"\$(?:HOME|\{HOME\})|\*(?:\s|$)|"
        r"\.\.?(?:\s|$))|"
        r"\bsudo\b|"
        r"(?:curl|wget)\b[^|]*\|\s*(?:sh|bash|zsh|python\w*|perl|ruby|node)\b|"
        r"chmod\s+(?:777|a\+w|o\+w)\b|\bmkfs\b|\bdd\s+if=|"
        r"\bshutdown\b|\breboot\b|\bkillall\b|format\s+(?:the\s+)?disk|"
        r"git\s+reset\s+--hard|git\s+clean\s+-\w*f|"
        r"git\s+push\b[^.\n]*\s--force(?!-with-lease)\b|"
        r">\s*/dev/sd\w*|:\(\)\s*\{", re.I)),
)
# A short headline that is just a credential noun ("API key", "Allow
# Muse to use credentials?" is already caught by verb+object above) is
# still a credential card; a longer dev headline mentioning one ("edit
# secret rotation docs", "grep -rn secret src") is ordinary work.
_CREDENTIAL_NOUN_RE = re.compile(
    r"\bpassword\b|\bcredentials?\b|api[_ -]?key|\bsecret\b|"
    r"access token|private key|mật khẩu", re.I)
_DEV_CONTEXT_RE = re.compile(
    r"\b(?:edit|fix|run|test|search|grep|update|refactor|debug|write|"
    r"create|docs?|module|flow|logic|parser|rotation|validation|page|"
    r"form|field|template|code)\b", re.I)
# Reading a credential file from a shell command, wherever the command
# text lives (headline or the Command detail row). Sourcing .env to run
# tests is routine; printing it is not.
_CREDENTIAL_COMMAND_RE = re.compile(
    r"\b(?:cat|head|tail|less|more|cp|scp|base64|xxd|od|strings)\b"
    r"[^;&|\n]*(?:id_rsa|id_ed25519|\.ssh/|\.env\b|credentials)|"
    r"\bprintenv\b", re.I)
_SAFE_RE = re.compile(
    r"\bread\b|\blist\b|\bsearch\b|\bfetch\b|\bview\b|\bget\b|\bcheck\b|"
    r"look ?up|\bbrowse\b|\bnavigate\b|\bscroll\b|\bhover\b|"
    r"open\s+(?:the\s+)?(?:page|url|link|website|file|browser|tab)|"
    r"screenshot|\binspect\b|summar|\bdownload\b|\btranslate\b|"
    r"^GET\s|đọc|tìm kiếm|xem",
    re.I | re.M)
_WRITE_RE = re.compile(
    r"\bcreate\b|\bupdate\b|\bedit\b|\bwrite\b|\bsave\b|\bupload\b|"
    r"\brun\b|\bexecute\b|\binstall\b|\bmove\b|\brename\b|\bset\b|"
    r"\bchange\b|\bmodify\b|\badd\b|\bclick\b|\bsubmit\b|\bbook\b|"
    r"\bschedule\b|\bcancel\b|\bapprove\b|\bfill\b|\btype\b|\bspawn\b|"
    r"\bpost\b|\bsend\b|\bdelete\b|\bremove\b|sign in|log in",
    re.I)
# Shell commands that only look: safe-policy may run these, nothing else.
_READ_ONLY_COMMANDS = {
    "ls", "cat", "head", "tail", "grep", "rg", "pwd", "whoami", "date",
    "echo", "wc", "file", "stat", "du", "df", "ps", "which", "find",
    "tree", "less", "more",
}
_READ_ONLY_GIT = {"status", "diff", "log", "show", "branch", "remote"}


def _approval_text(row):
    headline = "\n".join([row.get("title") or "", row.get("action") or "",
                          row.get("summary") or ""])
    details = "\n".join(f"{d.get('label')}: {d.get('value')}"
                        for d in row.get("details") or [])
    return headline, details


def _approval_command(row):
    """The shell command a card carries (detail row or headline), or None."""
    for d in row.get("details") or []:
        if str(d.get("label") or "").strip().lower() in (
                "command", "shell", "shell command", "cmd"):
            return str(d.get("value") or "")
    headline, _details = _approval_text(row)
    match = re.search(r"(?:command|shell)\s*:\s*(.+)", headline, re.I)
    return match.group(1) if match else None


def _read_only_shell(row):
    """True when the card's command is plainly read-only (ls, git status…)."""
    command = _approval_command(row)
    if not command:
        return False
    command = command.strip().strip("`")
    if re.search(r"[;&<>]|\$\(|`", command):
        return False
    for segment in command.split("|"):
        words = segment.strip().split()
        if not words:
            return False
        tool = words[0].rsplit("/", 1)[-1]
        if tool == "git":
            if len(words) < 2 or words[1] not in _READ_ONLY_GIT:
                return False
            if words[1] == "branch" and any(
                    w.startswith("-") and w not in ("-a", "-r", "-v", "-vv",
                                                    "--list", "--all")
                    for w in words[2:]):
                return False
        elif tool == "find":
            if any(w in ("-delete", "-exec", "-execdir", "-ok")
                   for w in words):
                return False
        elif tool not in _READ_ONLY_COMMANDS and not any(
                w in ("--help", "-h", "--version") for w in words[1:]):
            return False
    return True


def approval_never_reason(row):
    """(code, reason) when the card is on the never-list, else None."""
    headline, _details = _approval_text(row)
    command = _approval_command(row) or ""
    for code, pattern in _NEVER_PATTERNS:
        # Destructive shell hides in the command detail row; the other
        # categories need the headline, so a path, a diff line or a
        # "Policy: permission" detail cannot veto an ordinary card.
        text = headline + "\n" + command if code == "destructive" else headline
        if pattern.search(text):
            return (f"never_{code}",
                    f"Auto-approve never approves {code.replace('_', ' ')} "
                    "actions — review this card manually.")
    if _CREDENTIAL_COMMAND_RE.search(command) or (
            _CREDENTIAL_COMMAND_RE.search(headline)):
        return ("never_credentials",
                "Auto-approve never approves credentials actions — "
                "review this card manually.")
    # Connector cards name the request in detail rows: a DELETE method
    # or a mail-send endpoint is the action even when the headline is
    # a bland "Use the connector".
    for d in row.get("details") or []:
        label = str(d.get("label") or "").strip().lower()
        value = str(d.get("value") or "")
        if label == "method" and value.strip().upper() == "DELETE":
            return ("never_deletion",
                    "Auto-approve never approves deletion actions — "
                    "review this card manually.")
        if label in ("host", "path", "url", "endpoint") and re.search(
                r"sendgrid|mailgun|/mail/send|/messages/send|"
                r"/send[-_/]?mail|/send[-_/]?message", value, re.I):
            return ("never_outbound_send",
                    "Auto-approve never approves outbound send actions — "
                    "review this card manually.")
    if _CREDENTIAL_NOUN_RE.search(headline) \
            and len(headline.strip()) < 60 \
            and not _DEV_CONTEXT_RE.search(headline):
        return ("never_credentials",
                "Auto-approve never approves credentials actions — "
                "review this card manually.")
    return None


def approval_risk(row):
    """never | safe | standard for one approval row (title/action/details)."""
    if approval_never_reason(row):
        return "never"
    headline, _details = _approval_text(row)
    if _read_only_shell(row):
        return "safe"
    if _SAFE_RE.search(headline) and not _WRITE_RE.search(headline):
        return "safe"
    return "standard"


def _option_kind(option):
    """Normalized decision kind: 'Allow-Once'/'allow once' -> allow_once."""
    kind = (option or {}).get("kind")
    if not isinstance(kind, str):
        return ""
    return re.sub(r"[^a-z0-9]+", "_", kind.lower()).strip("_")


# One-time allow spellings seen across payload generations. Anything
# with "always" (allow_always, allow_always_scoped) or a session/day
# scope is a persistent grant automation must never make; a kind that
# says "once" (allow_once, allow_once_scoped) is one-time by name.
_ONE_TIME_KINDS = {
    "allow", "allow_once", "approve", "approve_once", "allow_one_time",
    "one_time_allow", "allow_temporary", "temporary_allow",
    "allow_for_now", "allow_this_time", "allow_single_use",
}
_PERSISTENT_KINDS = {
    "allow_session", "allow_for_session", "allow_today", "allow_for_day",
    "allow_permanently", "allow_forever",
}
_DENY_KINDS = {"deny", "reject", "decline", "disallow", "refuse"}


def _is_one_time_allow(option):
    kind = _option_kind(option)
    if not kind or "always" in kind or kind in _PERSISTENT_KINDS:
        return False
    return kind in _ONE_TIME_KINDS or "once" in kind


def _is_persistent_allow(option):
    kind = _option_kind(option)
    return bool(kind) and ("always" in kind or kind in _PERSISTENT_KINDS)


def allow_once_option(row):
    """The card's one-time allow option, whatever its spelling, or None."""
    return next((o for o in row.get("options") or []
                 if _is_one_time_allow(o)), None)


def deny_option(row):
    return next((o for o in row.get("options") or []
                 if _option_kind(o) in _DENY_KINDS), None)


# Back-compat private name.
_allow_once_option = allow_once_option


def auto_approve_blocked(row, policy, source=None, default=None):
    """(code, reason) why this card was not auto-approved, or None.

    None means the card is eligible under `policy` (and
    auto_approve_option returns the option to decide with). The reason
    rides on the approval row so the picker can say why F2 is still
    needed instead of leaving the user guessing.
    """
    never = approval_never_reason(row)
    if never:
        return never
    if policy not in ("safe", "all"):
        if source == "global_default":
            return ("policy_off",
                    "Auto-approve is off for this account (it inherits "
                    f"the global default: {default or 'off'}) — review "
                    "manually, or enable it with /auto-approve safe|all.")
        return ("policy_off",
                "Auto-approve is off for this account — review manually, "
                "or enable it with /auto-approve safe|all.")
    if policy == "safe" and approval_risk(row) != "safe":
        return ("policy_safe",
                "Auto-approve=safe only approves read-only cards; this "
                "one can change things — review manually, or use "
                "/auto-approve all.")
    if allow_once_option(row) is None:
        kinds = [o.get("kind") for o in row.get("options") or []]
        if any(_is_persistent_allow(o) for o in row.get("options") or []):
            return ("allow_always_only",
                    "This card only offers “always allow”; auto-approve "
                    f"(even policy={policy}) never grants a persistent "
                    "scope — review it manually in F2 if you want to "
                    "grant always-allow yourself.")
        return ("no_allow_once",
                "This card offers no allow-once option (offered: "
                + (", ".join(str(k) for k in kinds) or "none")
                + "), so auto-approve cannot decide it — review manually.")
    return None


def auto_approve_option(row, policy):
    """The allow-once option to auto-decide with, or None to ask the user.

    safe: read-only cards only. all: everything except the never-list.
    A card offering only allow_always is never auto-decided, at any
    policy: automation must not grant a persistent scope.
    """
    if auto_approve_blocked(row, policy) is not None:
        return None
    return allow_once_option(row)


_LINK_RE = re.compile(r"\[([^\]]+)\]\((https?://[^)\s]+)\)")


def _plain(s):
    # Display text wraps names in Unicode isolates (U+2068 ... U+2069).
    return s.replace("\u2068", "").replace("\u2069", "").strip() if isinstance(s, str) else ""


def _card_status(p, d):
    """The card's status string, wherever this presentation kind puts it.

    browser_task carries data.display_state (demo also data.status);
    other kinds have used data.state / activity_state / phase, as a
    string or a small object. When activity_title_source is "state",
    display_text itself is the status ("Task running", "Browsing …").
    """
    inner = d.get("data") if isinstance(d.get("data"), dict) else {}
    for src in (d, inner, p):
        for key in ("display_state", "status", "state", "activity_state",
                    "phase"):
            value = src.get(key)
            if isinstance(value, dict):
                value = (value.get("display_state") or value.get("status")
                         or value.get("state") or value.get("name"))
            if isinstance(value, str) and value.strip():
                return value.strip().lower()
    if d.get("activity_title_source") == "state":
        shown = _plain(p.get("display_text")).lower()
        if _is_terminal_status(shown) or _is_active_status(shown) \
                or "browsing" in shown:
            return shown
    return None


def card(p):
    """A small card for a presentation the web app draws as a widget, or None."""
    kind = p.get("kind")
    d = p.get("data") if isinstance(p.get("data"), dict) else {}
    shown = _plain(p.get("display_text"))
    link = _LINK_RE.search(shown) or _LINK_RE.search(_plain(p.get("fallback_text")))
    title, subtitle, url = (link.group(1) if link else shown), None, None
    status = _card_status(p, d)
    if kind == "external_link":
        url = d.get("url") if isinstance(d.get("url"), str) else link and link.group(2)
    elif kind == "internal_link_action_card":
        title = _plain(d.get("title")) or title
        subtitle = _plain(d.get("subtitle")) or None
        inner = d.get("data") if isinstance(d.get("data"), dict) else {}
        url = inner.get("url") if isinstance(inner.get("url"), str) else None
    elif kind == "space_build_completed":
        title = shown or title
        subtitle = _plain(d.get("summary"))
        if title and subtitle.startswith(title):
            subtitle = subtitle[len(title):].lstrip(" \u2014-–:,.")
        subtitle = subtitle or None
        url = link and link.group(2)
    elif kind == "browser_task":
        site = d.get("current_site") if isinstance(d.get("current_site"), dict) else {}
        # A "state" title is just the status again ("Task completed"); the page says more.
        if d.get("activity_title_source") == "state":
            shown = _plain(site.get("page_title"))
        title = shown or _plain(site.get("domain")) or "Browser task"
        subtitle = site.get("domain") or None
    else:
        head, _, rest = shown.partition("\n")
        title, subtitle = (head.strip(), rest.strip() or None) if head.strip() else (title, None)
        if not title and status and isinstance(kind, str) and kind:
            # An active/terminal work card with no caption (a tool call
            # mid-run) must still surface: dropping it hid the work.
            title = kind.replace("_", " ").strip().title()
    if not title:
        return None
    return {"id": p.get("id"), "kind": kind, "title": title, "subtitle": subtitle,
            "url": url or None, "status": status}


def _presentation(ev):
    """An image, file, link or other widget the agent added after its text."""
    p = _payload(ev)
    files = [{k: r.get(k) for k in FILE_KEYS[2:]} for r in cli.event_resources(ev)]
    c = None if files else card(p)
    if not files and not c:
        return None
    return {"seq": ev.get("seq"), "id": p.get("message_id") or ev.get("message_id"),
            "role": "user" if p.get("role") == "user" else "assistant", "text": "",
            "at_ms": _effective_at_ms(ev, p, True),
            "final": True, "push": False, "files": files, "choices": [], "card": c, "widget": True}


def server_reason(e):
    """(code, message) from a gateway error body such as {"error": {...}}."""
    body = e.payload
    if isinstance(body, (bytes, bytearray)):
        body = body.decode("utf-8", "replace")
    if isinstance(body, str):
        try:
            body = json.loads(body)
        except ValueError:
            return None, None
    err = body.get("error") if isinstance(body, dict) else None
    if isinstance(err, str):
        return None, err
    if not isinstance(err, dict):
        return None, None
    code = err.get("code") if isinstance(err.get("code"), str) else None
    message = err.get("message") if isinstance(err.get("message"), str) else None
    if e.status == 404 and code == "email_upstream_rejected" and message:
        try:
            problem = json.loads(message)
        except ValueError:
            return code, message
        if isinstance(problem, dict) and problem.get("type") == "emailMailboxNotFound":
            detail = problem.get("detail")
            return "emailMailboxNotFound", detail if isinstance(detail, str) else None
    return code, message


def _clean_error(e):
    """User-facing error text: the server's message, never a raw payload."""
    if isinstance(e, GatewayError):
        _code, message = server_reason(e)
        if message:
            return message
        if e.status and e.status > 0:
            return (f"Muse's gateway refused the connection "
                    f"(HTTP {e.status}). Rescan/import the account's "
                    "Chrome profile, or open that profile and sign in "
                    "again.")
    return str(e)


def _seq_key(indexed):
    index, m = indexed
    seq = m.get("seq")
    valid = isinstance(seq, int) and not isinstance(seq, bool)
    return (not valid, seq if valid else 0, index)


def sort_messages(rows):
    """Transcript order: effective time (at_ms), then seq.

    A message with no stamp keeps its seq place instead of jumping to
    the head: it inherits the stamp of the nearest earlier-seq stamped
    message (or the first stamp when it leads), so seq breaks the tie
    around its neighbours. With no stamps at all this is plain seq
    order, whatever order the events arrived in.
    """
    indexed = list(enumerate(rows))
    by_seq = sorted(indexed, key=_seq_key)
    effective = {}
    last = None
    for index, m in by_seq:
        at = _stamp(m.get("at_ms"))
        if at is not None:
            last = at
        if last is not None:
            effective[index] = last
    first = next((at for _i, m in by_seq
                  if (at := _stamp(m.get("at_ms"))) is not None), 0)
    return [m for index, m in sorted(
        indexed,
        key=lambda indexed: (effective.get(indexed[0], first),
                             _seq_key(indexed)))]


def to_messages(events):
    rows = [m for m in map(to_message, events) if m]
    # A widget that changes (a browser task finishing) comes back under
    # its old id; keep only its latest version, by seq — not by arrival
    # or effective-time order, which the update itself may have moved.
    last = {}
    for indexed in enumerate(rows):
        card = indexed[1]["card"]
        if card and card["id"]:
            key = _seq_key(indexed)
            if card["id"] not in last or key >= last[card["id"]][0]:
                last[card["id"]] = (key, indexed[0])
    keep = {index for _key, index in last.values()}
    rows = [m for index, m in enumerate(rows)
            if not (m["card"] and m["card"]["id"]) or index in keep]
    return sort_messages(rows)


def _event_at_ms(ev, m=None):
    """Newest timestamp on an event: a long draft's occurred_at is its
    start, display_text_updated_at_ms is when it last grew."""
    p = _payload(ev)
    stamps = [s for s in ((m or {}).get("at_ms"), ev.get("occurred_at_ms"),
                          ev.get("display_text_updated_at_ms"),
                          p.get("display_text_updated_at_ms"))
              if isinstance(s, (int, float)) and not isinstance(s, bool)]
    return max(stamps) if stamps else None


def _activity_fresh(at_ms, now_ms):
    return bool(at_ms) and now_ms - at_ms <= WORKING_ACTIVITY_FRESH_MS


def _card_fingerprint(seq, at_ms, card):
    if not isinstance(card, dict):
        return None
    return (seq, at_ms, tuple(sorted(
        (key, card.get(key)) for key in
        ("id", "kind", "title", "subtitle", "url", "status"))))


def scan_events(events, now_ms=None, session_updated_ms=None):
    """Working state of one chat from a newest-history window.

    Work is any of: an assistant draft (no/in-flight status, text or
    not) newer than the last final reply, an explicitly active
    tool/browser card, or a newest user message with no final assistant
    reply after it (whoever sent it — web, phone, MCP; proactive pushes
    do not answer it). The unanswered signal is what bridges the gaps
    between messages while a long tool/subagent runs with no draft.

    Evidence only counts while its newest changed activity is within
    WORKING_ACTIVITY_FRESH_MS: a draft/card/unanswered message that
    has not changed for longer is abandoned/unknown, even when the
    session row was touched recently (title/read changes do that too).
    Fresh activity in an older turn still counts, and since_ms is the
    actual earliest evidence stamp (no age clamp). The returned
    evidence fingerprint/activity let callers tell a repeated
    observation of unchanged evidence from new activity.
    """
    now_ms = now_ms or _now_ms()
    last_user_seq, last_user_at, last_user_text = -1, None, None
    last_final_seq = -1
    draft_seq, draft_at, draft_text, draft_status = -1, None, None, None
    latest_card, latest_card_seq, latest_card_at = None, -1, None
    latest_seq, last_activity = -1, None
    for ev in sorted(events or [], key=lambda e: e.get("seq") or 0):
        seq = ev.get("seq") or 0
        latest_seq = max(latest_seq, seq)
        name = ev.get("event_name")
        m = to_message(ev)
        at_ms = _valid_ms(_event_at_ms(ev, m), now_ms)
        if at_ms:
            last_activity = max(last_activity or 0, at_ms)
        if m and m.get("card") and seq >= latest_card_seq:
            latest_card, latest_card_seq = dict(m["card"]), seq
            latest_card_at = at_ms
        if name == "message.user":
            if seq >= last_user_seq:
                last_user_seq, last_user_at = seq, at_ms
                last_user_text = m["text"] if m else None
        elif name == "message.assistant":
            if _assistant_is_final(ev):
                _reply_to, push = cli.reply_relation(ev, _payload(ev))
                if not push and seq > last_final_seq:
                    last_final_seq = seq
            elif seq >= draft_seq:
                # Empty/status-less draft: to_message drops it, the raw
                # event is still the agent working.
                draft_seq, draft_at = seq, at_ms
                draft_text = m["text"] if m else ""
                draft_status = _norm_status(_payload(ev).get("status"))
    session_updated_ms = _valid_ms(session_updated_ms, now_ms)
    fresh = lambda at: _activity_fresh(at, now_ms)
    # Candidates are the evidence present, fresh or not. A candidate
    # with a known-old stamp is never rescued by a fresh session
    # update; a timestamp-less candidate only counts on a recently
    # touched session at this stateless layer, and the probe's
    # fingerprint then bounds it to 45 minutes from first sight.
    draft_candidate = draft_seq > last_final_seq and draft_seq >= 0
    card_activity = _card_activity(latest_card)
    card_candidate = bool(card_activity)
    unanswered_candidate = last_user_seq > last_final_seq and last_user_seq >= 0
    draft_fresh = draft_candidate and (
        fresh(draft_at) or (draft_at is None and fresh(session_updated_ms)))
    card_fresh = card_candidate and (
        fresh(latest_card_at)
        or (latest_card_at is None and fresh(session_updated_ms)))
    unanswered_fresh = unanswered_candidate and (
        fresh(last_user_at)
        or (last_user_at is None and fresh(session_updated_ms)))
    # A final reply after the user message answers it, even when the
    # user message itself slid out of this window (last_user_seq -1).
    answered = last_final_seq > last_user_seq
    working = bool(draft_fresh or card_fresh or unanswered_fresh)
    if card_activity and not card_fresh \
            and latest_card_seq <= last_user_seq:
        # A stale card from before the current user turn does not
        # name its work.
        card_activity = None
    if working and not card_activity:
        card_activity = _card_activity(
            latest_card, assume_active=latest_card_seq >= latest_seq)
    elif not working:
        # A stale card does not name current work.
        card_activity = None
    # Since/activity span every candidate in the turn, not only the
    # fresh one: fresh draft activity at hour three still reports the
    # unanswered user message that started the turn.
    stamps = [at for candidate, at in (
        (draft_candidate, draft_at), (card_candidate, latest_card_at),
        (unanswered_candidate, last_user_at)) if candidate and at]
    if working and session_updated_ms and any(
            candidate and at is None for candidate, at in (
                (draft_candidate, draft_at),
                (card_candidate, latest_card_at),
                (unanswered_candidate, last_user_at))):
        stamps.append(session_updated_ms)
    evidence_activity = max(stamps) if stamps else None
    fingerprint = (
        ("latest", latest_seq, last_activity),
        ("final", last_final_seq),
        ("user", last_user_seq, last_user_at, last_user_text)
        if unanswered_candidate else None,
        ("draft", draft_seq, draft_at, draft_text, draft_status)
        if draft_candidate else None,
        ("card", _card_fingerprint(latest_card_seq, latest_card_at,
                                   latest_card))
        if card_candidate else None,
    )
    return {
        "working": working,
        "since_ms": min(stamps) if working and stamps else None,
        "card": latest_card, "card_seq": latest_card_seq,
        "card_at_ms": latest_card_at, "card_activity": card_activity,
        "card_is_latest": latest_card_seq >= latest_seq and latest_card_seq >= 0,
        "draft": bool(draft_candidate and working),
        "unanswered": bool(unanswered_candidate and working),
        "answered": answered,
        "last_user_seq": last_user_seq, "last_final_seq": last_final_seq,
        "latest_seq": latest_seq, "last_activity_at_ms": last_activity,
        "evidence_fingerprint": fingerprint,
        "evidence_activity_at_ms": evidence_activity,
    }


def is_main(s):
    if "is_primary" in s:
        return bool(s.get("is_primary"))
    return not s.get("is_thread")


def to_session(s):
    main = is_main(s)
    return {"session_id": None if main else s.get("session_id"),
            "title": s.get("title") or ("main chat" if main else "untitled"),
            "is_thread": bool(s.get("is_thread")), "pinned": bool(s.get("pinned")),
            "archived": bool(s.get("archived")), "updated_at_ms": s.get("updated_at_ms") or 0,
            "unread": s.get("unread_count") or 0}


def sort_sessions(rows):
    return sorted(rows, key=lambda r: (r["session_id"] is not None, not r["pinned"],
                                       -(r["updated_at_ms"] or 0)))


def chat_of(session_id, title=None):
    # The server titles the main chat after its latest topic; it is always "main chat" here.
    if session_id is None:
        return {"session_id": None, "title": "main chat"}
    return {"session_id": session_id, "title": title or "untitled"}


def _str(p, key, required=True):
    v = p.get(key)
    if v is None and not required:
        return None
    if not isinstance(v, str) or not v:
        raise BadRequest(f"'{key}' must be a non-empty string")
    return v


def _attachments(p):
    """Validated chat.stream attachment items from a send request.

    Each entry is {filename, mime_type, data_base64}; only images the
    server accepts as uploads, at most ATTACH_MAX_COUNT of at most
    ATTACH_MAX_BYTES each. Raises BadRequest with a user-facing reason.
    """
    raw = p.get("attachments")
    if raw is None:
        return []
    if not isinstance(raw, list) or len(raw) > ATTACH_MAX_COUNT:
        raise BadRequest(f"'attachments' must be a list of at most {ATTACH_MAX_COUNT} images")
    items = []
    for a in raw:
        if not isinstance(a, dict):
            raise BadRequest("each attachment must be an object")
        mime = a.get("mime_type")
        name = a.get("filename")
        if not isinstance(name, str) or not name.strip():
            name = ("image." + mime.split("/")[1].replace("jpeg", "jpg")
                    if mime in ATTACH_MIMES else "image")
        name = name.strip()[:200]
        # Name the offending file: with several images attached, "an
        # attachment is bad" leaves the user guessing which to remove.
        if mime not in ATTACH_MIMES:
            raise BadRequest(
                f"{name}: unsupported image type {mime!r}; use PNG, JPEG, GIF or WebP")
        data = a.get("data_base64")
        if not isinstance(data, str) or not data:
            raise BadRequest(f"{name}: missing its image data")
        try:
            blob = base64.b64decode(data, validate=True)
        except (binascii.Error, ValueError):
            raise BadRequest(f"{name}: image data is not valid base64") from None
        if not blob:
            raise BadRequest(f"{name}: image is empty")
        if len(blob) > ATTACH_MAX_BYTES:
            raise BadRequest(
                f"{name} is {len(blob) / (1024 * 1024):.1f} MB; the limit is "
                f"{ATTACH_MAX_BYTES // (1024 * 1024)} MB per image")
        items.append({"type": "image", "mime_type": mime,
                      "data_base64": data, "filename": name})
    return items


def _int(p, key, default, low=1, high=500):
    v = p.get(key, default)
    if v is None:
        return default
    if isinstance(v, bool) or not isinstance(v, int) or not low <= v <= high:
        raise BadRequest(f"'{key}' must be an integer from {low} to {high}")
    return v


class Writer:
    """Writes protocol lines; events come from more than one thread."""

    def __init__(self, fh):
        self.fh = fh
        self.lock = threading.Lock()
        self.broken = False

    def send(self, obj):
        """Write one protocol line; False when it could not be written.

        Never raises: a broken pipe (app gone) or an unserializable
        result must not kill the emitting runtime/serve thread. Callers
        that owe a response check the return and answer with an error.
        """
        try:
            line = json.dumps(obj, ensure_ascii=False,
                              separators=(",", ":"), default=str)
        except (TypeError, ValueError) as e:
            log_exception("could not serialize protocol line", e)
            return False
        with self.lock:
            if self.broken:
                return False
            try:
                self.fh.write(line + "\n")
                self.fh.flush()
            except (OSError, ValueError) as e:
                # BrokenPipeError included: the reader is gone, serve's
                # stdin EOF ends the process; events until then drop.
                if not self.broken:
                    log_exception("protocol pipe write failed", e)
                self.broken = True
                return False
        return True

    def event(self, name, data):
        self.send({"event": name, "data": data})


class Tracker:
    """Turns repeated history reads of the active chat into events.

    Each final message is emitted once. Messages that `open` or `history`
    already returned count as reported, except replies that were still being
    written then: those are emitted when they finish.
    """

    def __init__(self, emit, quiet=QUIET, wait=WAIT):
        self.emit = emit
        self.quiet = quiet
        self.wait = wait
        self.close()

    def close(self):
        self.active = False
        self.session_id = None
        self.seen = set()
        self.pending = set()
        self.drafts = {}
        self.floor = 0
        self.sending = False
        self.got_reply = False
        self.baseline = 0
        self.deadline = None
        # Working/status tracking (epoch ms): when the current send/draft
        # began, the newest card seen, and the last message/draft activity.
        self.sending_since_ms = None
        self.draft_since_ms = None
        self.latest_card = None
        self.latest_card_seq = -1
        self.latest_card_at_ms = None
        self.latest_card_observed_ms = None
        self.latest_seq = -1
        self.last_activity_at_ms = None
        # Changed-activity evidence, by source ("user", "card",
        # "sending", ("draft", seq)): fingerprint of what was last
        # seen and when it last actually changed. Re-observing the
        # same draft/card/unanswered message on every poll must not
        # refresh either, or stale work would spin forever.
        self._evidence_fingerprints = {}
        self._evidence_activity = {}
        self._latest_card_fingerprint = None
        # Unanswered-user tracking: newest user seq vs newest final
        # assistant seq (pushes excluded). open_floor is the seq at
        # open; a user message past it arrived while watching. Either
        # way it only counts while changed activity is fresh (see
        # unanswered()).
        self.open_floor = 0
        self.last_user_seq = -1
        self.last_user_at_ms = None
        self.last_final_seq = -1

    def open(self, session_id, events):
        self.close()
        self.active = True
        self.session_id = session_id
        self.prime(events)
        self.open_floor = self.floor

    def _note_evidence(self, source, fingerprint, at_ms, observed=False):
        """Record changed working evidence; True only on a change.

        First sight or a content/stamp change counts as activity:
        observed live (a poll) at observation time, primed from
        history at the event's own stamp. An unchanged fingerprint
        returns False and refreshes nothing.
        """
        if self._evidence_fingerprints.get(source) == fingerprint:
            return False
        self._evidence_fingerprints[source] = fingerprint
        now_ms = _now_ms()
        candidate = now_ms if observed else _valid_ms(at_ms, now_ms)
        if candidate:
            self._evidence_activity[source] = max(
                self._evidence_activity.get(source) or 0, candidate)
        elif source not in self._evidence_activity:
            self._evidence_activity[source] = None
        return True

    def _clear_evidence(self, source):
        self._evidence_fingerprints.pop(source, None)
        self._evidence_activity.pop(source, None)

    def evidence_activity_at_ms(self):
        stamps = [at for at in self._evidence_activity.values() if at]
        return max(stamps) if stamps else None

    def _evidence_fresh(self, now_ms):
        return _activity_fresh(self.evidence_activity_at_ms(), now_ms)

    def _note_message(self, seq, m, at_ms, observed=False):
        self.latest_seq = max(self.latest_seq, seq)
        now_ms = _now_ms()
        at_ms = _valid_ms(at_ms, now_ms)
        card_changed = False
        is_card = bool(m and m.get("card") and seq >= self.latest_card_seq)
        if is_card:
            card = dict(m["card"])
            fingerprint = _card_fingerprint(seq, at_ms, card)
            card_changed = fingerprint != self._latest_card_fingerprint
            self._latest_card_fingerprint = fingerprint
            if _card_activity(card) or _card_activity(
                    card, assume_active=True):
                self._note_evidence("card", fingerprint, at_ms,
                                    observed=observed)
            else:
                # A terminal/unrelated newest card supersedes any
                # active card evidence before it.
                self._clear_evidence("card")
            self.latest_card = card
            self.latest_card_seq = seq
            self.latest_card_at_ms = at_ms
            if observed and card_changed:
                self.latest_card_observed_ms = now_ms
            elif card_changed and not observed:
                self.latest_card_observed_ms = None
        # Observation time is activity only for a genuinely new or
        # changed message/card, never for a repeated poll of the same
        # evidence.
        stamps = [s for s in (
            at_ms, now_ms if observed and (not is_card or card_changed)
            else None) if s]
        if stamps:
            self.last_activity_at_ms = max(
                [self.last_activity_at_ms or 0, *stamps])
        return at_ms

    def _note_draft(self, at_ms):
        since = at_ms or _now_ms()
        self.draft_since_ms = min(self.draft_since_ms or since, since)

    def _clear_draft(self, seq):
        self.pending.discard(seq)
        self.drafts.pop(seq, None)
        self._clear_evidence(("draft", seq))
        if not self.pending and not self.drafts:
            self.draft_since_ms = None

    def _clear_drafts_through(self, seq):
        """A final reply supersedes every draft at or before it."""
        for old in [s for s in self.pending if s <= seq]:
            self._clear_draft(old)
        for old in [s for s in self.drafts if s <= seq]:
            self._clear_draft(old)

    def _note_turn(self, ev, seq, at_ms, observed=False):
        """Track newest user / final-assistant seqs from a raw event."""
        name = ev.get("event_name")
        if name == "message.user":
            if seq >= self.last_user_seq:
                self.last_user_seq = seq
                at_ms = _valid_ms(at_ms)
                self.last_user_at_ms = at_ms or self.last_user_at_ms
                payload = _payload(ev)
                self._note_evidence(
                    "user",
                    (seq, at_ms, payload.get("display_text")
                     or payload.get("content")),
                    at_ms, observed=observed)
        elif name == "message.assistant" and _assistant_is_final(ev):
            _reply_to, push = cli.reply_relation(ev, _payload(ev))
            if not push:
                self.last_final_seq = max(self.last_final_seq, seq)
                self._clear_drafts_through(seq)
                if seq > self.last_user_seq:
                    self._clear_evidence("user")

    def unanswered(self, now_ms=None):
        """Newest user message has no final reply yet: waiting/working.

        Covers turns started on web/phone/MCP and the silent stretches
        between messages while tools/subagents run. It expires when
        no evidence in the turn has changed for
        WORKING_ACTIVITY_FRESH_MS, even if the turn started while
        this app was open; fresh draft/card activity in an older
        turn keeps it working. A timestamp-less message already at
        the tail at open has unknown age and does not spin.
        """
        if self.last_user_seq <= self.last_final_seq or self.last_user_seq < 0:
            return False
        return self._evidence_fresh(now_ms or _now_ms())

    def prime(self, events, newest=True):
        """Mark events the app already has. newest=False for an older page."""
        for ev in sorted(events, key=lambda e: e.get("seq") or 0):
            seq = ev.get("seq") or 0
            if newest:
                self.floor = max(self.floor, seq)
            m = to_message(ev)
            at_ms = self._note_message(seq, m, _event_at_ms(ev, m))
            if newest:
                self._note_turn(ev, seq, at_ms)
            if ev.get("event_name") == "message.assistant" \
                    and not _assistant_is_final(ev):
                if (newest or seq >= self.floor) and seq > self.last_final_seq:
                    # A reply still being written, whoever started it: the
                    # account is working even if this app never sent
                    # anything. (A draft on an older history page, or one
                    # a later final already superseded, is not current.)
                    self.pending.add(seq)
                    self._note_draft(at_ms)
                    self._note_evidence(
                        ("draft", seq),
                        (seq, at_ms, m["text"] if m else "",
                         _norm_status(_payload(ev).get("status"))),
                        at_ms, observed=newest and at_ms is None)
                    if m:
                        self.drafts[seq] = m["text"]
            elif m:
                self.seen.add(seq)
                self._clear_draft(seq)

    def max_seq(self):
        return max([self.floor, *self.seen, *self.pending])

    def source_since_ms(self, card_activity=None, now_ms=None):
        """Earliest actual start among fresh work sources, or None.

        No age clamp: fresh activity in a turn that started hours
        ago reports that start, not a moving window edge.
        """
        now = now_ms or _now_ms()
        if not self._evidence_fresh(now):
            return None
        stamps = []
        if self.sending and self.sending_since_ms:
            stamps.append(self.sending_since_ms)
        if (self.pending or self.drafts) and self.draft_since_ms:
            stamps.append(self.draft_since_ms)
        if card_activity and self.latest_card_at_ms:
            stamps.append(self.latest_card_at_ms)
        if self.unanswered(now) and self.last_user_at_ms:
            stamps.append(self.last_user_at_ms)
        return min(stamps) if stamps else None

    def work_state(self, now_ms=None):
        """This chat's working snapshot, in scan_events() shape."""
        now = now_ms or _now_ms()
        # Draft/card/unanswered evidence with no changed activity
        # for WORKING_ACTIVITY_FRESH_MS is abandoned/unknown, however
        # often polls re-observe it. Fresh changed activity in an
        # older turn keeps every candidate in that turn working.
        evidence_fresh = self._evidence_fresh(now)
        draft_fresh = bool(self.pending or self.drafts) and evidence_fresh
        card_activity = _card_activity(self.latest_card)
        card_fresh = bool(card_activity) and (
            _activity_fresh(self._evidence_activity.get("card"), now)
            or (evidence_fresh
                and self.latest_card_seq > self.last_user_seq
                and self.latest_card_seq > self.last_final_seq))
        if card_activity and not card_fresh:
            card_activity = None
        unanswered = self.unanswered(now)
        working = bool((self.sending and evidence_fresh) or draft_fresh
                       or card_fresh or unanswered)
        if working and not card_activity:
            card_activity = _card_activity(
                self.latest_card,
                assume_active=self.latest_card_seq >= self.latest_seq)
        return {
            "working": working,
            "since_ms": self.source_since_ms(card_activity, now),
            "card": self.latest_card, "card_seq": self.latest_card_seq,
            "card_at_ms": self.latest_card_at_ms,
            "card_activity": card_activity,
            "card_is_latest": self.latest_card_seq >= self.latest_seq
                              and self.latest_card_seq >= 0,
            "draft": draft_fresh,
            "unanswered": unanswered,
            "answered": self.last_final_seq > self.last_user_seq,
            "last_user_seq": self.last_user_seq,
            "last_final_seq": self.last_final_seq,
            "latest_seq": self.latest_seq,
            "last_activity_at_ms": self.last_activity_at_ms,
            "evidence_fingerprint": tuple(sorted(
                self._evidence_fingerprints.items(), key=lambda kv: repr(kv[0]))),
            "evidence_activity_at_ms": self.evidence_activity_at_ms(),
        }

    def update(self, events, now):
        for ev in sorted(events, key=lambda e: e.get("seq") or 0):
            seq = ev.get("seq") or 0
            m = to_message(ev)
            at_ms = _event_at_ms(ev, m)
            was_pending = seq in self.pending
            self._note_turn(ev, seq, at_ms, observed=True)
            if m is None:
                # An empty/status-less assistant draft (agent thinking or
                # running a tool before any text) maps to no message, but
                # it is work: pending must still turn on. An empty final
                # already cleared drafts via _note_turn. Only its first
                # sight or a stamp/status change is activity; the same
                # empty draft on every poll refreshes neither the
                # freshness window nor a send deadline.
                if ev.get("event_name") == "message.assistant" \
                        and not _assistant_is_final(ev) \
                        and seq > self.last_final_seq:
                    self.pending.add(seq)
                    changed = self._note_evidence(
                        ("draft", seq),
                        (seq, _valid_ms(at_ms), "",
                         _norm_status(_payload(ev).get("status"))),
                        at_ms, observed=True)
                    noted = self._note_message(
                        seq, None, at_ms, observed=changed)
                    self._note_draft(noted)
                    if self.sending and changed:
                        self.deadline = max(self.deadline, now + self.quiet)
                continue
            fresh = seq > self.floor or was_pending
            if m["final"]:
                if seq in self.seen or not fresh:
                    # A card mutating under an already-seen seq still
                    # updates working evidence (and a terminal status
                    # ends it); _note_message itself ignores an
                    # unchanged card fingerprint.
                    if m.get("card"):
                        self._note_message(seq, m, at_ms, observed=True)
                    continue
                self.seen.add(seq)
                self._clear_draft(seq)
                self._note_message(seq, m, m.get("at_ms"), observed=True)
                self.emit("message", {"session_id": self.session_id, "message": m})
                if self.sending and cli.is_reply(ev, self.baseline):
                    self.got_reply = True
                    self.deadline = now + self.quiet
            elif m["role"] == "assistant" and seq > self.last_final_seq:
                # m["at_ms"] is the effective display stamp (last text
                # update); draft_since/working evidence keep the
                # turn-start stamp they have always used.
                started_ms = _effective_at_ms(ev, _payload(ev), False)
                changed = self._note_evidence(
                    ("draft", seq),
                    (seq, _valid_ms(at_ms), m["text"],
                     _norm_status(_payload(ev).get("status"))),
                    at_ms, observed=True)
                text_changed = self.drafts.get(seq) != m["text"]
                if (fresh or seq not in self.drafts) and text_changed:
                    self.pending.add(seq)
                    self.drafts[seq] = m["text"]
                    noted = self._note_message(
                        seq, m, started_ms, observed=True)
                    self._note_draft(noted)
                    self.emit("draft", {"session_id": self.session_id, "message": m})
                    if self.sending:
                        self.deadline = max(self.deadline, now + self.quiet)
                elif changed:
                    # Same text, newer stamp/status: activity without
                    # re-emitting an identical draft.
                    self.pending.add(seq)
                    noted = self._note_message(
                        seq, m, started_ms, observed=True)
                    self._note_draft(noted)
                    if self.sending:
                        self.deadline = max(self.deadline, now + self.quiet)

    def start_send(self, baseline, now):
        self.sending = True
        self.got_reply = False
        self.baseline = baseline
        self.deadline = now + self.wait
        self.sending_since_ms = _now_ms()
        self._note_evidence("sending", self.sending_since_ms,
                            self.sending_since_ms, observed=True)
        self.last_activity_at_ms = max(
            self.last_activity_at_ms or 0, self.sending_since_ms)

    def check_idle(self, now):
        if self.sending and now >= self.deadline:
            self.sending = False
            self.sending_since_ms = None
            self._clear_evidence("sending")
            self.emit("idle", {"session_id": self.session_id, "replied": self.got_reply})
            return True
        return False


def _auth_refused(err):
    """Muse refused the account itself (connector account-health rule).

    A gateway 403 can also mean a feature is off for the account
    (email_not_enabled); only an auth-shaped code counts as a sign-out.
    """
    if isinstance(err, AuthError):
        return True
    if not isinstance(err, GatewayError):
        return False
    if err.status == 401:
        return True
    if err.status != 403:
        return False
    code, _message = server_reason(err)
    return code is None or any(word in code.lower() for word in
                               ("auth", "unauth", "forbidden", "token",
                                "session", "login"))


class Backend:
    """Handles requests and polling with one Gateway, all on one thread."""

    send_poll = SEND_POLL
    idle_poll = IDLE_POLL
    unread_poll = UNREAD_POLL
    sessions_poll = SESSIONS_POLL
    approval_poll = APPROVAL_POLL
    working_poll = WORKING_POLL
    quiet = QUIET
    wait = WAIT
    demo = False

    def __init__(self, emit, clock=time.monotonic, connect=None, cfg=None,
                 account_id=None, account_label=None):
        self.emit = emit
        self.clock = clock
        self.connect_fn = connect or cli.connect
        self.cfg = cfg
        self.account_id = account_id or (cfg or {}).get("account_id") or "default"
        self.account_label = account_label or (cfg or {}).get("account_label") or self.account_id
        self.background = False
        self.unread_count = 0
        self.tracker = Tracker(emit, quiet=self.quiet, wait=self.wait)
        self._gw = None
        self.state = None
        self.failures = 0
        self.backoff = 0
        self.reconnect_at = None
        self.next_poll = 0
        self.next_unread = 0
        self.next_sessions = 0
        self.next_approvals = 0
        # Account-wide working detection (see poll_sessions): last
        # sessions.list fingerprint per chat, and the probed working
        # state of chats other than the tracker's. Guarded by
        # _status_lock for account-row readers on request threads.
        self._sessions_seen = {}   # session_id -> (updated, snippet, status, unread)
        self._session_work = {}    # session_id -> scan_events() + probe stamps
        # Explicit sessions.list working status, by chat: fingerprint
        # (status, snippet) -> first-seen activity/grace. A repeated
        # identical status (even with a fresh updated_at_ms) does not
        # extend either. Guarded by _status_lock.
        self._session_status_evidence = {}
        # account_usage runs on the request thread, not this account's
        # runtime queue (it needs no gateway); duplicates coalesce
        # onto one in-flight fetch instead of stampeding.
        self._usage_lock = threading.Lock()
        self._usage_inflight = None   # (done, box, force) while fetching
        self.approvals_rows = []
        self.approval_failures = 0
        # Effective policy plus where it came from: the account's own
        # setting, or the global default an unset/new account inherits.
        # A cfg without the source fields (tests, demo) counts as the
        # account's own when it names a policy, else inheriting off.
        cfg = cfg or {}
        policy = cfg.get("auto_approve") or "off"
        self.auto_approve = policy if policy in \
            account_store.AUTO_APPROVE_POLICIES else "off"
        self.auto_approve_set = cfg.get("auto_approve_set")
        self.auto_approve_source = cfg.get("auto_approve_source") or (
            "account" if cfg.get("auto_approve") else "global_default")
        default = cfg.get("auto_approve_default") or "off"
        self.auto_approve_default = default if default in \
            account_store.AUTO_APPROVE_POLICIES else "off"
        self.approval_history = []   # auto-approved audit trail (this run)
        self._auto_decided = {}    # (id, revision) -> clock, server lag guard
        self._auto_failures = {}   # (id, revision) -> attempts/next_at/error
        self._auto_logged = {}     # (id, revision, policy, code) -> clock
        self._auto_reevaluate = False  # policy changed; recheck pending
        self.dictation = None
        self.voice = None
        self.voice_gateway = VoiceGateway(self._connect_voice)
        self.after = []
        self._after_local = threading.local()
        self._health = None
        # Switch-speed caches, read by the supervisor's fast path from
        # request threads while the worker thread updates them.
        self._cache_lock = threading.Lock()
        self._identity = None
        self._identity_at = 0
        self.sleep = time.sleep      # injectable for tests
        self.last_activity = 0       # clock() of last successful gateway call
        self._history_cache = {}   # session_id -> {"events", "chat", "at"}
        # Account working/status snapshot (see _account_status): guarded
        # because account rows are read from request threads while the
        # worker thread polls. _activity_at_ms is wall-clock epoch ms,
        # unlike last_activity above (monotonic, for keepalive).
        self._status_lock = threading.Lock()
        self._status_emit_lock = threading.Lock()
        self._status_seq = 0
        self._working_since_ms = None
        self._activity_at_ms = None
        self._status_snapshot = None
        # Live chat.subscribe state (agent.status/task.status): the same
        # signal behind the web app's "is working". Guarded by
        # _status_lock; the subscription thread writes, status readers
        # (worker + request threads) read.
        self._live_agent_working = False
        self._live_task_running = False
        self._live_since_ms = None
        self._live_connected = False
        self._live_disconnected_at = 0.0   # clock() when the stream died
        self._sub_thread = None
        self._sub_stop = None
        self._sub_gateway = None
        self._sub_generation = 0
        self._sub_failures = 0

    # -- state the plain chat shares (overridden by the demo) ---------------
    def load_state(self):
        return load_state((self.cfg or {}).get("chat_file"))

    def save_state(self, st):
        save_state(st, (self.cfg or {}).get("chat_file"))

    def config(self):
        if self.cfg is None:
            self.cfg = cli.load_config(self.account_id)
            self.account_label = self.cfg.get("account_label") or self.account_label
            # A backend created without cfg must still honour the
            # registry policy once its config loads; cards that arrived
            # before that are re-evaluated (see set_auto_approve).
            self.set_auto_approve(
                self.cfg.get("auto_approve") or "off",
                clear_failures=False,
                source=self.cfg.get("auto_approve_source"),
                own=self.cfg.get("auto_approve_set"),
                default=self.cfg.get("auto_approve_default"))
        return self.cfg

    def _sync_auto_approve_from_registry(self):
        """Apply the registry's current policy for this account live.

        The registry is the persisted truth (the CLI or another bridge
        may have changed it under this runtime, including the global
        default a newly imported account inherits); the row and the
        decider must never disagree. Returns True when it applied.
        """
        config_dir = (self.cfg or {}).get("config_dir")
        if not config_dir or self.demo:
            return False
        try:
            acct, registry = account_store.get_account(
                config_dir, self.account_id)
        except Exception:
            return False
        default = registry.get("auto_approve_default") or "off"
        policy, source = account_store.effective_auto_approve(acct, default)
        self.set_auto_approve(policy, clear_failures=False, source=source,
                              own=acct.get("auto_approve"), default=default)
        return True

    def run_login(self, browser=None, profile=None):
        # browser/profile pick the exact browser profile holding this
        # account's login; None keeps auth export's auto (newest) choice,
        # which for a second account usually lands on the first account.
        cli.cmd_auth_export(argparse.Namespace(
            browser=browser, profile=profile, account_target=self.account_id))

    def interval(self, name):
        """Poll cadence; background accounts poll slower, sends stay fast.

        sessions_poll is exempt from the background slowdown: it is the
        account-wide working index, and 3 s for every account is what
        keeps a side-chat turn's spinner latency under ~5 s even when
        the live subscription misses it.
        """
        base = getattr(self, name)
        if not self.background or name in ("send_poll", "working_poll",
                                           "sessions_poll"):
            return base
        return base * 2

    def download_dir(self):
        return os.path.expanduser(DOWNLOADS)

    # -- working/status ------------------------------------------------------
    def _note_activity(self, at_ms=None):
        stamp = _valid_ms(at_ms) if at_ms is not None else _now_ms()
        if stamp is None:
            stamp = _now_ms()
        with self._status_lock:
            self._activity_at_ms = max(self._activity_at_ms or 0, stamp)

    def _work_states(self, now_ms):
        """Working snapshots for every chat we know about.

        The tracker's chat plus probed states for other chats (work in a
        side chat, or started from web/phone/MCP, must light the account
        row even though the tracker polls only one chat). A probed state
        in its grace window still counts; an answered one never does
        on scan/grace evidence. Any of it expires once its changed
        activity is older than WORKING_ACTIVITY_FRESH_MS, however
        often unchanged evidence was re-observed since.
        """
        states = []
        if self.tracker.active:
            states.append(self.tracker.work_state(now_ms))
        with self._status_lock:
            probed = [dict(s) for sid, s in self._session_work.items()
                      if not (self.tracker.active
                              and sid == self.tracker.session_id)]
        for state in probed:
            activity = state.get("evidence_activity_at_ms")
            scan_working = bool(state.get("working")) \
                and _activity_fresh(activity, now_ms)
            grace_working = not state.get("answered") \
                and (state.get("grace_until_ms") or 0) > now_ms \
                and (activity is None or _activity_fresh(activity, now_ms))
            explicit_working = _activity_fresh(
                state.get("session_status_activity_at_ms"), now_ms)
            if scan_working or grace_working or explicit_working:
                states.append({**state, "working": True})
            elif state.get("last_activity_at_ms"):
                states.append({**state, "working": False,
                               "card_activity": None, "since_ms": None})
        return states

    def _account_status(self):
        """The working/activity fields of an account row (the contract).

        working (alias: thinking) is true account-wide: a send from here
        in flight, an unfinished assistant draft (empty or not), an
        active tool/browser card, or a newest user message with no final
        reply yet — in the tracked chat or any other chat the sessions
        probe found working, whoever started the turn. Activity
        priority: auth/offline/connecting from the connection, then a
        waiting approval, then tool/browser from the newest active card,
        then working, then idle.
        """
        connection = self.state[0] if self.state else "connecting"
        pending = len(self.approvals_rows)
        now_ms = _now_ms()
        states = self._work_states(now_ms)
        working_states = [s for s in states if s.get("working")]
        # Live subscription evidence (agent.status/task.status). Trusted
        # while the stream is up; after it drops, only for a short grace
        # so a dead subscription cannot spin the row forever — the poll
        # evidence above then decides.
        with self._status_lock:
            live = bool(self._live_agent_working or self._live_task_running)
            live_fresh = live and (self._live_connected or
                                   self.clock() - self._live_disconnected_at <= 15)
            live_since = self._live_since_ms if live_fresh else None
            status_seq = self._status_seq
        if live_fresh:
            working_states.append({"working": True, "since_ms": live_since,
                                   "card_activity": None, "card_at_ms": None,
                                   "last_activity_at_ms": None})
        working = bool(working_states)
        # Newest explicit card activity names the work; a status-less
        # card only does so in scan/work_state when it is that chat's
        # newest message, so an old card never relabels unrelated work.
        card_activity = None
        card_at = -1
        for state in working_states:
            if state.get("card_activity") \
                    and (state.get("card_at_ms") or 0) >= card_at:
                card_activity = state["card_activity"]
                card_at = state.get("card_at_ms") or 0
        with self._status_lock:
            if working:
                stamps = [s["since_ms"] for s in working_states
                          if s.get("since_ms")]
                since = min(stamps) if stamps else None
                # Stable once set (only an earlier actual start
                # replaces it), with no age clamp: fresh activity in
                # a multi-hour turn reports when the turn began.
                if not self._working_since_ms or (
                        since and since < self._working_since_ms):
                    self._working_since_ms = since or now_ms
                working_since = self._working_since_ms
            else:
                self._working_since_ms = None
                working_since = None
            last_activity = max(
                [self._activity_at_ms or 0,
                 self.tracker.last_activity_at_ms or 0]
                + [s.get("last_activity_at_ms") or 0 for s in states]) or None
            self._activity_at_ms = last_activity
        if connection == "auth_needed":
            activity = "auth"
        elif connection == "offline":
            activity = "offline"
        elif connection != "online":
            activity = "connecting"
        elif pending:
            activity = "approval"
        elif card_activity:
            activity = card_activity
        elif working:
            activity = "working"
        else:
            activity = "idle"
        return {
            "id": self.account_id,
            "account_id": self.account_id,
            "connection": connection,
            "working": working,
            "thinking": working,
            "working_since": working_since,
            "last_activity_at": last_activity,
            "activity": activity,
            "activity_label": ACTIVITY_LABELS[activity],
            "pending_approvals": pending,
            "approvals": pending,
            "auto_approve": self.auto_approve,
            "auto_approve_set": getattr(self, "auto_approve_set", None),
            "auto_approve_source": getattr(
                self, "auto_approve_source", "global_default"),
            "auto_approve_default": getattr(
                self, "auto_approve_default", "off"),
            "unread": self.unread_count,
            "status_seq": status_seq,
        }

    def _refresh_account_status(self):
        """Emit account_status when the snapshot changed; dedupe polls.

        last_activity_at is deliberately not part of the snapshot: draft
        text growing every poll must not spam the app. The row (accounts
        method) always carries the fresh value. Compute+emit are
        serialized and each emitted snapshot carries a rising
        status_seq, so a subscription-thread update and a poll update
        can never reach the app out of order (the app also drops rows
        whose status_seq is older than the last event it applied).
        """
        with self._status_emit_lock:
            status = self._account_status()
            snapshot = tuple(status[key] for key in (
                "connection", "working", "thinking", "working_since",
                "activity", "pending_approvals", "approvals", "unread",
                "auto_approve", "auto_approve_set", "auto_approve_source",
                "auto_approve_default"))
            with self._status_lock:
                if snapshot == self._status_snapshot:
                    return False
                self._status_snapshot = snapshot
                self._status_seq += 1
                status["status_seq"] = self._status_seq
            self.emit("account_status", status)
            return True

    # -- live subscription (chat.subscribe) ---------------------------------
    # The web app's "⌘ is working" is agent.status activity_code
    # "working" on this stream, alongside task.status, sessions.updated
    # and approvals.snapshot. One persistent subscription per account on
    # the same multiplexed gateway socket gives near-realtime spinner
    # on/off; the adaptive polls remain the fallback for side chats and
    # for whenever the stream is down. No session_id is sent: like the
    # web client's main subscription, this is the account-level feed
    # (main-chat deltas plus account signals); threaded work still
    # surfaces through sessions.updated + the 3 s sessions poll.
    _SUB_CAPABILITIES = ["hotel_results", "chat_cancel", "delta_stream",
                         "custom_reactions",
                         "custom_reactions_facebook_thumbs_up_v1",
                         "voice_reply_captions", "voice_user_live_transcript"]

    def _start_subscription(self, gw):
        if self.demo or not hasattr(gw, "subscribe_records"):
            return
        with self._status_lock:
            if self._sub_gateway is gw and self._sub_thread is not None \
                    and self._sub_thread.is_alive():
                return
            self._sub_generation += 1
            generation = self._sub_generation
            stop = threading.Event()
            self._sub_stop = stop
            self._sub_gateway = gw
            thread = threading.Thread(
                target=self._subscription_loop, args=(gw, generation, stop),
                name=f"muse-subscribe-{self.account_id}", daemon=True)
            self._sub_thread = thread
        thread.start()

    def _stop_subscription(self):
        with self._status_lock:
            self._sub_generation += 1
            if self._sub_stop is not None:
                self._sub_stop.set()
            self._sub_stop = None
            self._sub_gateway = None
            self._live_connected = False
            self._live_disconnected_at = self.clock()
            self._live_agent_working = False
            self._live_task_running = False
            self._live_since_ms = None

    def _subscription_current(self, gw, generation, stop):
        return (not stop.is_set() and generation == self._sub_generation
                and self._gw is gw)

    def _subscription_loop(self, gw, generation, stop):
        cursors = {"stream": 0, "chat": 0}
        backoff = 1
        while self._subscription_current(gw, generation, stop):
            clean_end = False
            try:
                gw.subscribe_records(
                    "chat.subscribe",
                    body={"after_stream_seq": cursors["stream"],
                          "after_chat_event_seq": cursors["chat"],
                          "capabilities": list(self._SUB_CAPABILITIES)},
                    on_record=lambda rec: self._live_record(
                        rec, gw, generation, stop, cursors),
                    stop_event=stop)
                # Server ended the stream (its requestTimeoutMs is 30 s,
                # so this is routine): resubscribe from the cursors.
                clean_end = True
                backoff = 1
            except BaseException as e:
                if not self._subscription_current(gw, generation, stop):
                    return
                with self._status_lock:
                    self._sub_failures += 1
                    failures = self._sub_failures
                if failures == 1:
                    log_exception(
                        f"live subscription failed for {self.account_id} "
                        "(poll fallback stays on)", e)
                if getattr(gw, "dead", False):
                    # Wake the worker so it redials and a fresh gateway
                    # gets a fresh subscription.
                    now = self.clock()
                    self.next_poll = min(self.next_poll, now)
                    self.next_sessions = min(self.next_sessions, now)
                    return
            with self._status_lock:
                self._live_connected = False
                self._live_disconnected_at = self.clock()
            self._refresh_account_status()
            if stop.wait(0.1 if clean_end else backoff):
                return
            if not clean_end:
                backoff = min(backoff * 2, 15)

    def _live_record(self, rec, gw, generation, stop, cursors):
        if not self._subscription_current(gw, generation, stop):
            return
        payload = rec.get("payload") if isinstance(rec.get("payload"), dict) else {}
        duplicate = False
        for key, fields in (("stream", ("seq", "stream_seq")),
                            ("chat", ("chat_event_seq",))):
            for field in fields:
                for src in (rec, payload):
                    value = src.get(field)
                    if isinstance(value, (int, float)) and not isinstance(value, bool):
                        # A replayed record at/behind the cursor is
                        # not new activity (see delta inference below).
                        if cursors[key] and int(value) <= cursors[key]:
                            duplicate = True
                        cursors[key] = max(cursors[key], int(value))
        name = str(rec.get("event") or rec.get("event_name")
                   or rec.get("type") or "")
        ts_ms = _valid_ms(rec.get("ts_ms") or payload.get("ts_ms")
                          or rec.get("occurred_at_ms"))
        now = self.clock()
        with self._status_lock:
            self._live_connected = True
            self._sub_failures = 0
        if name == "agent.status":
            code = _norm_status(payload.get("activity_code")
                                or payload.get("status"))
            text = str(payload.get("activity_text") or "").lower()
            with self._status_lock:
                if code == "working" or "is working" in text:
                    if not self._live_agent_working:
                        self._live_since_ms = ts_ms or _now_ms()
                    self._live_agent_working = True
                elif code:
                    self._live_agent_working = False
                    if not self._live_task_running:
                        self._live_since_ms = None
            self._note_activity(ts_ms)
            if code == "working":
                # Confirm with history/sessions promptly; the spinner
                # itself lights from this event alone.
                self.next_poll = min(self.next_poll, now)
                self.next_sessions = min(self.next_sessions, now + 1)
            self._refresh_account_status()
        elif name == "task.status":
            status = _norm_status(payload.get("status"))
            with self._status_lock:
                if status == "running" or _is_active_status(status):
                    if not self._live_task_running:
                        self._live_since_ms = self._live_since_ms or ts_ms or _now_ms()
                    self._live_task_running = True
                elif status:
                    self._live_task_running = False
                    if not self._live_agent_working:
                        self._live_since_ms = None
            self._note_activity(ts_ms)
            self.next_poll = min(self.next_poll, now)
            self._refresh_account_status()
        elif name == "sessions.updated":
            # Work may have started in a side chat: probe account-wide
            # on the next worker tick (<=1 s) instead of the 3 s poll.
            self.next_sessions = min(self.next_sessions, now)
            self._note_activity(ts_ms)
        elif name == "approvals.snapshot":
            self.next_approvals = min(self.next_approvals, now)
            self._note_activity(ts_ms)
        elif name.startswith("delta.") or name.startswith("message."):
            self.next_poll = min(self.next_poll, now)
            # Inference only fires on a genuinely new record; it
            # never refreshes itself between records, and a replay
            # behind the cursor does not resurrect working.
            if name != "delta.message_done" and not duplicate:
                with self._status_lock:
                    if not self._live_agent_working:
                        self._live_since_ms = self._live_since_ms or ts_ms or _now_ms()
                    self._live_agent_working = True
                self._refresh_account_status()
        elif name in ("res", "subscribed") or payload.get("subscribed"):
            self._refresh_account_status()

    # -- connection --------------------------------------------------------
    def set_state(self, state, detail=None):
        if (state, detail) != self.state:
            self.state = (state, detail)
            self._note_activity()
            self.emit("connection", {"state": state, "detail": detail})
            self._refresh_account_status()

    def _refresh_cookies_from_source(self):
        """Re-read this account's login from its source Chrome profile.

        The user may have just signed in again in that profile while
        the saved jar (and its VM/token pairing) is the stale one the
        gateway refuses with HTTP 400. Throttled, and only a changed
        hatch_sess counts: re-importing the same cookie cannot help.
        Returns True when a fresh jar was written.
        """
        if self.demo:
            return False
        now = self.clock()
        if now - getattr(self, "_cookie_refresh_at", 0) < 300:
            return False
        self._cookie_refresh_at = now
        config_dir = (self.cfg or {}).get("config_dir")
        if not config_dir:
            return False
        try:
            acct, _registry = account_store.get_account(
                config_dir, self.account_id)
        except Exception:
            return False
        browser, profile = acct.get("login_browser"), \
            acct.get("login_profile")
        if not browser or not profile:
            return False
        try:
            jar, _source = browsers.read_profile_login(browser, profile)
        except Exception as e:
            log_exception(
                f"refreshing cookies for {self.account_id} from "
                f"{browser} profile '{profile}' failed", e)
            return False
        fresh = next((c["value"] for c in account_store.dedupe_jar(jar)
                      if c["name"] == "hatch_sess"), None)
        if not fresh:
            return False
        cfg = self.config()
        try:
            saved = load_cookies(cfg["cookies_file"])
        except Exception:
            saved = ""
        if f"hatch_sess={fresh}" in saved:
            return False   # same login already saved; nothing to gain
        paths = account_store.account_paths(config_dir, acct)
        account_store.write_cookie_jar(cfg["cookies_file"], jar)
        usage_store.clear_usage_cache(self.account_id)
        cli._drop_tokens(paths["tokens_file"])
        cli._clear_vm_pin(cfg)
        self.emit("log", {"level": "info", "text":
            f"Refreshed {self.account_label}'s login from "
            f"{browser} profile '{profile}' and reconnecting…"})
        return True

    def gw(self):
        if self._gw is not None and getattr(self._gw, "dead", False):
            self.drop_gw()   # wire died under us; dial a fresh session
        if self._gw is None:
            self.set_state("connecting")
            try:
                try:
                    self._gw = self.connect_fn(self.config())
                except GatewayError as e:
                    if e.status not in (400, 401, 403) \
                            or not self._refresh_cookies_from_source():
                        raise
                    self._gw = self.connect_fn(self.config())
            except AuthError as e:
                self.reconnect_at = None
                self.note_health("signed_out")
                self.set_state("auth_needed", str(e))
                raise
            except Exception as e:
                # A refused dial / network failure is not a sign-out
                # (connector account-health): unknown, retry later.
                self.note_health("signed_out" if _auth_refused(e) else "unknown")
                self.set_state("offline", "Mất kết nối tới Muse, đang thử lại…"
                               if is_transient(e) else _clean_error(e))
                raise
            self.failures, self.backoff, self.reconnect_at = 0, 0, None
            now = self.clock()
            self.last_activity = now
            self.next_poll, self.next_unread = now, now + self.unread_poll
            # First sessions probe soon (catch work already in flight at
            # startup), staggered by account so seven accounts connecting
            # at once do not all list sessions in the same second.
            stagger = (sum(self.account_id.encode()) % 30) / 10
            self.next_sessions = now + 0.2 + stagger
            self.next_approvals = now + (2 if self.background else 1)
            self.approval_failures = 0
            # A fresh connection earns waiting cards a fresh decide
            # attempt; failures from the dead wire must not stick.
            self._auto_failures = {}
            if self.approvals_rows:
                self._auto_reevaluate = True
            self.note_health("signed_in", vm_id=self._gw.vm_id)
            self.set_state("online")
            self._start_subscription(self._gw)
        return self._gw

    def drop_gw(self):
        self._stop_subscription()
        if self._gw is not None:
            try:
                self._gw.close()
            except Exception:
                pass
            self._gw = None

    def close(self):
        if self.dictation is not None:
            self.dictation.close()
            self.dictation = None
        self.voice_gateway.close()
        if self.voice is not None:
            self.voice.close()
            self.voice = None
        self.drop_gw()

    def note_health(self, status, vm_id=None, identity_name=None):
        """Persist the health verdict to the registry, once per change."""
        if self.demo or status == self._health:
            return
        config_dir = (self.cfg or {}).get("config_dir")
        if not config_dir:
            return
        self._health = status
        try:
            account_store.mark_checked(config_dir, self.account_id,
                                       status=status, vm_id=vm_id,
                                       identity_name=identity_name)
        except Exception:
            pass   # health bookkeeping never breaks the account itself

    def auth_lost(self, err):
        self.drop_gw()
        self.reconnect_at = None
        self.note_health("signed_out")
        self.set_state("auth_needed", str(err))

    def failed(self, err):
        if _auth_refused(err):
            self.auth_lost(err)
            return
        if is_transient(err):
            # Dead wire: drop it and let tick() redial with backoff.
            # State event only — no toast per poll failure.
            self.drop_gw()
            self.backoff = min(BACKOFF_MAX, self.backoff * 2 or 2)
            self.reconnect_at = self.clock() + self.backoff
            self.set_state("offline", "Mất kết nối tới Muse, đang thử lại…")
            return
        self.failures += 1
        if self.failures < FAILS_OFFLINE:
            return
        self.note_health("unknown")
        self.drop_gw()
        self.backoff = min(BACKOFF_MAX, self.backoff * 2 or 2)
        self.reconnect_at = self.clock() + self.backoff
        self.set_state("offline", _clean_error(err))

    def reconnect(self):
        try:
            self.gw()
        except AuthError:
            pass
        except Exception:
            self.backoff = min(BACKOFF_MAX, self.backoff * 2 or 2)
            self.reconnect_at = self.clock() + self.backoff

    # -- the worker loop's periodic work -------------------------------------
    def next_wake(self):
        now = self.clock()
        times = [now + 1]
        if self.reconnect_at is not None:
            times.append(self.reconnect_at)
        elif self._gw is not None:
            times.append(self.next_unread)
            times.append(self.next_sessions)
            times.append(self.next_approvals)
            if self.tracker.active:
                times.append(self.next_poll)
        if self.tracker.sending:
            times.append(self.tracker.deadline)
        return min(times)

    def tick(self):
        # A policy that became ready after cards were already waiting
        # (late config load, CLI/global-default change synced via the
        # account row) re-evaluates those cards here, on the worker
        # thread that owns the gateway — not on a request thread.
        if getattr(self, "_auto_reevaluate", False):
            self._auto_reevaluate = False
            if self.approvals_rows:
                self.publish_approvals(list(self.approvals_rows))
        self.expire_approvals()
        now = self.clock()
        if (self._gw is not None and self.reconnect_at is None
                and self.last_activity
                and now - self.last_activity > KEEPALIVE_IDLE
                and not self.tracker.sending):
            # Idle sockets die silently server-side; redial before the
            # next send discovers it as a WS_RECV timeout. Polls normally
            # keep last_activity fresh, so this only fires when they stall.
            self.drop_gw()
            self.reconnect_at = now
        if self.reconnect_at is not None:
            if now >= self.reconnect_at:
                self.reconnect()
        elif self._gw is not None:
            if self.tracker.active and now >= self.next_poll:
                self.poll()
            if self._gw is not None and now >= self.next_sessions:
                self.poll_sessions()
            if self._gw is not None and now >= self.next_unread:
                self.poll_unread()
            if self._gw is not None and now >= self.next_approvals:
                self.poll_approvals()
        self.expire_approvals()
        if self.tracker.check_idle(self.clock()):
            self.next_poll = self.clock() + self.interval("idle_poll")
        # Catches idle and anything open/history/send changed since the
        # last tick; the snapshot dedupe keeps this from spamming.
        self._refresh_account_status()

    def poll(self):
        t = self.tracker
        try:
            events = self.history_events(t.session_id, POLL_LIMIT)
        except AuthError as e:
            self.auth_lost(e)
            return
        except GatewayError as e:
            if is_not_found(e) and t.session_id:
                self.chat_gone(t.session_id)
                self.emit("log", {"level": "warn", "text": "This chat was deleted."})
            else:
                self.failed(e)
            return
        except Exception as e:
            self.failed(e)
            return
        finally:
            self.next_poll = self.clock() + (self.send_poll if t.sending else self.interval("idle_poll"))
        self.failures = 0
        self.last_activity = self.clock()
        self.cache_history(t.session_id, events)
        t.update(events, self.clock())
        self._refresh_account_status()
        if not t.sending:
            # Adaptive: a working tracked chat is re-read every 2 s so
            # the spinner drops within ~2 s of the final reply even if
            # the live idle event is missed; idle relaxes to 4/8 s.
            working = t.work_state()["working"] or self._live_agent_working \
                or self._live_task_running
            self.next_poll = self.clock() + (
                self.working_poll if working else self.interval("idle_poll"))

    def fetch_approvals(self):
        # A hung sentinel must not block the single worker thread for the route's 30 s.
        d = self.gw().call_json("egress.approvals", body={}, timeout=5)
        return normalize_approvals(d, int(time.time() * 1000))

    # Auto-decide attempts per (approval id, revision): a transient
    # decide failure retries a bounded number of times instead of
    # silently leaving the card manual forever.
    AUTO_DECIDE_ATTEMPTS = 3
    AUTO_DECIDE_BACKOFF = (2, 5)

    def set_auto_approve(self, policy, clear_failures=True, source=None,
                         own="__keep__", default=None):
        """Apply this account's effective policy live.

        Registry writes are the caller's. `source`/`own`/`default`
        describe where the policy came from (the account itself vs the
        global default it inherits) for account rows and card reasons.
        A change schedules waiting cards for re-evaluation on the
        worker tick and pulls the next approvals poll to now, so a
        card that arrived before the policy was ready is decided as
        soon as it is — without deciding from a request thread, which
        would race the worker's gateway.
        """
        if policy not in account_store.AUTO_APPROVE_POLICIES:
            policy = "off"
        changed = policy != self.auto_approve
        self.auto_approve = policy
        if source in ("account", "global_default"):
            self.auto_approve_source = source
        elif clear_failures:
            # A direct set (TUI/CLI path) is the account's own policy.
            self.auto_approve_source = "account"
            own = policy
        if own != "__keep__":
            self.auto_approve_set = own
        if default in account_store.AUTO_APPROVE_POLICIES:
            self.auto_approve_default = default
        if self.cfg is not None:
            self.cfg["auto_approve"] = policy
            self.cfg["auto_approve_set"] = self.auto_approve_set
            self.cfg["auto_approve_source"] = self.auto_approve_source
            self.cfg["auto_approve_default"] = self.auto_approve_default
        if clear_failures or changed:
            # Re-evaluate waiting cards from scratch: a card whose
            # decide failed under the old policy gets a fresh chance.
            self._auto_failures = {}
        if changed:
            self._auto_reevaluate = True
            self.next_approvals = min(self.next_approvals, self.clock())
            self._refresh_account_status()
        return changed

    def _annotate_approval(self, row, blocked):
        code, reason = blocked if blocked else (None, None)
        return {**row, "auto_approve_policy": self.auto_approve,
                "auto_approve_source": getattr(
                    self, "auto_approve_source", "global_default"),
                "auto_approve_default": getattr(
                    self, "auto_approve_default", "off"),
                "auto_approve_risk": approval_risk(row),
                # auto_approve_reason/code are the short names; the
                # _blocked_ spellings stay for existing picker code.
                "auto_approve_code": code,
                "auto_approve_reason": reason,
                "auto_approve_blocked_code": code,
                "auto_approve_blocked_reason": reason}

    def _log_auto_blocked(self, row, blocked, now):
        """One stderr (tui.log) line per card/policy/reason, deduped.

        publish_approvals runs on every poll and tick, so without the
        dedupe a manual card would spam the log; with it, the log
        still answers "why is this card asking me?" exactly once per
        distinct reason.
        """
        code, reason = blocked
        key = (row["id"], row.get("revision"), self.auto_approve, code)
        logged = getattr(self, "_auto_logged", None)
        if logged is None:
            logged = self._auto_logged = {}
        if key in logged and now - logged[key] < 600:
            return
        logged[key] = now
        try:
            print(f"muse-cli bridge: auto-approve not deciding "
                  f"{row['id']} for {self.account_id} "
                  f"(policy={self.auto_approve} "
                  f"source={getattr(self, 'auto_approve_source', '?')} "
                  f"default={getattr(self, 'auto_approve_default', '?')} "
                  f"code={code}): {reason} "
                  f"[{row.get('action') or row.get('title') or ''}]",
                  file=sys.stderr, flush=True)
        except Exception:
            pass

    def publish_approvals(self, rows):
        rows = self._auto_approve(rows)
        if rows != self.approvals_rows:
            self.approvals_rows = rows
            self._note_activity()
            self.emit("approvals", {"pending": rows})
        self._refresh_account_status()

    def _auto_approve(self, rows):
        """Decide eligible cards per this account's opt-in policy.

        Every card path funnels here through publish_approvals: the
        focused/background poll, the approvals.snapshot-triggered
        read, the F2 `approvals` method, orchestrator dispatch of
        `approvals`, and the tick re-evaluation after a late policy
        load. Returns the rows still needing the user, each annotated
        with auto_approve_policy/source/risk and the blocked
        code+reason (auto_approve_reason) for the picker, and logged
        once to stderr. Every auto-decision is emitted as
        auto_approved plus a log toast, written to stderr, and kept
        in approval_history. A card already decided here is filtered
        out even if the server still lists it (eventual consistency
        must not resurrect it as a manual F2 card); a transient decide
        failure retries a bounded number of times with a toast, then
        leaves the card manual with the failure as its reason. While
        the gateway is down no decide is attempted at all — burning
        the retry budget on a dead connection used to leave the card
        manual forever after reconnect.
        """
        now = self.clock()
        # Prune decided/failure/log memory so a long run cannot grow
        # it without bound; ten minutes covers server-side lag.
        self._auto_decided = {k: at for k, at in self._auto_decided.items()
                              if now - at < 600}
        if getattr(self, "_auto_logged", None):
            self._auto_logged = {
                k: at for k, at in self._auto_logged.items()
                if now - at < 600}
        keep = []
        for row in rows:
            key = (row["id"], row.get("revision"))
            if key in self._auto_decided:
                continue
            blocked = auto_approve_blocked(
                row, self.auto_approve,
                source=getattr(self, "auto_approve_source", None),
                default=getattr(self, "auto_approve_default", None))
            if blocked is not None:
                self._log_auto_blocked(row, blocked, now)
                keep.append(self._annotate_approval(row, blocked))
                continue
            if self._gw is None:
                blocked = ("waiting_connection",
                           "Auto-approve will decide this card once "
                           "the account reconnects.")
                self._log_auto_blocked(row, blocked, now)
                keep.append(self._annotate_approval(row, blocked))
                continue
            failure = self._auto_failures.get(key)
            if failure and (failure["attempts"] >= self.AUTO_DECIDE_ATTEMPTS
                            or now < failure["next_at"]):
                blocked = (
                    "decide_failed",
                    f"Auto-approve could not decide this card "
                    f"({failure['error']}); review it manually.")
                self._log_auto_blocked(row, blocked, now)
                keep.append(self._annotate_approval(row, blocked))
                continue
            option = allow_once_option(row)
            try:
                self._decide(row, option)
            except Exception as e:
                attempts = (failure or {}).get("attempts", 0) + 1
                # Auth/connection failures are not the card's fault:
                # they retry after reconnect instead of exhausting.
                transient = is_transient(e) or isinstance(e, AuthError) \
                    or _auth_refused(e) or (
                        isinstance(e, GatewayError)
                        and (e.status == 429 or (e.status or 0) >= 500))
                retrying = transient and attempts < self.AUTO_DECIDE_ATTEMPTS
                backoff = self.AUTO_DECIDE_BACKOFF[
                    min(attempts - 1, len(self.AUTO_DECIDE_BACKOFF) - 1)]
                self._auto_failures[key] = {
                    "attempts": attempts if transient
                    else self.AUTO_DECIDE_ATTEMPTS,
                    "next_at": now + backoff, "error": str(e)}
                self.emit("log", {"level": "warn" if retrying else "error",
                                  "text":
                    f"Auto-approve failed for "
                    f"{row.get('action') or row['id']} "
                    f"({self.account_label}, attempt {attempts}/"
                    f"{self.AUTO_DECIDE_ATTEMPTS}): {e}"
                    + (" — retrying…" if retrying
                       else " — review it manually (F2).")})
                log_exception(
                    f"auto-approve decide failed for {self.account_id} "
                    f"approval {row['id']}", e)
                blocked = (
                    "decide_failed",
                    f"Auto-approve could not decide this card ({e}); "
                    + ("retrying automatically." if retrying
                       else "review it manually."))
                self._log_auto_blocked(row, blocked, now)
                keep.append(self._annotate_approval(row, blocked))
                continue
            self._auto_decided[key] = now
            self._auto_failures.pop(key, None)
            entry = {"id": row["id"], "account_id": self.account_id,
                     "action": row.get("action"),
                     "title": row.get("title"), "risk": approval_risk(row),
                     "policy": self.auto_approve,
                     "source": getattr(self, "auto_approve_source", None),
                     "decision": option.get("kind") if option else None,
                     "at_ms": int(time.time() * 1000)}
            self.approval_history.append(entry)
            self.emit("auto_approved", entry)
            self.emit("log", {"level": "info", "text":
                f"Auto-approved {entry['action'] or entry['title']} "
                f"({self.account_label})"})
            try:
                print(f"muse-cli bridge: auto-approved {row['id']} for "
                      f"{self.account_id} (policy={self.auto_approve} "
                      f"decision={entry['decision']}): "
                      f"{entry['action'] or entry['title'] or ''}",
                      file=sys.stderr, flush=True)
            except Exception:
                pass
        return keep

    def _decide(self, row, opt):
        body = {"approval_id": row["id"], "decision": opt["kind"],
                "notification_channel": "ui"}
        if row.get("revision") is not None:
            body["expected_message_revision"] = row["revision"]
        if opt.get("scope"):
            body["always_scope"] = opt["scope"]
        self.gw().call_json("egress.approval.decide",
                            path_params={"approval_id": row["id"]}, body=body)

    def expire_approvals(self):
        now_ms = int(time.time() * 1000)
        self.publish_approvals([row for row in self.approvals_rows
                                if not _approval_expired(row["expires_at_ms"], now_ms)])

    def _approval_backoff(self):
        self.approval_failures += 1
        self.next_approvals = self.clock() + min(
            BACKOFF_MAX, self.approval_poll * 2 ** min(self.approval_failures, 4))

    def poll_approvals(self):
        self.next_approvals = self.clock() + self.interval("approval_poll")
        try:
            rows = self.fetch_approvals()
        except AuthError as e:
            self.auth_lost(e)
            return
        except Exception as e:
            if _auth_refused(e):
                self.auth_lost(e)
                return
            # Sentinel may be absent for an account; keep chat online and retry.
            self._approval_backoff()
            return
        self.approval_failures = 0
        self.publish_approvals(rows)

    def poll_unread(self):
        self.next_unread = self.clock() + self.unread_poll
        try:
            d = self._gw.call_json("chat.unread_count")
        except AuthError as e:
            self.auth_lost(e)
            return
        except Exception as e:
            self.failed(e)
            return
        self.failures = 0
        self.last_activity = self.clock()
        if isinstance(d, dict):
            for key in ("total", "unread", "count", "unread_count"):
                if isinstance(d.get(key), (int, float)):
                    self.unread_count = int(d[key])
                    break
        self.emit("unread", d)
        self._refresh_account_status()

    # -- account-wide working detection --------------------------------------
    # The tracker polls one chat; work in any other chat (side chat, or a
    # turn started on web/phone/MCP in a chat this app is not showing)
    # was invisible, so every account row read idle. sessions.list is
    # the account-wide index: poll it every sessions_poll (3 s, every
    # account) and probe history only for chats that
    # look active. Unread stays on chat.unread_count: per-session
    # unread_count sums are not proven to be the same total.
    def poll_sessions(self):
        self.next_sessions = self.clock() + self.interval("sessions_poll")
        try:
            d = self._gw.call_json("sessions.list")
        except AuthError as e:
            self.auth_lost(e)
            return
        except Exception as e:
            if _auth_refused(e):
                self.auth_lost(e)
            else:
                # History/approvals/unread polls already health-check the
                # wire; a sessions failure alone must not count the
                # account offline. Back off and try again later.
                self.next_sessions = self.clock() + BACKOFF_MAX
            return
        self.last_activity = self.clock()
        rows = d.get("sessions") if isinstance(d, dict) else None
        if not isinstance(rows, list):
            return
        now_ms = _now_ms()
        suspects = []
        seen_ids = set()
        for row in rows:
            if not isinstance(row, dict) or row.get("archived"):
                continue
            sid = None if is_main(row) else row.get("session_id")
            if not is_main(row) and not (isinstance(sid, str) and sid):
                continue   # a side chat without an id cannot be probed
            seen_ids.add(sid)
            updated = _valid_ms(row.get("updated_at_ms"), now_ms) or 0
            # status "active" is the session lifecycle (every demo/real
            # row carries it), not work; only an explicit working-ish
            # status is a suspect on its own.
            status = _norm_status(row.get("status"))
            fingerprint = (updated, row.get("snippet") or "",
                           status, row.get("unread_count") or 0)
            previous = self._sessions_seen.get(sid)
            self._sessions_seen[sid] = fingerprint
            if self.tracker.active and sid == self.tracker.session_id:
                continue   # the tracker poll already reads this chat
            with self._status_lock:
                known = dict(self._session_work.get(sid) or {})
            changed = previous is not None and previous != fingerprint
            first_recent = previous is None and updated \
                and now_ms - updated <= WORKING_PROBE_RECENT_MS
            status_working = status in _CARD_ACTIVE - {"active", "waiting"} \
                or status in ("busy", "generating")
            reprobe = known.get("working") and self.clock() \
                - (known.get("probed_at") or 0) >= WORKING_REPROBE
            if status_working:
                # Explicit working-ish session status is evidence on its
                # own, even if the history probe below fails. Only a
                # changed status/snippet is new activity: the same
                # status on every poll (with a fresh updated_at_ms
                # from title/read changes) must not reset its
                # freshness window or grace.
                status_fingerprint = (status, row.get("snippet") or "")
                with self._status_lock:
                    prev = self._session_work.get(sid) or {}
                    evidence = self._session_status_evidence.get(sid)
                    if not evidence or evidence[0] != status_fingerprint:
                        evidence = (
                            status_fingerprint, now_ms,
                            now_ms + WORKING_GRACE_MS,
                            prev.get("since_ms") if (
                                (prev.get("grace_until_ms") or 0) > now_ms
                                or _activity_fresh(
                                    prev.get("evidence_activity_at_ms"),
                                    now_ms)
                                or _activity_fresh(
                                    prev.get(
                                        "session_status_activity_at_ms"),
                                    now_ms))
                            else None)
                        self._session_status_evidence[sid] = evidence
                    _fp, status_activity, status_grace, status_since = evidence
                    self._session_work[sid] = {
                        **prev, "working": True, "answered": False,
                        "since_ms": (prev.get("since_ms") or status_since
                                     or updated or now_ms),
                        # Scan evidence/grace in prev stay untouched;
                        # explicit status carries its own stamps so a
                        # probe overwrite cannot make either look new.
                        "evidence_activity_at_ms": prev.get(
                            "evidence_activity_at_ms") or status_activity,
                        "grace_until_ms": prev.get("grace_until_ms")
                        or status_grace,
                        "session_status_fingerprint": status_fingerprint,
                        "session_status_activity_at_ms": status_activity,
                        "session_status_grace_until_ms": status_grace,
                        "last_activity_at_ms": prev.get(
                            "last_activity_at_ms") or updated or None,
                        "probed_at": prev.get("probed_at") or 0}
            else:
                with self._status_lock:
                    if self._session_status_evidence.pop(sid, None) is not None:
                        prev = self._session_work.get(sid)
                        if prev is not None:
                            prev = {**prev,
                                    "session_status_fingerprint": None,
                                    "session_status_activity_at_ms": None,
                                    "session_status_grace_until_ms": None}
                            if prev.get("session_status_only"):
                                prev.update(working=False, grace_until_ms=None)
                            self._session_work[sid] = prev
            if changed or first_recent or status_working or reprobe:
                suspects.append((updated, sid, row))
        # Chats that vanished (deleted/archived) stop counting as work.
        with self._status_lock:
            for sid in [s for s in self._session_work if s not in seen_ids]:
                del self._session_work[sid]
            for sid in [s for s in self._sessions_seen if s not in seen_ids]:
                del self._sessions_seen[sid]
            for sid in [s for s in self._session_status_evidence
                        if s not in seen_ids]:
                del self._session_status_evidence[sid]
        # Newest first, at most 3 history probes per poll per account:
        # a burst across many chats spreads over the next polls instead
        # of hammering the gateway (their fingerprints stay changed
        # only until probed, so re-mark the rest unseen).
        suspects.sort(key=lambda item: -item[0])
        for _updated, sid, row in suspects[3:]:
            self._sessions_seen.pop(sid, None)
        for _updated, sid, row in suspects[:3]:
            if self._gw is None:
                break
            self._probe_session(sid, row)
        self._refresh_account_status()

    def _probe_session(self, sid, row=None):
        """Read one non-tracked chat's newest history; record its work."""
        try:
            events = self.history_events(sid, POLL_LIMIT)
        except AuthError as e:
            self.auth_lost(e)
            return
        except Exception as e:
            if _auth_refused(e):
                self.auth_lost(e)
            elif is_not_found(e) and sid:
                with self._status_lock:
                    self._session_work.pop(sid, None)
                    self._session_status_evidence.pop(sid, None)
            # Other failures keep the last known state; the next
            # sessions change (or working reprobe) retries.
            return
        self.last_activity = self.clock()
        self.cache_history(sid, events)
        now_ms = _now_ms()
        updated = _valid_ms((row or {}).get("updated_at_ms"), now_ms)
        state = scan_events(events, now_ms=now_ms,
                            session_updated_ms=updated)
        with self._status_lock:
            previous = self._session_work.get(sid) or {}
            # Repeated observation of unchanged evidence is not new
            # activity: preserve its first-seen activity and grace,
            # even if session_updated_ms is fresh again. Only a
            # fingerprint change (seqs/content/activity stamps) or
            # genuinely newer evidence extends either.
            changed = state.get("evidence_fingerprint") != previous.get(
                "evidence_fingerprint")
            activity = state.get("evidence_activity_at_ms")
            if not changed and previous.get("evidence_activity_at_ms"):
                activity = previous["evidence_activity_at_ms"]
                state["evidence_activity_at_ms"] = activity
            elif state["working"] and activity is None:
                # Timestamp-less evidence first seen/changed now:
                # bounded from here, not refreshed by later polls.
                activity = now_ms
                state["evidence_activity_at_ms"] = activity
            if state["working"] and activity is not None \
                    and not _activity_fresh(activity, now_ms):
                state["working"] = False
                state["draft"] = False
                state["unanswered"] = False
                state["card_activity"] = None
            previous_live = (
                (previous.get("grace_until_ms") or 0) > now_ms
                or _activity_fresh(
                    previous.get("evidence_activity_at_ms"), now_ms)
                or _activity_fresh(
                    previous.get("session_status_activity_at_ms"), now_ms))
            if state["working"]:
                if changed or not previous.get("grace_until_ms"):
                    grace = now_ms + WORKING_GRACE_MS
                    if activity:
                        grace = min(
                            grace, activity + WORKING_ACTIVITY_FRESH_MS)
                    state["grace_until_ms"] = grace
                else:
                    state["grace_until_ms"] = previous["grace_until_ms"]
                if previous_live and previous.get("since_ms"):
                    state["since_ms"] = min(
                        previous["since_ms"], state["since_ms"] or now_ms)
            elif state["answered"]:
                state["grace_until_ms"] = None
            else:
                # Evidence slid out of the window (or went stale)
                # without a final reply answering the user: keep the
                # grace from when work was last actually seen, then
                # let it expire. Disappearance is not new activity.
                state["grace_until_ms"] = previous.get("grace_until_ms")
                if previous.get("since_ms") and (
                        state["grace_until_ms"] or 0) > now_ms:
                    state["since_ms"] = previous["since_ms"]
            # Explicit session-status evidence survives the probe
            # overwrite with its own first-seen stamps.
            for key in ("session_status_fingerprint",
                        "session_status_activity_at_ms",
                        "session_status_grace_until_ms"):
                if previous.get(key) is not None:
                    state[key] = previous[key]
            state["session_status_only"] = bool(
                not state["working"]
                and state.get("session_status_activity_at_ms"))
            if state["session_status_only"] and _activity_fresh(
                    state.get("session_status_activity_at_ms"), now_ms):
                state["working"] = True
                state["answered"] = False
                if not state.get("since_ms"):
                    state["since_ms"] = previous.get("since_ms") or updated \
                        or state["session_status_activity_at_ms"]
            state["probed_at"] = self.clock()
            state["session_updated_ms"] = updated
            self._session_work[sid] = state
        if state["last_activity_at_ms"]:
            self._note_activity(state["last_activity_at_ms"])

    def _snapshot_tracker_work(self):
        """Keep the outgoing chat's working state when the tracker moves.

        Otherwise switching chats would drop a still-running turn in the
        chat just left until its sessions fingerprint next changes.
        """
        if not self.tracker.active:
            return
        state = self.tracker.work_state()
        state["probed_at"] = self.clock()
        with self._status_lock:
            previous = self._session_work.get(self.tracker.session_id) or {}
            if state["working"]:
                # Switching away and back over unchanged evidence
                # must not keep extending grace either.
                if state.get("evidence_fingerprint") == previous.get(
                        "evidence_fingerprint") \
                        and previous.get("grace_until_ms"):
                    state["grace_until_ms"] = previous["grace_until_ms"]
                    if previous.get("evidence_activity_at_ms"):
                        state["evidence_activity_at_ms"] = previous[
                            "evidence_activity_at_ms"]
                else:
                    grace = _now_ms() + WORKING_GRACE_MS
                    activity = state.get("evidence_activity_at_ms")
                    if activity:
                        grace = min(
                            grace, activity + WORKING_ACTIVITY_FRESH_MS)
                    state["grace_until_ms"] = grace
            else:
                state["grace_until_ms"] = None
            for key in ("session_status_fingerprint",
                        "session_status_activity_at_ms",
                        "session_status_grace_until_ms"):
                if previous.get(key) is not None:
                    state[key] = previous[key]
            state["session_status_only"] = bool(
                not state["working"]
                and state.get("session_status_activity_at_ms"))
            self._session_work[self.tracker.session_id] = state

    def _restore_tracker_evidence(self, session_id):
        """Reopening a chat is not new activity.

        A timestamp-less draft primed on open would otherwise get a
        fresh 45 minutes on every switch back; cap each unchanged
        source at the activity recorded when the tracker left it.
        """
        with self._status_lock:
            previous = dict(self._session_work.get(session_id) or {})
        activity = previous.get("evidence_activity_at_ms")
        fingerprint = previous.get("evidence_fingerprint")
        if not activity or not isinstance(fingerprint, tuple):
            return
        try:
            previous_by_source = dict(fingerprint)
        except (TypeError, ValueError):
            return
        for source, seen in previous_by_source.items():
            if self.tracker._evidence_fingerprints.get(source) == seen:
                current = self.tracker._evidence_activity.get(source)
                self.tracker._evidence_activity[source] = min(
                    current or activity, activity)

    def chat_gone(self, session_id):
        with self._cache_lock:
            self._history_cache.pop(session_id, None)
        with self._status_lock:
            self._session_work.pop(session_id, None)
            self._sessions_seen.pop(session_id, None)
            self._session_status_evidence.pop(session_id, None)
        if self.tracker.active and self.tracker.session_id == session_id:
            self.tracker.close()
        if self.load_state().get("session_id") == session_id:
            self.save_state({"session_id": None, "title": "main chat"})
        self._refresh_account_status()

    # -- requests ----------------------------------------------------------
    def later(self, name, data):
        # Events that must follow this request's response. Captured per
        # dispatch (thread-local) so concurrent requests never share a list.
        events = getattr(self._after_local, "events", None)
        (events if events is not None else self.after).append((name, data))

    def dispatch(self, method, params):
        return self.dispatch_with_after(method, params)[0]

    def dispatch_with_after(self, method, params):
        if method not in METHODS:
            raise BadRequest(f"unknown method '{method}'")
        if not isinstance(params, dict):
            raise BadRequest("params must be an object")
        events = []
        self._after_local.events = events
        try:
            result = (self.account_usage(params)
                      if method == "account_usage"
                      else getattr(self, "m_" + method)(params))
        finally:
            self._after_local.events = None
        self.after = events
        return result, events

    def _add_account(self, params):
        if self.demo:
            raise BadRequest("demo accounts are fixed; add real accounts with "
                             "`muse-cli accounts add <label>`")
        label = params.get("label")
        if not isinstance(label, str) or not label.strip():
            raise BadRequest("'label' must be a non-empty string")
        acct = account_store.add_account(cli.CONFIG_DIR, label)
        cfg = cli.load_config(acct["id"])
        backend = Backend(self._tagged(acct["id"]), cfg=cfg,
                          account_id=acct["id"], account_label=acct["label"])
        tagged = self._tagged(acct["id"])
        backend.emit = tagged
        backend.tracker.emit = tagged
        runtime = _Runtime(backend)
        self.runtimes[acct["id"]] = runtime
        backend.background = True
        runtime.start()
        return {"account": backend.account_row(), "accounts": self.account_rows(),
                "active_account_id": self.active_id}

    def error_of(self, e):
        """Map an exception to a protocol error object."""
        if isinstance(e, BadRequest):
            return {"kind": "bad_request", "message": str(e)}
        if isinstance(e, AuthError):
            self.auth_lost(e)
            return {"kind": "auth", "message": str(e)}
        if isinstance(e, TimeoutError) and not isinstance(e, TransientError):
            return {"kind": "timeout", "message": str(e)}
        if is_transient(e):
            self.failed(e)
            return {"kind": "connection",
                    "message": str(e) if isinstance(e, TransientError)
                    else "Mất kết nối tới Muse, đang thử lại…"}
        if isinstance(e, GatewayError):
            if _auth_refused(e):
                self.auth_lost(e)
                return {"kind": "auth", "message": str(e), "status": e.status}
            kind = "not_found" if is_not_found(e) else "gateway"
            out = {"kind": kind, "message": str(e), "status": e.status}
            code, message = server_reason(e)
            if message:
                out["message"] = message
            if code:
                out["code"] = code
            return out
        # Most likely a dropped connection: reconnect so the next try works.
        if self._gw is not None:
            self.drop_gw()
            try:
                self.gw()
            except BaseException:
                pass
        return {"kind": "internal", "message": f"{type(e).__name__}: {e}"}

    def history_events(self, session_id, limit, before_seq=None):
        body = {"limit": limit}
        if session_id:
            body["session_id"] = session_id
        if before_seq is not None:
            body["before_seq"] = before_seq
        d = self.gw().call_json("chat.history", body=body)
        return sorted(d.get("chat_events", []), key=lambda e: e.get("seq") or 0)

    def need_chat(self):
        if not self.tracker.active:
            raise BadRequest("no chat is open; call `open` first")
        return self.tracker.session_id

    # -- switch-speed caches -------------------------------------------------
    def cache_history(self, session_id, events, chat=None):
        """Merge fetched/polled events into the per-chat cache.

        Polls keep this current while the account is in the background,
        so switching back can render from cache and let the next poll
        deliver anything newer as events instead of refetching history
        on the switch path."""
        if not events and chat is None:
            return
        with self._cache_lock:
            entry = self._history_cache.setdefault(
                session_id, {"events": [], "chat": None, "at": 0})
            by_seq = {e.get("seq") or 0: e for e in entry["events"]}
            for ev in events:
                by_seq[ev.get("seq") or 0] = ev
            entry["events"] = [by_seq[k] for k in sorted(by_seq)][-HISTORY_CACHE_MAX:]
            if chat is not None:
                entry["chat"] = chat
            entry["at"] = self.clock()

    def cached_open(self, session_id, title=None, limit=40):
        """Open result from cache, or None. Safe from any thread."""
        with self._cache_lock:
            entry = self._history_cache.get(session_id)
            if not entry or not entry["events"]:
                return None
            events = list(entry["events"])
            chat = entry["chat"] or chat_of(session_id, title)
        return {"chat": chat, "messages": to_messages(events)[-limit:],
                "cached": True}

    def cached_connect(self):
        """Connect result from state already held, or None.

        Only when the gateway is up and the identity is still fresh:
        switching to an already-monitored account must not reconnect
        or refetch session info. Safe from any thread."""
        with self._cache_lock:
            ident, at = self._identity, self._identity_at
        if self._gw is None or ident is None:
            return None
        if self.clock() - at > IDENTITY_TTL:
            return None
        st = self.load_state()
        return _stamped(
            {"account_id": self.account_id,
             "account_label": self.account_label,
             "vm_id": self._gw.vm_id,
             "chat": chat_of(st.get("session_id"), st.get("title")),
             "identity": ident, "cached": True})

    def clear_caches(self):
        with self._cache_lock:
            self._identity = None
            self._identity_at = 0
            self._history_cache = {}

    def m_ping(self, p):
        return _stamped({"pong": True})

    def m_shutdown(self, p):
        return {}

    def m_connect(self, p):
        cached = self.cached_connect()
        if cached is not None:
            return cached
        gw = self.gw()
        st = self.load_state()
        try:
            ident = gw.call_json("identity")
        except (GatewayError, TimeoutError) as e:
            ident = None
            if _auth_refused(e):
                self.note_health("signed_out")
        if ident is not None:
            with self._cache_lock:
                self._identity, self._identity_at = ident, self.clock()
        name = ident.get("name") if isinstance(ident, dict) else None
        if name:
            self.note_health("signed_in", vm_id=gw.vm_id, identity_name=name)
        return _stamped(
            {"account_id": self.account_id,
             "account_label": self.account_label,
             "vm_id": gw.vm_id,
             "chat": chat_of(st.get("session_id"), st.get("title")),
             "identity": ident})

    def m_accounts(self, p):
        return {"accounts": [self.account_row()], "active_account_id": self.account_id}

    def m_account_remove(self, p):
        raise BadRequest("account_remove is handled by the supervisor")

    def m_account_rename(self, p):
        raise BadRequest("account_rename is handled by the supervisor")

    def m_account_auto_approve(self, p):
        raise BadRequest("account_auto_approve is handled by the supervisor")

    def m_accounts_sync_chrome(self, p):
        raise BadRequest("accounts_sync_chrome is handled by the supervisor")

    def m_login_profiles_list(self, p):
        raise BadRequest("login_profiles_list is handled by the supervisor")

    def m_login_profile_import(self, p):
        raise BadRequest("login_profile_import is handled by the supervisor")

    def m_login_profile_open(self, p):
        raise BadRequest("login_profile_open is handled by the supervisor")

    def m_login_profile_open_cancel(self, p):
        raise BadRequest("login_profile_open_cancel is handled by the supervisor")

    def m_login_profile_cancel(self, p):
        raise BadRequest("login_profile_cancel is handled by the supervisor")

    def m_account_refresh(self, p):
        """Reconnect after auto-import replaced this account's cookies."""
        self._sync_auto_approve_from_registry()
        self.clear_caches()
        usage_store.clear_usage_cache(self.account_id)
        if self.voice is not None:
            self.voice.stop()
        self.voice_gateway.close()
        self.voice_gateway = VoiceGateway(self._connect_voice)
        self.drop_gw()
        self._health = None
        self.reconnect_at = None
        try:
            self.gw()
        except Exception:
            pass  # state event already emitted; tick() retries
        return {"account_id": self.account_id,
                "connection": self.state[0] if self.state else "connecting"}

    def account_row(self):
        state = self.state[0] if self.state else "connecting"
        cached = usage_store.cached_usage(self.account_id, cli.CONFIG_DIR)
        row = {"identity_name": None, "last_used_at": None,
               "last_checked_at": None, "has_cookies": False,
               "cookie_expires_at": None, "vm_id": None,
               "login_browser": None, "login_profile": None,
               "login_profile_name": None, "login_email": None}
        config_dir = (self.cfg or {}).get("config_dir")
        if config_dir and not self.demo:
            try:
                acct, registry = account_store.get_account(
                    config_dir, self.account_id)
                row.update(account_store.public_account(
                    config_dir, acct, self.account_id,
                    default=registry.get("auto_approve_default")))
                # The registry is the persisted truth (the CLI may have
                # changed it under this runtime, global default
                # included); apply it live so the row and the decider
                # never disagree, and waiting cards re-evaluate.
                self._sync_auto_approve_from_registry()
            except Exception:
                pass
        status = self._account_status()
        row.update({
            "id": self.account_id, "label": self.account_label,
            # Absent (not null) when unknown: null is the unlimited
            # signal, and a missing cache must not read as unlimited.
            **({"usage_percent": cached.get("percent_used")}
               if cached and cached.get("quota_known", True) else {}),
            "status": {"online": "signed_in", "auth_needed": "signed_out"}.get(
                state, row.get("status") or "unknown"),
            "connection": status["connection"],
            "connection_detail": self.state[1] if self.state else None,
            "vm_id": self._gw.vm_id if self._gw is not None else row.get("vm_id"),
            "unread": status["unread"],
            "approvals": status["approvals"],
            "pending_approvals": status["pending_approvals"],
            "thinking": status["thinking"],
            "working": status["working"],
            "working_since": status["working_since"],
            "last_activity_at": status["last_activity_at"],
            "activity": status["activity"],
            "activity_label": status["activity_label"],
            "status_seq": status["status_seq"],
            "auto_approve": self.auto_approve,
            "auto_approve_set": status["auto_approve_set"],
            "auto_approve_source": status["auto_approve_source"],
            "auto_approve_default": status["auto_approve_default"],
            "active": not self.background})
        return row

    def m_account_check(self, p):
        try:
            gw = self.gw()
            ident = gw.call_json("identity")
            name = ident.get("name") if isinstance(ident, dict) else None
            self._health = None   # a probe always refreshes last_checked_at
            self.note_health("signed_in", vm_id=gw.vm_id, identity_name=name)
            return {"id": self.account_id, "label": self.account_label,
                    "status": "signed_in", "vm_id": gw.vm_id, "identity": ident,
                    "identity_name": name, "error": None}
        except Exception as e:
            refused = _auth_refused(e)
            self._health = None
            self.note_health("signed_out" if refused else "unknown")
            return {"id": self.account_id, "label": self.account_label,
                    "status": "signed_out" if refused else "unknown",
                    "vm_id": None, "identity": None, "identity_name": None,
                    "error": str(e)}

    def account_usage(self, p):
        """Coalesced account_usage: duplicates share one fetch.

        Safe on a request thread: usage is a plain HTTPS read with
        the account's cookies and needs no gateway, so it must not
        queue behind this account's runtime poll/login work. The
        owner runs m_account_usage (demo/fake overrides included);
        concurrent duplicates wait for and share its row. A later
        sequential call fetches again (the usage cache, not this
        coalescing, is what makes repeats cheap). A force_rediscover
        request never shares a normal in-flight fetch (that would
        defeat Ctrl+U): it waits for it, then runs its own.
        """
        force = bool(isinstance(p, dict)
                     and (p.get("force_rediscover") or p.get("force")))
        # Backends built before this field existed (tests/demo
        # subclasses bypassing __init__) still coalesce.
        lock = getattr(self, "_usage_lock", None)
        if lock is None:
            lock = self._usage_lock = threading.Lock()
            self._usage_inflight = None
        while True:
            with lock:
                inflight = getattr(self, "_usage_inflight", None)
                if inflight is not None:
                    done, box, inflight_force = inflight
                    owner = False
                else:
                    done, box = threading.Event(), {}
                    self._usage_inflight = (done, box, force)
                    owner = True
            if owner:
                break
            done.wait()
            if force and not inflight_force:
                continue  # run the forced fetch ourselves now
            if "error" in box:
                raise box["error"]
            result = box["result"]
            if isinstance(result, dict):
                diagnostics = result.get("diagnostics")
                result = {**result,
                          "usage": dict(result["usage"])
                          if isinstance(result.get("usage"), dict)
                          else result.get("usage"),
                          "diagnostics": (
                              {**diagnostics,
                               "attempts": [dict(a) for a in
                                            diagnostics.get("attempts")
                                            or []],
                               "cookie_names": list(
                                   diagnostics.get("cookie_names")
                                   or [])}
                              if isinstance(diagnostics, dict)
                              else diagnostics)}
            return result
        try:
            result = self.m_account_usage(p)
            box["result"] = result
            return result
        except BaseException as e:
            box["error"] = e
            raise
        finally:
            with lock:
                if getattr(self, "_usage_inflight", None) is not None \
                        and self._usage_inflight[0] is done:
                    self._usage_inflight = None
            done.set()

    def m_account_usage(self, p):
        # Never raises: the app shows the error next to the account
        # instead, and retries it. Contract (success and failure):
        # {account_id, label, usage, error, error_code, error_status,
        # error_stage, error_reason, diagnostics, connection}. On
        # quota-unknown the mapped plan/identity stays in `usage`
        # (quota_known=false, percent_used=null is NOT unlimited)
        # alongside the error fields. Diagnostics carry cookie names
        # only, never values, and an 8-char action-id prefix, never
        # the full hash. Params: {account_id?, force_rediscover? |
        # force?} — force bypasses the usage cache and the cached
        # action hash and rediscovers the action id first (Ctrl+U).
        # Failures also land on stderr (tui.log) with the failing
        # step; never cookie values.
        force = bool(isinstance(p, dict)
                     and (p.get("force_rediscover") or p.get("force")))
        state = self.state[0] if self.state else "connecting"
        row = {"account_id": self.account_id, "label": self.account_label,
               "usage": None, "error": None, "error_code": None,
               "error_status": None, "error_stage": None,
               "error_reason": None, "diagnostics": None,
               "connection": state}
        cookies = None
        try:
            try:
                cookies = load_cookies(self.config()["cookies_file"])
            except OSError as e:
                raise usage_store.cookies_error(
                    f"no cookies at {self.config()['cookies_file']}; "
                    "sign in again and rescan/import the account",
                    code="missing_cookies", force_rediscover=force) from e
            except AuthError as e:
                raise usage_store.cookies_error(
                    _clean_error(e) or "saved login could not be read",
                    code="cookies_unreadable",
                    force_rediscover=force) from e
            usage = usage_store.fetch_account_usage(
                self.account_id, cookies, cli.CONFIG_DIR,
                force_rediscover=force)
            if isinstance(usage, dict) and usage.get("quota_known") is False:
                # Defensive: fetch raises quota_unknown itself, but a
                # returned quota-unknown dict (fake/demo) is still an
                # error — with the plan fallback kept in `usage`.
                fallback, diag = usage_store.pop_diagnostics(
                    usage, cookies, force)
                raise usage_store.quota_unknown_error(
                    fallback, cookies=cookies, force_rediscover=force,
                    diagnostics=diag)
            row["usage"], row["diagnostics"] = \
                usage_store.pop_diagnostics(usage, cookies, force)
        except Exception as e:
            fields = usage_store.error_fields(
                e, cookies=cookies, force_rediscover=force)
            row["usage"] = fields.pop("usage")
            row.update(fields)
            # Why usage is unavailable, in the same terms as the
            # connection state, so the row does not just say
            # "unavailable" while the account is offline/auth-needed.
            # The precise step stays in error_code/stage/status and
            # diagnostics; error_reason is the human next step.
            detail = self.state[1] if self.state else None
            authish = isinstance(e, AuthError) or row["error_code"] in (
                "missing_hatch_sess", "missing_cookies",
                "cookies_unreadable", "auth_refused",
                "payload_auth_refused", "http_unauthorized",
                "http_forbidden")
            if authish or state == "auth_needed":
                row["error_reason"] = (
                    f"{row['error_reason']}; sign in again in the "
                    "account's Chrome profile, then rescan/import it")
            elif state == "offline" and row["error_code"] in (
                    "network_error", "timeout", "http_server_error",
                    "usage_unavailable"):
                row["error_reason"] = (
                    f"account is offline ({detail or row['error']}); "
                    "usage returns once it reconnects — rescan/import "
                    "its Chrome profile if it stays offline")
            row["connection"] = state
            try:
                print(f"muse-cli bridge: account_usage failed for "
                      f"{self.account_id}: {row['error']} "
                      f"code={row['error_code']} "
                      f"stage={row['error_stage']} "
                      f"status={row['error_status']} "
                      f"diagnostics={json.dumps(row['diagnostics'], sort_keys=True)}",
                      file=sys.stderr, flush=True)
            except Exception:
                pass
        return row

    def m_login_profiles(self, p):
        # Profiles holding a muse.ai login, for the app's picker. Rows carry
        # no cookie values; nothing is decrypted to list them.
        return {"profiles": [{"browser": r["browser"],
                              "browser_label": r.get("browser_label")
                              or browsers.browser_label(r["browser"]),
                              "profile": r["profile"],
                              "profile_name": r.get("profile_name")
                              or r["profile"],
                              "expires": r["expires"]}
                             for r in browsers.login_profiles()]}

    def m_login(self, p):
        browser = _str(p, "browser", required=False)
        profile = _str(p, "profile", required=False)
        buf = io.StringIO()
        ok = True
        with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
            try:
                self.run_login(browser, profile)
            except SystemExit:
                ok = False
            except Exception as e:
                # A sign-in failure must reach the TUI log/toast with its
                # reason, never vanish as a silent no-op.
                ok = False
                buf.write(f"sign-in failed: {e}\n")
        if ok:
            self.clear_caches()  # a fresh login may be a different account
            usage_store.clear_usage_cache(self.account_id)
            if self.voice is not None:
                self.voice.stop()
            self.voice_gateway.close()
            self.voice_gateway = VoiceGateway(self._connect_voice)
            self.drop_gw()
            try:
                self.gw()
            except Exception as e:
                buf.write(f"signed in, but could not connect: {e}\n")
        return {"ok": ok, "log": buf.getvalue(), "account_id": self.account_id}

    def m_sessions(self, p):
        d = self.gw().call_json("sessions.list")
        rows = [to_session(s) for s in d.get("sessions", [])
                if p.get("archived") or not s.get("archived")]
        return {"sessions": sort_sessions(rows)}

    def m_open(self, p):
        sid = _str(p, "session_id", required=False)
        title = p.get("title") if isinstance(p.get("title"), str) else None
        limit = _int(p, "limit", 40)
        if p.get("cached") and not p.get("refresh"):
            cached = self.cached_open(sid, title, limit)
            if cached is not None:
                # Render now; the poll due immediately refreshes in the
                # background and emits anything newer as events.
                if not (self.tracker.active and self.tracker.session_id == sid):
                    with self._cache_lock:
                        events = list(self._history_cache[sid]["events"])
                    self._snapshot_tracker_work()
                    self.tracker.open(sid, events)
                    self._restore_tracker_evidence(sid)
                self.next_poll = self.clock()
                self.save_state(dict(cached["chat"]))
                self._refresh_account_status()
                return cached
        try:
            events = self.history_events(sid, limit)
        except GatewayError as e:
            if sid and is_not_found(e):
                self.chat_gone(sid)
            raise
        chat = chat_of(sid, title)
        self.cache_history(sid, events, chat)
        if not (self.tracker.active and self.tracker.session_id == sid):
            self._snapshot_tracker_work()
        self.tracker.open(sid, events)
        self._restore_tracker_evidence(sid)
        self.next_poll = self.clock() + self.interval("idle_poll")
        self.save_state(dict(chat))
        self._refresh_account_status()
        return {"chat": chat, "messages": to_messages(events)}

    def m_history(self, p):
        sid = self.need_chat()
        before = p.get("before_seq")
        if before is not None:
            before = _int(p, "before_seq", None, low=1, high=2 ** 62)
        events = self.history_events(sid, _int(p, "limit", 40), before)
        self.cache_history(sid, events)
        self.tracker.prime(events, newest=before is None)
        self._refresh_account_status()
        return {"messages": to_messages(events)}

    def _sent_already(self, sid, text, baseline, attachments=()):
        """True when history already holds this user message past baseline.

        chat.stream has no idempotency key, so after an ambiguous send
        failure this is the duplicate guard: only resend when the echo
        is provably absent. Raises transient when history itself is
        unreachable — then the caller must not resend blind.
        """
        for ev in self.history_events(sid, 20):
            if (ev.get("seq") or 0) <= baseline:
                continue
            if ev.get("event_name") != "message.user":
                continue
            m = to_message(ev)
            if not m:
                continue
            if m["text"] == text.strip() and (not attachments or m["files"]):
                return True
            # An image-only send echoes back with the [image:...] placeholder
            # stripped, so empty text plus an uploaded file is the echo.
            if attachments and not text.strip() and m["files"]:
                return True
        return False

    def m_send(self, p):
        attachments = _attachments(p)
        # Text may be empty when the message is just pasted image(s).
        text = p.get("text")
        if not isinstance(text, str) or (not text.strip() and not attachments):
            raise BadRequest("'text' must be a non-empty string")
        reply_to = _str(p, "in_reply_to", required=False)
        body = {"items": [*attachments, {"type": "text", "text": text}],
                "node_id": self.config()["node_id"], "capabilities": {}}
        if reply_to:
            body["in_reply_to"] = reply_to
        baseline = None
        for attempt in range(SEND_RETRIES + 1):
            frame_sent = False
            try:
                if not self.tracker.active:
                    # Sending to a never-opened account opens its last
                    # chat first; gw() inside m_open connects on demand.
                    st = self.load_state()
                    try:
                        self.m_open({"session_id": st.get("session_id"),
                                     "title": st.get("title")})
                    except GatewayError as e:
                        if is_transient(e) or not (
                                st.get("session_id") and is_not_found(e)):
                            raise
                        self.m_open({"session_id": None, "title": "main chat"})
                sid = self.need_chat()
                if sid:
                    body["session_id"] = sid
                gw = self.gw()
                if baseline is None:
                    try:
                        evs = self.history_events(sid, 1)
                        baseline = max([e.get("seq") or 0 for e in evs]
                                       or [self.tracker.max_seq()])
                    except (GatewayError, TimeoutError) as e:
                        if is_transient(e):
                            raise
                        baseline = self.tracker.max_seq()
                frame_sent = True   # from here the frame may have landed
                gw._open("chat.stream", body=body)
            except Exception as e:
                if _auth_refused(e) or not is_transient(e):
                    raise
                # Transient: drop the dead wire and redial. A failure
                # before the frame is safe to retry outright; one during
                # _open is ambiguous, so check history for the echo
                # before even thinking about resending.
                self.drop_gw()
                if frame_sent:
                    try:
                        self.gw()
                        if self._sent_already(sid, text, baseline, attachments):
                            break   # it landed; do not send a duplicate
                    except Exception as check_err:
                        if _auth_refused(check_err):
                            raise check_err
                        raise TransientError(
                            "Có thể tin nhắn đã gửi — kiểm tra transcript "
                            "trước khi gửi lại.") from None
                if attempt >= SEND_RETRIES:
                    raise TransientError(
                        "Không gửi được sau 2 lần thử — kiểm tra mạng "
                        "rồi bấm gửi lại.") from None
                self.emit("log", {"level": "warn",
                                  "text": "Mất kết nối, đang thử lại…"})
                self.sleep(SEND_BACKOFF[min(attempt, len(SEND_BACKOFF) - 1)])
                continue
            break
        now = self.clock()
        self.last_activity = now
        self.failures, self.backoff, self.reconnect_at = 0, 0, None
        self.tracker.start_send(baseline, now)
        self.next_poll = now + self.send_poll
        self._refresh_account_status()
        self.later("thinking", {"session_id": sid,
                                "since_ms": self.tracker.sending_since_ms})
        return {"sent": True, "baseline": baseline}

    def m_new_chat(self, p):
        title = p.get("title") if isinstance(p.get("title"), str) and p.get("title") else None
        d = cli.start_session(self.gw(), title)
        sid = d.get("session_id") or d.get("id")
        if not sid:
            raise GatewayError(-1, "session.start returned no session id")
        try:
            events = self.history_events(sid, 40)
        except (GatewayError, TimeoutError):
            events = []
        chat = chat_of(sid, d.get("title") or title or "new conversation")
        self._snapshot_tracker_work()
        self.tracker.open(sid, events)
        self._restore_tracker_evidence(sid)
        self.next_poll = self.clock() + self.interval("idle_poll")
        self.save_state(dict(chat))
        self._refresh_account_status()
        return {"chat": chat}

    def m_session_op(self, p):
        op = p.get("op")
        if op not in SESSION_OPS:
            raise BadRequest(f"'op' must be one of {', '.join(SESSION_OPS)}")
        sid = _str(p, "session_id")
        title = cli.chat_title(_str(p, "title")) if op == "rename" else None
        res = cli.session_op(self.gw(), op, sid, title)
        if op in ("archive", "delete"):
            self.chat_gone(sid)
        elif op == "rename" and self.load_state().get("session_id") == sid:
            self.save_state({"session_id": sid, "title": title})
        return res

    def m_approvals(self, p):
        rows = self.fetch_approvals()
        self.approval_failures = 0
        self.next_approvals = self.clock() + self.interval("approval_poll")
        self.publish_approvals(rows)
        # The published rows, not the raw fetch: returning the raw list
        # resurrects cards auto-approve just decided, and the F2
        # refresh then demands a manual decision for them.
        return {"pending": list(self.approvals_rows)}

    def m_approval_decide(self, p):
        aid = _str(p, "id")
        decision = p.get("decision")
        # The server's decision_options is the authority; relay what it offered.
        if not isinstance(decision, str) or not decision:
            raise BadRequest("'decision' must be a non-empty string")
        body = {"approval_id": aid, "decision": decision, "notification_channel": "ui"}
        rev = _num(p.get("revision"))
        if rev is not None and rev >= 0:
            body["expected_message_revision"] = rev
        scope = _text(p.get("scope"))
        if scope:
            body["always_scope"] = scope
            if decision == "allow_always":
                body["allow_always_scope"] = scope
        self.check_approval_decision(aid, body.get("expected_message_revision"), decision, scope)
        gw = self.gw()
        self.check_approval_decision(aid, body.get("expected_message_revision"), decision, scope)
        gw.call_json("egress.approval.decide", path_params={"approval_id": aid}, body=body)
        self._note_activity()
        self._refresh_account_status()
        return {"ok": True}

    def check_approval_decision(self, aid, rev, decision, scope):
        self.expire_approvals()
        row = next((row for row in self.approvals_rows if row["id"] == aid), None)
        if row is None:
            raise GatewayError(404, "That approval is no longer waiting.")
        if row["revision"] != rev or not any(
                o["kind"] == decision and o.get("scope") == scope for o in row["options"]):
            raise GatewayError(409, "That approval changed. Refresh and review it again.")

    def m_status(self, p):
        gw = self.gw()
        sess = gw.call_json("sessions.list")
        unread = gw.call_json("chat.unread_count")
        ident = gw.call_json("identity")
        return {"account_id": self.account_id, "vm_id": gw.vm_id,
                "sessions": len(sess.get("sessions", [])),
                "unread": unread, "identity": ident}

    def m_feed(self, p):
        limit = _int(p, "limit", 50)
        d = self.gw().call_json("feed.list", query={"limit": limit})
        units = []
        for day, ed, u in cli.feed_units(d):
            row = cli.feed_row(day, ed, u)
            row["summary"] = u.get("summary") or u.get("body_md") or u.get("kicker")
            row["reaction"] = u.get("reaction") or u.get("viewer_reaction")
            row.update({"emoji": u.get("emoji"), "kicker": u.get("kicker"), "category": u.get("category"),
                        "source": u.get("connector_attribution"), "why": u.get("why_did_i_see_this")})
            units.append(row)
        return {"units": units[:limit]}

    def m_feed_react(self, p):
        unit = _str(p, "unit")
        reaction = p.get("reaction", "love")
        if reaction not in REACTIONS:
            raise BadRequest(f"'reaction' must be one of {', '.join(REACTIONS)}")
        return self.gw().call_json("feed.unit.reaction", path_params={"unit_id": unit},
                                   body={"reaction": reaction})

    def m_goals(self, p):
        d = self.gw().call_json("goals.list")
        goals = []
        for g in d.get("goals", []):
            row = cli.goal_row(g)
            row["subtitle"] = row["subtitle"] or g.get("summary")
            goals.append(row)
        return {"goals": goals}

    def m_goal(self, p):
        return self.gw().call_json("goals.get", path_params={"id": _str(p, "id")})

    def m_ideas(self, p):
        d = self.gw().call_json("api.idea-cards.list")
        ideas = []
        for s, c in cli.idea_cards(d):
            row = cli.idea_row(s, c)
            row["summary"] = c.get("summary") or (c.get("content") or {}).get("summary")
            ideas.append(row)
        return {"ideas": ideas}

    def m_idea(self, p):
        return self.gw().call_json("api.idea-cards.detail",
                                   path_params={"ideaCardId": _str(p, "id")})

    def m_idea_exec(self, p):
        idea = _str(p, "id")
        body = {"ideaCardId": idea, "mode": "full"}
        if self.tracker.active and self.tracker.session_id:
            body["session_id"] = self.tracker.session_id
        return self.gw().call_json("api.idea-cards.execute",
                                   path_params={"ideaCardId": idea}, body=body)

    def m_tasks(self, p):
        d = self.gw().call_json("tasks.list")
        return {"tasks": [cli.task_row(s) for s in d.get("schedules", [])]}

    def m_task_runs(self, p):
        body = {"limit": _int(p, "limit", 10)}
        job = _str(p, "job", required=False)
        if job:
            body["job_id"] = job
        d = self.gw().call_json("tasks.runs", body=body)
        return {"runs": [cli.task_run_row(r) for r in d.get("runs", [])]}

    def m_task_pause(self, p):
        return self.gw().call_json("tasks.pause", path_params={"job_id": _str(p, "id")})

    def m_task_resume(self, p):
        return self.gw().call_json("tasks.resume", path_params={"job_id": _str(p, "id")})

    def m_email(self, p):
        gw = self.gw()
        mailbox = gw.call_json("email.mailbox.get")
        d = gw.call_json("email.threads.list", body={})
        return {"mailbox": mailbox, "threads": [cli.email_thread_row(t) for t in d.get("data", [])]}

    def m_email_thread(self, p):
        d = self.gw().call_json("email.threads.get", path_params={"thread_id": _str(p, "id")})
        return {"messages": [cli._email_message(m) for m in d.get("messages", [])
                             if isinstance(m, dict)]}

    def m_files(self, p):
        sid = self.need_chat()
        rows = []
        # 200 is as far back as one chat.history call reaches.
        for m in reversed(to_messages(self.history_events(sid, _int(p, "limit", 200)))):
            for f in m["files"]:
                rows.append({"seq": m["seq"], "message_id": m["id"], **f})
        return {"files": [{k: r.get(k) for k in FILE_KEYS} for r in rows]}

    def m_download(self, p):
        path = _str(p, "path")
        if not (path.startswith("sandbox://") or "/media/raw/" in path):
            raise BadRequest("'path' must be a sandbox:// path or a media URL")
        directory = _str(p, "dir", required=False)
        directory = os.path.expanduser(directory) if directory else self.download_dir()
        return {"rows": cli.save_resources(self.gw(), [{"path": path}], directory)}

    def m_export_chat(self, p):
        """Export a whole conversation to a local md/json/html file.

        Params: {name?, format?: "md"|"json"|"html", session_id?:
        string|null ("main"/null = main chat, absent = the open chat),
        dir?, attachments?: bool}. Result: {path, dir, format,
        messages, attachments, bytes}. Runs on this account's worker
        thread like every request, so the UI stays responsive; log
        events report progress on long histories.
        """
        if "session_id" in p:
            sid = p["session_id"]
            if sid == "main":
                sid = None
            elif sid is not None and (not isinstance(sid, str) or not sid):
                raise BadRequest("'session_id' must be a string, \"main\" or null")
        else:
            sid = self.need_chat()
        name = _str(p, "name", required=False)
        fmt = _str(p, "format", required=False)
        directory = _str(p, "dir", required=False)
        attachments = p.get("attachments", True)
        if not isinstance(attachments, bool):
            raise BadRequest("'attachments' must be a boolean")
        title = p.get("title") if isinstance(p.get("title"), str) else None
        if sid is None:
            title = "main chat"
        elif not title:
            st = self.load_state()
            if st.get("session_id") == sid and st.get("title"):
                title = st["title"]
            else:
                # Best effort: the export must not fail over a title.
                try:
                    for s in self.gw().call_json("sessions.list").get("sessions", []):
                        if s.get("session_id") == sid:
                            title = s.get("title") or None
                            break
                except Exception:
                    pass
        self.emit("log", {"level": "info",
                          "text": f"Exporting {title or 'conversation'}…"})
        reported = [0]

        def progress(stage, count):
            if stage == "fetch" and count - reported[0] >= 500:
                reported[0] = count
                self.emit("log", {"level": "info",
                                  "text": f"Exporting… {count} messages so far"})

        try:
            return chat_export.write_export(
                lambda limit, before: self.history_events(sid, limit, before),
                account_id=self.account_id, account_label=self.account_label,
                chat_title=title, session_id=sid, name=name, fmt=fmt,
                directory=directory, attachments=attachments,
                download=lambda ref: self.gw().download_file(ref),
                progress=progress)
        except chat_export.ExportError as e:
            raise BadRequest(str(e)) from None
        except OSError as e:
            raise BadRequest(f"could not write the export: {e}") from None

    # Inline transcript previews: the TUI renders these bytes with
    # OpenTUI's <image> (kitty graphics / sixel / unicode blocks).
    IMAGE_PREVIEW_MAX = 8 * 1024 * 1024

    def m_image_preview(self, p):
        import base64
        path = _str(p, "path")
        if not (path.startswith("sandbox://") or "/media/raw/" in path):
            raise BadRequest("'path' must be a sandbox:// path or a media URL")
        cache = getattr(self, "_image_cache", None)
        if cache is None:
            cache = self._image_cache = {}
        if path not in cache:
            data = self.gw().download_file({"path": path})
            if not isinstance(data, (bytes, bytearray)):
                raise BadRequest("image download returned no bytes")
            if len(data) > self.IMAGE_PREVIEW_MAX:
                raise BadRequest(
                    f"image is {len(data)} bytes; previews cap at {self.IMAGE_PREVIEW_MAX}")
            mime = ("image/png" if data[:8] == b"\x89PNG\r\n\x1a\n"
                    else "image/jpeg" if data[:3] == b"\xff\xd8\xff"
                    else "image/gif" if data[:6] in (b"GIF87a", b"GIF89a")
                    else "image/webp" if data[:4] == b"RIFF" and data[8:12] == b"WEBP"
                    else None)
            if mime is None:
                raise BadRequest("not a PNG/JPEG/GIF/WebP image")
            if len(cache) >= 20:
                cache.pop(next(iter(cache)))
            cache[path] = {"data": base64.b64encode(data).decode(),
                           "mime": mime, "bytes": len(data)}
        return cache[path]

    def m_dictation_start(self, p):
        recording_id = _str(p, "recording_id")
        if self.dictation is not None and self.dictation.running:
            raise BadRequest("dictation is already recording")
        if self.voice is not None and self.voice.running:
            raise BadRequest("a call is already in progress")
        cookies_file = self.config()["cookies_file"]

        def token_fetch():
            try:
                cookies = load_cookies(cookies_file)
            except OSError:
                raise AuthError("Could not read your muse.ai login. Sign in again.") from None
            return fetch_voyager_token(cookies)

        if media._alsa_tools():
            self.dictation = Dictation(recording_id, self.emit, token_fetch)
        else:
            self.dictation = Dictation(recording_id, self.emit, token_fetch, recorder=card_recorder,
                                       prepare=self._dictation_stack)
        self.dictation.start()
        return {"starting": True}

    def m_dictation_stop(self, p):
        recording_id = _str(p, "recording_id")
        session = self.dictation
        if p.get("cancel") is True:
            if session is not None and session.recording_id == recording_id:
                session.close()
                self.dictation = None
            return {"stopping": False}
        if session is None or session.recording_id != recording_id:
            raise BadRequest("dictation is not recording")
        session.stop()
        return {"stopping": True}

    def _connect_voice(self):
        try:
            return self.connect_fn(self.config())
        except Exception as e:
            raise VoiceCallError(f"Could not open the call's connection: {e}",
                                 kind="auth" if isinstance(e, AuthError) else None) from None

    def _install_voice(self, stop, installing):
        """Install the voice extra the first time a call or dictation needs it.

        True when it was installed just now.
        """
        try:
            media.load()
            return False
        except media.MediaUnavailable:
            pass
        installing()
        extras.install_voice(stop)
        media.check_cancelled(stop)
        _reload_media()
        media.load()
        return True

    def _voice_stack(self, stop):
        voice = self.voice
        try:
            installed = self._install_voice(stop, lambda: voice is not None and voice.say("installing"))
        except extras.InstallError as e:
            raise VoiceCallError(str(e)) from None
        if installed and voice is not None:
            voice.say("connecting")

    def _dictation_stack(self, stop, say):
        """Dictation opens the sound card the way a call does, so it needs the same extra."""
        try:
            self._install_voice(stop, lambda: say("installing"))
        except (extras.InstallError, media.MediaUnavailable) as e:
            raise DictationError(str(e)) from None

    def voice_connect(self, stop):
        """Bring up a Cosmos call or the local audio loopback."""
        try:
            self._voice_stack(stop)
            if os.environ.get("MUSE_CLI_VOICE_COSMOS") == "0":
                return media.local_call(stop=stop)
            return cosmos_call(self.voice_gateway, stop)
        except audio.AudioError as e:
            raise VoiceCallError(audio.microphone_error(str(e))) from None
        except (media.MediaUnavailable, media.MediaError) as e:
            raise VoiceCallError(str(e)) from None

    def m_voice_call_start(self, p):
        attempt_id = _str(p, "attempt_id")
        if self.voice is not None and self.voice.running:
            raise BadRequest("a call is already in progress")
        if self.dictation is not None and self.dictation.running:
            raise BadRequest("dictation is already recording")
        self.voice = VoiceCall(attempt_id, self.emit, self.voice_connect)
        self.voice.start()

    def m_voice_call_stop(self, p):
        attempt_id = _str(p, "attempt_id")
        if self.voice is None or self.voice.attempt_id != attempt_id:
            raise BadRequest("no call is in progress")
        return {"stopping": self.voice.stop()}


class _Runtime:
    """One account's Backend on its own worker thread.

    Gateway calls for an account stay serialized on that thread (one
    WebSocket consumer), while accounts run in parallel: a slow or dead
    account never blocks monitoring or sending on the others.
    """

    def __init__(self, backend):
        self.backend = backend
        self.queue = queue.Queue()
        self.stop = threading.Event()
        self.thread = threading.Thread(
            target=self._run, name=f"muse-account-{backend.account_id}", daemon=True)

    def start(self):
        self.thread.start()

    def _prefetch(self):
        """Open a background account's last chat into the history cache.

        Deferred until the queue is idle so it never delays a user
        request; afterwards the tracker polls it in the background and
        the first switch to this account renders from cache."""
        backend = self.backend
        if getattr(backend, "demo_signed_out", False):
            return   # the signed-out demo account has nothing to prefetch
        try:
            st = backend.load_state()
            try:
                backend.m_open({"session_id": st.get("session_id"),
                                "title": st.get("title"), "limit": 60})
            except GatewayError as e:
                if st.get("session_id") and is_not_found(e):
                    backend.m_open({"session_id": None, "title": "main chat",
                                    "limit": 60})
                else:
                    raise
        except BaseException as e:
            # Prefetch is best-effort; even a stray SystemExit from deep
            # in a helper must not take this account's worker down.
            log_exception(f"prefetch failed for {backend.account_id}", e)

    def _run(self):
        backend = self.backend
        if not getattr(backend, "demo_signed_out", False):
            try:
                backend.gw()  # connect eagerly so every account is monitored
            except BaseException as e:
                log_exception(
                    f"eager connect failed for {backend.account_id}", e)
        prefetch_at = time.monotonic() + 0.5 if backend.background else None
        while not self.stop.is_set():
            try:
                timeout = min(1.0, max(0.01, backend.next_wake() - backend.clock()))
            except BaseException as e:
                log_exception(f"next_wake failed for {backend.account_id}", e)
                timeout = 1.0
            try:
                item = self.queue.get(timeout=timeout)
            except queue.Empty:
                item = None
            if item is not None:
                method, params, reply = item
                try:
                    result, after = backend.dispatch_with_after(method, params)
                    reply.put(("ok", result, after))
                except BaseException as e:
                    # SystemExit included: helpers shared with the CLI
                    # call sys.exit, which in this thread would silently
                    # kill the account and hang every queued caller.
                    if not isinstance(e, (BadRequest, AuthError, GatewayError)):
                        log_exception(
                            f"{method} failed for {backend.account_id}", e)
                    try:
                        error = backend.error_of(e)
                    except BaseException:
                        error = {"kind": "internal", "message": f"{type(e).__name__}: {e}"}
                    reply.put(("error", e, error))
            try:
                backend.tick()
            except BaseException as e:
                log_exception(f"poll failed for {backend.account_id}", e)
                try:
                    backend.emit("log", {"level": "error", "text": f"poll failed: {e}"})
                except BaseException:
                    pass  # a broken emit must not kill the worker
            if (prefetch_at is not None and item is None
                    and time.monotonic() >= prefetch_at
                    and backend.background and not backend.tracker.active):
                prefetch_at = None
                self._prefetch()
        # Answer anything still queued so no caller waits forever on a
        # removed/stopped account.
        while True:
            try:
                item = self.queue.get_nowait()
            except queue.Empty:
                break
            if item is not None:
                exc = BadRequest(f"account '{backend.account_id}' was removed")
                try:
                    error = backend.error_of(exc)
                except BaseException:
                    error = {"kind": "bad_request", "message": str(exc)}
                item[2].put(("error", exc, error))
        try:
            backend.close()
        except BaseException as e:
            log_exception(f"close failed for {backend.account_id}", e)

    def call(self, method, params):
        reply = queue.Queue(maxsize=1)
        self.queue.put((method, params, reply))
        while True:
            try:
                outcome = reply.get(timeout=0.5)
                break
            except queue.Empty:
                if not self.thread.is_alive():
                    # Worker died without answering (should not happen
                    # now that _run guards everything): fail this
                    # request instead of hanging the app forever.
                    raise RuntimeError(
                        f"account '{self.backend.account_id}' worker stopped")
        if outcome[0] == "error":
            _tag, exc, error = outcome
            exc.error_dict = error
            raise exc
        return outcome[1], outcome[2]

    def enqueue(self, method, params):
        """Fire-and-forget on the worker queue (nobody waits on the reply)."""
        self.queue.put((method, params, queue.Queue(maxsize=1)))

    def close(self, timeout=2):
        self.stop.set()
        self.queue.put(None)  # wake an idle worker so join is fast
        if self.thread.is_alive() and threading.current_thread() is not self.thread:
            # Bounded: a worker stuck in a long login/connect is a daemon
            # and finishes (silenced) on its own; removal must not hang.
            self.thread.join(timeout=timeout)


class Supervisor:
    """Routes bridge requests to per-account runtimes; tags every event."""

    def __init__(self, emit, demo=False, backends=None, active_id=None,
                 auto_import=None):
        self.emit = emit
        self.demo = demo
        self.clock = time.monotonic
        self.after = []
        self._after_local = threading.local()
        # Auto-import Chrome-profile logins on first connect, in the
        # background: the user signs each account in once in its own
        # Chrome profile and the app picks them all up. On by default;
        # MUSE_CLI_AUTO_IMPORT=0 turns it off. Injected fake backends
        # (tests) never trigger a real browser scan unless asked.
        if auto_import is None:
            auto_import = backends is None and os.environ.get(
                "MUSE_CLI_AUTO_IMPORT", "1").strip().lower() not in (
                    "0", "false", "no", "off", "")
        self.auto_import = bool(auto_import) and not demo
        self._auto_sync_started = False
        self._sync_lock = threading.Lock()
        # Guards runtimes/active_id/audio_owner: requests now arrive on
        # many threads (see serve), while per-account work stays serialized
        # on each runtime's own queue.
        self._lock = threading.RLock()
        self.audio_owner = None
        self.runtimes = {}
        self._demo_board = None
        self._demo_profiles = None
        self._login_waits = {}   # (browser, profile) -> wait entry
        self._login_lock = threading.Lock()
        self._profile_probe_cache = {}   # (browser, profile, expires) -> probe
        self._known_probe_at = {}        # account id -> last vm probe
        if demo:
            from .demo import demo_board
            self._demo_board = demo_board()
        if backends is None:
            backends, active_id = self._make_backends(demo, active_id)
        for backend in backends:
            tagged = self._tagged(backend.account_id)
            backend.emit = tagged
            backend.tracker.emit = tagged
            self.runtimes[backend.account_id] = _Runtime(backend)
        if not self.runtimes:
            backend = Backend(self._tagged("default"), account_id="default")
            backend.emit = self._tagged("default")
            backend.tracker.emit = backend.emit
            self.runtimes["default"] = _Runtime(backend)
        self.active_id = active_id if active_id in self.runtimes else next(iter(self.runtimes))
        self._set_focus(self.active_id)
        for runtime in self.runtimes.values():
            try:
                runtime.start()
            except BaseException as e:
                log_exception(
                    f"starting account {runtime.backend.account_id} failed", e)

    def _make_backends(self, demo, active_id):
        if demo:
            from .demo import DemoBackend, DEMO_ACCOUNTS
            backends = [DemoBackend(self._tagged(a["id"]), account_id=a["id"],
                                    account_label=a["label"], variant=a["variant"])
                        for a in DEMO_ACCOUNTS]
            return backends, active_id or DEMO_ACCOUNTS[0]["id"]
        accounts, active = account_store.list_accounts(cli.CONFIG_DIR)
        selected = active_id or cli.selected_account_id()
        if selected in {a["id"] for a in accounts}:
            active = selected
        backends = []
        for acct in accounts:
            try:
                cfg = cli.load_config(acct["id"])
                backends.append(Backend(
                    self._tagged(acct["id"]), cfg=cfg,
                    account_id=acct["id"], account_label=acct["label"]))
            except BaseException as e:
                # One account's broken config must not stop the bridge
                # (and every other account) from starting at all.
                log_exception(f"loading account {acct.get('id')} failed", e)
        return backends, active

    def _tagged(self, account_id):
        def emit(name, data):
            if isinstance(data, dict):
                data = {**data, "account_id": account_id}
                if name in ("dictation", "voice_call") and data.get("state") in (
                        "done", "error", "ended"):
                    with self._lock:
                        if self.audio_owner == account_id:
                            self.audio_owner = None
            try:
                self.emit(name, data)
            except BaseException as e:
                # An event that cannot be written (broken pipe) must
                # never kill the emitting account's worker thread.
                log_exception(f"emit {name} failed for {account_id}", e)
        return emit

    def _set_focus(self, account_id):
        with self._lock:
            self.active_id = account_id
            for aid, runtime in self.runtimes.items():
                runtime.backend.background = aid != account_id

    def account_rows(self):
        with self._lock:
            runtimes = list(self.runtimes.items())
            active_id = self.active_id
        rows = []
        registry = {}
        if not self.demo:
            try:
                reg = account_store.load_registry(cli.CONFIG_DIR)
                registry = {a["id"]: account_store.public_account(
                    cli.CONFIG_DIR, a, active_id,
                    default=reg["auto_approve_default"])
                    for a in reg["accounts"]}
            except BaseException as e:
                log_exception("reading account registry failed", e)
        for aid, runtime in runtimes:
            try:
                row = {**registry.get(aid, {}),
                       **runtime.backend.account_row()}
            except BaseException as e:
                # One account's row must not hide every other account.
                log_exception(f"account row failed for {aid}", e)
                row = {"id": aid, "label": runtime.backend.account_label,
                       "connection": "offline", "working": False,
                       "thinking": False, "working_since": None,
                       "last_activity_at": None, "activity": "offline",
                       "activity_label": ACTIVITY_LABELS["offline"],
                       "pending_approvals": 0, "approvals": 0, "unread": 0,
                       **{k: registry.get(aid, {}).get(k) for k in (
                           "login_browser", "login_profile",
                           "login_profile_name", "login_email")}}
            row["active"] = aid == active_id
            rows.append(row)
        return rows

    def auto_approve_default(self):
        """The global default unset/new accounts inherit (demo: in-memory)."""
        if self.demo:
            return getattr(self, "_demo_auto_approve_default", "off")
        try:
            return account_store.auto_approve_default(cli.CONFIG_DIR)
        except Exception:
            return "off"

    def _runtime(self, params):
        account_id = params.get("account_id") if isinstance(params, dict) else None
        if account_id is not None and not isinstance(account_id, str):
            raise BadRequest("'account_id' must be a string")
        with self._lock:
            account_id = account_id or self.active_id
            runtime = self.runtimes.get(account_id)
        if runtime is None:
            raise BadRequest(f"unknown account '{account_id}'")
        return account_id, runtime

    def dispatch(self, method, params):
        return self.dispatch_with_after(method, params)[0]

    def dispatch_with_after(self, method, params):
        """Route one request; returns (result, events to send after it).

        Safe to call from many threads at once: supervisor state is locked
        only for short bookkeeping, and the (possibly minutes-long) account
        work runs on that account's runtime queue, so a slow login/usage/
        connect on one account never queues account_add, account_remove,
        ping or another account's requests behind it.
        """
        if method not in METHODS:
            raise BadRequest(f"unknown method '{method}'")
        if not isinstance(params, dict):
            raise BadRequest("params must be an object")
        if method == "ping":
            return _stamped({"pong": True}), []
        if method == "shutdown":
            return {}, []
        if method == "accounts":
            return {"accounts": self.account_rows(),
                    "active_account_id": self.active_id,
                    "auto_approve_default": self.auto_approve_default()}, []
        if method == "orchestrate_board":
            board = self._orchestrator_board()
            return {"board": board.public(),
                    "accounts": self._orch_accounts(board)}, []
        if method == "orchestrate_action":
            return self._orchestrate_action(params), []
        if method == "orchestrate_chat":
            return self._orchestrate_chat(params), []
        if method == "orchestrate_chat_send":
            return self._orchestrate_chat_send(params), []
        if method == "orchestrate_detail":
            return self._orchestrate_detail(params), []
        if method == "account_add":
            return self._add_account(params), []
        if method == "account_remove":
            return self._remove_account(params), []
        if method == "account_rename":
            return self._rename_account(params), []
        if method == "account_auto_approve":
            return self._set_auto_approve(params), []
        if method == "accounts_sync_chrome":
            return self._sync_chrome(params), []
        if method in ("login_profiles", "login_profiles_list"):
            # login_profiles is the picker's name for the same full
            # list (signed-in and signed-out profiles); older rows'
            # browser/profile/expires fields are all still present.
            return self._login_profiles_list(params), []
        if method == "login_profile_import":
            return self._login_profile_import(params), []
        if method == "login_profile_open":
            return self._login_profile_open(params), []
        if method in ("login_profile_open_cancel", "login_profile_cancel"):
            return self._login_profile_cancel(params), []
        if method == "connect":
            self._maybe_auto_sync()
        # One microphone: stop goes to whoever owns the audio session.
        if method in ("dictation_stop", "voice_call_stop"):
            with self._lock:
                owner = self.audio_owner
            if owner:
                params = {**params, "account_id": owner}
        account_id, runtime = self._runtime(params)
        if method == "account_usage":
            # Directly on this request thread, never on the account
            # runtime queue: usage needs no gateway, so a slow poll,
            # login or connect on that account must not leave quota
            # stuck loading behind it. Per-backend coalescing in
            # Backend.account_usage keeps duplicates from stampeding.
            backend = runtime.backend
            try:
                result = backend.account_usage(params)
            except BaseException as e:
                if isinstance(e, KeyboardInterrupt):
                    raise
                # m_account_usage itself never raises; this keeps the
                # never-raises contract (and the error fields) for
                # demo/fake overrides too.
                force = bool(params.get("force_rediscover")
                             or params.get("force"))
                fields = usage_store.error_fields(
                    e, force_rediscover=force)
                try:
                    print(f"muse-cli bridge: account_usage failed for "
                          f"{account_id}: {fields['error']} "
                          f"code={fields['error_code']} "
                          f"stage={fields['error_stage']} "
                          f"status={fields['error_status']} "
                          f"diagnostics={json.dumps(fields['diagnostics'], sort_keys=True)}",
                          file=sys.stderr, flush=True)
                except Exception:
                    pass
                result = {"account_id": account_id,
                          "label": backend.account_label,
                          "usage": fields.pop("usage"), **fields,
                          "connection": (backend.state[0]
                                         if backend.state
                                         else "connecting")}
            return result, []
        audio_start = method in ("dictation_start", "voice_call_start")
        if audio_start:
            with self._lock:
                if self.audio_owner and self.audio_owner != account_id:
                    owner = self.runtimes.get(self.audio_owner)
                    label = owner.backend.account_label if owner else self.audio_owner
                    raise BadRequest(f"audio is busy on account '{label}'")
                # Reserve before the (slow) start so a concurrent start on
                # another account cannot also pass the check.
                self.audio_owner = account_id
        if method == "connect":
            self._set_focus(account_id)
        after = []
        # Fast path: switching to an account that is already online with
        # a cached transcript answers from cache instead of queueing
        # behind that account's poll/approval gateway work. The worker
        # poll refreshes in the background and emits newer messages.
        fast = None
        backend = runtime.backend
        try:
            if method == "connect":
                fast = backend.cached_connect()
            elif method == "open" and params.get("cached") and not params.get("refresh"):
                sid = params.get("session_id") or None
                if backend.tracker.active and backend.tracker.session_id == sid:
                    fast = backend.cached_open(
                        sid, params.get("title"),
                        params.get("limit") if isinstance(params.get("limit"), int) else 40)
                    if fast is not None:
                        backend.next_poll = backend.clock()
        except BaseException as e:
            # Cache is an optimization: fall through to the real call.
            log_exception(f"cached {method} failed for {account_id}", e)
            fast = None
        try:
            result, after = (fast, []) if fast is not None else runtime.call(method, params)
        except BaseException as e:
            if isinstance(e, KeyboardInterrupt):
                raise
            if audio_start:
                with self._lock:
                    if self.audio_owner == account_id:
                        self.audio_owner = None
            if method != "connect":
                raise
            # One account failing to sign in must not hide the others.
            try:
                st = runtime.backend.load_state()
            except BaseException:
                st = {}
            result = _stamped(
                {"account_id": account_id,
                 "account_label": runtime.backend.account_label,
                 "vm_id": None, "identity": None,
                 "chat": chat_of(st.get("session_id"), st.get("title")),
                 "auth_error" if isinstance(e, AuthError)
                 else "connection_error": str(e)})
        if method in ("dictation_stop", "voice_call_stop") and params.get("cancel"):
            with self._lock:
                if self.audio_owner == account_id:
                    self.audio_owner = None
        after = [(name, {**data, "account_id": account_id}
                  if isinstance(data, dict) else data)
                 for name, data in after]
        if isinstance(result, dict) and method in ("connect", "login", "account_check"):
            try:
                result = {**result, "accounts": self.account_rows(),
                          "active_account_id": self.active_id}
            except BaseException as e:
                log_exception(f"attaching accounts to {method} failed", e)
        if isinstance(result, dict):
            for key in ("pending", "sessions"):
                rows = result.get(key)
                if isinstance(rows, list):
                    for row in rows:
                        if isinstance(row, dict):
                            row.setdefault("account_id", account_id)
        return result, after

    def _orchestrator_board(self):
        # Demo mutates its in-memory seed; real boards are re-read per
        # call so CLI/watchdog writes show up without a restart.
        if self.demo:
            if self._demo_board is None:
                from .demo import demo_board
                self._demo_board = demo_board()
            return self._demo_board
        try:
            return Board(cli.CONFIG_DIR)
        except BoardError as e:
            raise BadRequest(str(e)) from None

    # -- orchestrator chat / detail -------------------------------------
    #
    # The orchestrator account has one pinned chat session on the board.
    # The watchdog's decision prompts and the chat wrapper both land in
    # that same transcript, so the chat view filters them back out: only
    # the user's own words and the orchestrator's conversational replies
    # (with any goal-proposal block lifted into a confirm card) show.

    @staticmethod
    def _account_labels(accounts):
        return {row["id"]: row.get("label") or row["id"]
                for row in accounts or []
                if isinstance(row, dict) and row.get("id")}

    def _require_account(self, account_id):
        with self._lock:
            known = list(self.runtimes)
        if account_id not in known:
            raise BadRequest(
                f"unknown account '{account_id}' "
                f"(known: {', '.join(sorted(known)) or 'none'})")
        return account_id

    def _orch_accounts(self, board):
        rows = self.account_rows()
        for row in rows:
            row["alias"] = board.ensure_account_alias(
                row["id"], row.get("label"))
            row["tag"] = "@" + row["alias"]
        return rows

    def _orchestrate_activity(self, board, accounts, rows=None, limit=30):
        labels = self._account_labels(accounts)
        if rows is None:
            rows = board.recent_audit(limit=300)
        lines = []
        for row in rows:
            text = activity_text(board, row, labels)
            if not text:
                continue
            ts_ms = row.get("ts_ms") or 0
            # One happening can audit twice (close_task + the executed
            # action, ask_user + its inbox item): show it once.
            if lines and lines[-1]["text"] == text \
                    and abs(ts_ms - lines[-1]["ts_ms"]) <= 5000:
                continue
            lines.append({"ts_ms": ts_ms, "text": text})
        return lines[-limit:]

    @staticmethod
    def _is_decision_json(text):
        body = text.strip()
        fence = re.fullmatch(r"```(?:json)?\s*(.*?)\s*```", body,
                             re.S | re.I)
        if fence:
            body = fence.group(1)
        if not body.startswith("{"):
            return False
        try:
            obj = json.loads(body)
        except ValueError:
            return False
        return isinstance(obj, dict) \
            and set(obj) <= {"goal_id", "summary", "actions"} \
            and isinstance(obj.get("actions"), list)

    @staticmethod
    def _unwrap_chat_text(text):
        """User text from a chat wrapper, or the text itself."""
        if not text.startswith("[Board context"):
            return text
        marker = "\n[User]\n"
        start = text.find(marker)
        if start < 0:
            return text
        rest = text[start + len(marker):]
        tail = rest.rfind("\n[Reply conversationally")
        if tail >= 0:
            rest = rest[:tail]
        return rest.strip()

    def _chat_transcript(self, board, raw_messages):
        resolved = {row.get("hash")
                    for row in board.recent_audit(limit=5000)
                    if row.get("event") in ("proposal_confirmed",
                                            "proposal_dismissed")
                    and row.get("hash")}
        messages, proposal = [], None
        for msg in raw_messages or []:
            if not isinstance(msg, dict):
                continue
            role, text = msg.get("role"), msg.get("text")
            if role not in ("user", "assistant") \
                    or not isinstance(text, str):
                continue
            if role == "user":
                stripped = text.lstrip()
                if stripped.startswith("You are the orchestrator.") \
                        or stripped.startswith(
                            "Your previous reply was not a valid decision"):
                    continue  # watchdog decision / repair prompt
                text = self._unwrap_chat_text(text.strip())
            else:
                text, candidate = parse_proposal(text)
                if candidate is not None:
                    digest = proposal_hash(candidate)
                    if digest not in resolved:
                        proposal = {"hash": digest, **candidate}
                if self._is_decision_json(text):
                    continue  # watchdog decision, not conversation
            if not text.strip():
                continue
            messages.append({
                "seq": msg.get("seq"), "role": role, "text": text,
                "at_ms": msg.get("at_ms"),
                "final": bool(msg.get("final", True))})
        return messages, proposal

    def _orchestrate_chat(self, params):
        board = self._orchestrator_board()
        accounts = self._orch_accounts(board)
        if params.get("goal_id"):
            try:
                board.select_goal(params["goal_id"])
            except BoardError as e:
                raise BadRequest(str(e)) from None
        account_id = board.orchestrator_account
        selected = board.selected_goal()
        session_id = (selected or {}).get("orchestrator_session_id") \
            or board.orchestrator_session_id
        chat = {"account_id": account_id, "session_id": session_id,
                "messages": [],
                "activity": self._orchestrate_activity(board, accounts),
                "proposal": None}
        if not account_id or not session_id:
            # Viewing never creates the session; the first send does.
            chat["session_id"] = session_id if account_id else None
            return {"board": board.public(), "accounts": accounts,
                    "chat": chat}
        try:
            opened = self.dispatch("open", {
                "account_id": account_id, "session_id": session_id,
                "title": "Orchestrator", "limit": 40})
        except Exception as e:
            chat["error"] = str(e)
            return {"board": board.public(), "accounts": accounts,
                    "chat": chat}
        raw = opened.get("messages") if isinstance(opened, dict) else []
        chat["messages"], chat["proposal"] = self._chat_transcript(
            board, raw)
        if chat["proposal"]:
            try:
                chat["proposal"] = {**chat["proposal"],
                                    **board.annotate_proposal(
                                        chat["proposal"])}
            except Exception:
                pass
        chat["goal_id"] = (selected or {}).get("id")
        return {"board": board.public(), "accounts": accounts,
                "chat": chat}

    def _new_session(self, account_id, title):
        created = self.dispatch("new_chat", {"account_id": account_id,
                                             "title": title})
        chat = (created or {}).get("chat") or {}
        session_id = chat.get("session_id") or created.get("session_id")
        if not session_id:
            raise BadRequest("new_chat returned no session id")
        return session_id

    def _orchestrate_chat_send(self, params):
        text = params.get("text")
        if not isinstance(text, str) or not text.strip():
            raise BadRequest("'text' must be a non-empty string")
        text = text.strip()
        board = self._orchestrator_board()
        account_id = board.orchestrator_account
        if not account_id:
            raise BadRequest(
                "no orchestrator account configured; choose one first")
        self._require_account(account_id)
        accounts = self._orch_accounts(board)
        context = board.build_chat_context(text, accounts=accounts)
        goal_id = context.get("goal_id")
        if goal_id:
            board.select_goal(goal_id)
            info = board.ensure_orchestrator_session(
                goal_id,
                create_fn=lambda acct, goal: self._new_session(
                    acct, f"Orchestrator @{goal.get('alias') or ''}".strip()))
            session_id = info["session_id"]
        else:
            session_id = board.orchestrator_session_id
            if not session_id:
                session_id = self._new_session(account_id, "Orchestrator")
                board.set_orchestrator(account_id, session_id)
        # Open first: send goes to the account's tracked chat, so pin it
        # to the orchestrator session before sending.
        opened = self.dispatch("open", {
            "account_id": account_id, "session_id": session_id,
            "title": "Orchestrator", "limit": 40})
        raw = opened.get("messages") if isinstance(opened, dict) else []
        baseline = max([m.get("seq") or 0 for m in raw or []
                        if isinstance(m, dict)] or [0])
        wrapper = (
            "[Board context — only the tagged/selected goal's packet; "
            "other goals are one-line counts. @alias tags name accounts, "
            "goals, tasks and Needs-You items (@n1).]\n"
            + json.dumps(context, ensure_ascii=False,
                         separators=(",", ":"))
            + "\n[User]\n" + text
            + "\n[Reply conversationally as the orchestrator. If the user "
              "asks to create a goal: if the ask is short or vague and "
              "not marked --fast, do NOT propose tasks yet; propose a "
              "drafting goal with at most 4 structured questions "
              "(2-4 options each plus a recommendation) and a spec "
              "(objective, scope_in, scope_out, acceptance_criteria, "
              "constraints, assumptions with source user|ai_proposed, "
              "open_questions). If detailed or --fast, propose the spec "
              "for one-Enter approval. End with exactly one fenced "
              "block: ```orchestrator-proposal "
              "{\"goal\":{\"title\":...,\"objective\":...,"
              "\"done_criteria\":...,\"spec\":{...},"
              "\"questions\":[...]},\"tasks\":[{\"account_id\":...,"
              "\"title\":...,\"initial_message\":...}]} ``` using only "
              "account ids from the snapshot/accounts list; a tagged "
              "@account worker must be the task account; do not claim "
              "it is created — the user confirms in the UI.]")
        self.dispatch("send", {"account_id": account_id,
                               "session_id": session_id, "text": wrapper})
        board.audit("chat_sent", account_id=account_id,
                    session_id=session_id)
        return {"ok": True, "baseline": baseline,
                "session_id": session_id, "account_id": account_id,
                "goal_id": goal_id, "board": board.public()}

    def _detail_sessions(self, account_id):
        try:
            result = self.dispatch("sessions", {"account_id": account_id})
        except Exception:
            return []
        rows = result.get("sessions") if isinstance(result, dict) else []
        return [{"session_id": row["session_id"],
                 "title": row.get("title") or "untitled"}
                for row in rows or []
                if isinstance(row, dict) and row.get("session_id")]

    @staticmethod
    def _audit_refs(board, row):
        """Goal/task/account ids one audit row touches (inbox included)."""
        refs = {"goal": set(), "task": set(), "account": set()}
        action = row.get("action") if isinstance(row.get("action"), dict) \
            else {}
        for source in (row, action):
            for field, key in (("goal_id", "goal"), ("task_id", "task"),
                               ("account_id", "account")):
                if source.get(field):
                    refs[key].add(source[field])
        if row.get("inbox_id"):
            item = next((i for i in board.data.get("inbox") or []
                         if i.get("id") == row["inbox_id"]), None)
            if item:
                for field, key in (("goal_id", "goal"),
                                   ("task_id", "task"),
                                   ("account_id", "account")):
                    if item.get(field):
                        refs[key].add(item[field])
        return refs

    def _orchestrate_detail(self, params):
        kind = params.get("kind")
        if kind not in ("goal", "task", "worker"):
            raise BadRequest("'kind' must be 'goal', 'task' or 'worker'")
        ident = params.get("id")
        if not isinstance(ident, str) or not ident.strip():
            raise BadRequest("'id' must be a non-empty string")
        board = self._orchestrator_board()
        accounts = self._orch_accounts(board)
        detail = {"kind": kind, "tasks": [], "audit": [],
                  "latest_reply": None, "sessions": []}
        rows = board.recent_audit(limit=1000)
        try:
            if kind == "goal":
                detail["goal"] = board.get_goal(ident)
                detail["tasks"] = board.list_tasks(goal_id=ident)
                task_ids = {t["id"] for t in detail["tasks"]}
                rows = [r for r in rows
                        if (refs := self._audit_refs(board, r))
                        and (ident in refs["goal"]
                             or refs["task"] & task_ids)]
            elif kind == "task":
                task = board.get_task(ident)
                detail["task"] = task
                detail["tasks"] = [task]
                try:
                    detail["goal"] = board.get_goal(task["goal_id"])
                except BoardError:
                    detail["goal"] = None
                rows = [r for r in rows
                        if ident in self._audit_refs(board, r)["task"]]
                detail["sessions"] = self._detail_sessions(
                    task["account_id"])
                try:
                    opened = self.dispatch("open", {
                        "account_id": task["account_id"],
                        "session_id": task["session_id"],
                        "title": task["title"], "limit": 20})
                    raw = opened.get("messages") \
                        if isinstance(opened, dict) else []
                    finals = [m for m in raw or []
                              if isinstance(m, dict)
                              and m.get("role") == "assistant"
                              and m.get("final", True)
                              and (m.get("text") or "").strip()]
                    if finals:
                        latest = max(finals,
                                     key=lambda m: m.get("seq") or 0)
                        detail["latest_reply"] = {
                            "text": latest["text"],
                            "at_ms": latest.get("at_ms"),
                            "seq": latest.get("seq")}
                except Exception as e:
                    detail["error"] = str(e)
            else:  # worker
                self._require_account(ident)
                detail["account"] = next(
                    (row for row in accounts if row.get("id") == ident),
                    {"id": ident, "label": ident})
                detail["tasks"] = [t for t in board.list_tasks()
                                   if t.get("account_id") == ident]
                task_ids = {t["id"] for t in detail["tasks"]}
                rows = [r for r in rows
                        if (refs := self._audit_refs(board, r))
                        and (ident in refs["account"]
                             or refs["task"] & task_ids)]
                detail["sessions"] = self._detail_sessions(ident)
        except BoardError as e:
            raise BadRequest(str(e)) from None
        detail["audit"] = self._orchestrate_activity(
            board, accounts, rows=rows)
        return {"board": board.public(), "accounts": accounts,
                "detail": detail}

    def _send_initial(self, board, task, text, warnings):
        """Initial message into a task's exact session; never fatal."""
        try:
            self.dispatch("open", {"account_id": task["account_id"],
                                   "session_id": task["session_id"],
                                   "title": task["title"], "limit": 20})
            self.dispatch("send", {"account_id": task["account_id"],
                                   "session_id": task["session_id"],
                                   "text": text})
        except Exception as e:
            warnings.append(f"initial message for {task['id']}: {e}")
            board.audit("action_error", task_id=task["id"], error=str(e))

    def _orchestrate_action(self, params):
        action = params.get("action")
        board = self._orchestrator_board()

        def need(field):
            value = params.get(field)
            if not isinstance(value, str) or not value.strip():
                raise BadRequest(f"'{field}' must be a non-empty string")
            return value

        def opt(field):
            value = params.get(field)
            if value is not None and (not isinstance(value, str)
                                      or not value.strip()):
                raise BadRequest(f"'{field}' must be a non-empty string")
            return value.strip() if isinstance(value, str) else None

        extra, warnings = {}, []
        try:
            if action == "pause_all":
                board.set_paused(True)
            elif action == "resume_all":
                board.set_paused(False)
            elif action == "pause_goal":
                board.set_goal_status(need("goal_id"), "paused")
            elif action == "resume_goal":
                board.set_goal_status(need("goal_id"), "pursuing")
            elif action == "resolve_inbox":
                board.resolve_inbox(need("inbox_id"))
            elif action == "close_task":
                board.close_task(need("task_id"), need("evidence"))
            elif action == "nudge_task":
                task = board.get_task(need("task_id"))
                if task["status"] not in ("open", "working",
                                          "waiting_approval", "blocked"):
                    raise BadRequest(f"task '{task['id']}' is closed")
                text = params.get("text")
                if text is not None and (not isinstance(text, str)
                                         or not text.strip()):
                    raise BadRequest("'text' must be a non-empty string")
                text = text or (
                    f"Reminder: please continue '{task['title']}'. "
                    "Report concrete evidence when it is done, or say "
                    "exactly what is blocking you.")
                if not self.demo:
                    # Send into the task's exact session, never whatever
                    # chat happens to be tracked on that account.
                    board.record_sent(Board.sent_hash(task["id"], text),
                                      task["id"])
                    self.dispatch("open", {
                        "account_id": task["account_id"],
                        "session_id": task["session_id"],
                        "title": task["title"], "limit": 20})
                    self.dispatch("send", {
                        "account_id": task["account_id"],
                        "session_id": task["session_id"], "text": text})
                board.record_nudge(task["id"], count_budget=False)
                board.audit("task_nudged", task_id=task["id"],
                            demo=self.demo)
            elif action == "set_orchestrator":
                # Changing account resets the pinned session (it belongs
                # to the old account); set_orchestrator audits the change.
                board.set_orchestrator(
                    self._require_account(need("account_id")))
            elif action == "create_goal_proposal":
                proposal = validate_proposal(params.get("proposal"))
                digest = proposal_hash(proposal)
                given = (params.get("proposal") or {}).get("hash")
                if given is not None and given != digest:
                    raise BadRequest("proposal hash does not match")
                for spec in proposal["tasks"]:
                    self._require_account(spec["account_id"])
                annotated = board.annotate_proposal(proposal)
                warnings.extend(
                    w.get("message") for w in annotated.get("warnings") or []
                    if isinstance(w, dict) and w.get("message"))
                goal_spec = proposal["goal"].get("spec")
                questions = proposal["goal"].get("questions")
                if questions:
                    goal = board.create_goal_from_ask(
                        proposal["goal"]["objective"],
                        title=proposal["goal"]["title"],
                        spec=goal_spec, questions=questions,
                        orchestrator_account=board.orchestrator_account)
                    if proposal["tasks"]:
                        for row in board.data["goals"]:
                            if row["id"] == goal["id"]:
                                row["planned_tasks"] = proposal["tasks"]
                        board.save()
                    board.audit("proposal_confirmed", hash=digest,
                                goal_id=goal["id"], drafting=True)
                    extra["goal_id"] = goal["id"]
                    extra["drafting"] = True
                    result = {"ok": True, "board": board.public(), **extra}
                    if warnings:
                        result["warnings"] = warnings
                    return result
                goal = board.add_goal(
                    proposal["goal"]["title"],
                    proposal["goal"]["objective"],
                    done_criteria=proposal["goal"]["done_criteria"],
                    orchestrator_account=board.orchestrator_account)
                if goal_spec:
                    board.set_goal_spec(goal["id"], goal_spec)
                for spec in proposal["tasks"]:
                    session_id = self._new_session(spec["account_id"],
                                                   spec["title"])
                    task = board.add_task(goal["id"], spec["account_id"],
                                          session_id, spec["title"])
                    if spec["initial_message"]:
                        self._send_initial(board, task,
                                           spec["initial_message"],
                                           warnings)
                board.audit("proposal_confirmed", hash=digest,
                            goal_id=goal["id"])
                extra["goal_id"] = goal["id"]
            elif action == "dismiss_proposal":
                board.audit("proposal_dismissed", hash=need("hash"))
            elif action == "add_task":
                goal_id = need("goal_id")
                board.get_goal(goal_id)  # fail before creating a chat
                account_id = self._require_account(need("account_id"))
                title = need("title").strip()
                session_id = opt("session_id") or self._new_session(
                    account_id, title)
                task = board.add_task(goal_id, account_id, session_id,
                                      title)
                initial = opt("initial_message")
                if initial:
                    self._send_initial(board, task, initial, warnings)
                extra["task_id"] = task["id"]
            elif action == "update_goal_budget":
                board.update_goal_budget(need("goal_id"),
                                         params.get("budget"))
            elif action == "close_goal":
                status = params.get("status")
                if status not in ("achieved", "unmet"):
                    raise BadRequest(
                        "'status' must be 'achieved' or 'unmet'")
                board.set_goal_status(need("goal_id"), status,
                                      reason=opt("reason"))
            elif action == "add_goal":
                criteria = params.get("done_criteria")
                if criteria is not None and not isinstance(criteria, str):
                    raise BadRequest("'done_criteria' must be a string")
                goal = board.add_goal(
                    need("title"), need("objective"),
                    done_criteria=criteria or "",
                    orchestrator_account=board.orchestrator_account)
                extra["goal_id"] = goal["id"]
            elif action == "select_goal":
                board.select_goal(need("goal_id"))
            elif action == "set_alias":
                kind = need("kind")
                ident = params.get(f"{kind}_id") or params.get("id")
                if not isinstance(ident, str) or not ident.strip():
                    raise BadRequest(f"'{kind}_id' must be a non-empty string")
                extra.update(board.set_alias(kind, ident, need("alias")))
            elif action == "reply_inbox":
                code = params.get("code") or params.get("inbox_id")
                if not isinstance(code, str) or not code.strip():
                    raise BadRequest("'code' must be a non-empty string")
                decision = params.get("decision")
                text = opt("text")
                if decision is None and text and text.strip().lower() in (
                        "approve", "approved", "allow", "yes",
                        "deny", "denied", "reject", "no"):
                    decision = "approve" if text.strip().lower() in (
                        "approve", "approved", "allow", "yes") else "deny"
                # Peek at the route first and only mark the item
                # resolved after it actually executed: resolving first
                # used to lose the item when the decide then failed.
                resolved = board.resolve_needs_you(
                    code.strip(), reply=text, decision=decision,
                    mark_resolved=False)
                route = resolved.get("route") or {}
                extra["code"] = resolved.get("code")
                extra["route"] = route
                if route.get("type") == "worker_message" and not self.demo:
                    self.dispatch("open", {
                        "account_id": route["account_id"],
                        "session_id": route["session_id"],
                        "title": "Orchestrator reply", "limit": 20})
                    self.dispatch("send", {
                        "account_id": route["account_id"],
                        "session_id": route["session_id"],
                        "text": route["text"]})
                elif route.get("type") == "approval_decision":
                    extra.update(self._decide_needs_you_approval(route))
                board.resolve_needs_you(code.strip(), reply=text,
                                        decision=decision)
            elif action == "answer_questions":
                goal_id = params.get("goal_id") or (
                    board.selected_goal() or {}).get("id")
                if not goal_id:
                    raise BadRequest("'goal_id' is required")
                answers = params.get("answers")
                if not isinstance(answers, list) or not answers:
                    raise BadRequest("'answers' must be a non-empty list")
                board.answer_questions(goal_id, answers)
                extra["goal_id"] = goal_id
            elif action == "approve_spec":
                goal_id = params.get("goal_id") or (
                    board.selected_goal() or {}).get("id")
                if not goal_id:
                    raise BadRequest("'goal_id' is required")
                if params.get("spec") is not None:
                    board.set_goal_spec(goal_id, params["spec"])
                tasks = params.get("tasks")
                if tasks is None:
                    goal = board.get_goal(goal_id)
                    tasks = goal.get("planned_tasks") or []
                result_spec = board.approve_goal_spec(goal_id, tasks=tasks)
                for planned in result_spec.get("planned_tasks") or []:
                    self._require_account(planned["account_id"])
                    session_id = self._new_session(
                        planned["account_id"], planned["title"])
                    task = board.add_task(
                        goal_id, planned["account_id"], session_id,
                        planned["title"],
                        criteria=planned.get("criteria"))
                    if planned.get("initial_message"):
                        brief = board.format_task_brief(
                            task["id"], planned["initial_message"])
                        self._send_initial(board, task, brief, warnings)
                    warnings.extend(
                        w.get("message") for w in planned.get("warnings") or []
                        if w.get("message"))
                extra["goal_id"] = goal_id
            elif action == "cancel_spec":
                goal_id = params.get("goal_id") or (
                    board.selected_goal() or {}).get("id")
                if not goal_id:
                    raise BadRequest("'goal_id' is required")
                board.set_goal_status(goal_id, "unmet",
                                      reason="spec cancelled by user")
                extra["goal_id"] = goal_id
            else:
                raise BadRequest(f"unknown orchestrate action '{action}'")
        except BoardError as e:
            raise BadRequest(str(e)) from None
        result = {"ok": True, "board": board.public(), **extra}
        if warnings:
            result["warnings"] = warnings
        return result

    def _decide_needs_you_approval(self, route):
        """Execute a Needs-You approval decision on the real card.

        Goes through the `approvals` method first, so the card passes
        the same publish_approvals/auto-approve hook as every other
        path (a card the policy can decide is already gone). The
        user's approve maps to the card's one-time allow option —
        never a silent allow_always grant; a card offering only
        always-allow must be granted deliberately in the F2 picker.
        """
        account_id = route.get("account_id")
        approval_id = route.get("approval_id")
        decision = route.get("decision")
        if decision not in ("approve", "deny"):
            raise BadRequest(
                "this needs-you item is an approval; reply approve or deny")
        if not account_id or not approval_id:
            raise BadRequest("approval item is missing its account/card")
        got = self.dispatch("approvals", {"account_id": account_id})
        row = next((r for r in (got or {}).get("pending") or []
                    if isinstance(r, dict) and r.get("id") == approval_id),
                   None)
        if row is None:
            # Already decided (auto-approve or elsewhere): the
            # needs-you item is satisfied, not an error.
            return {"approval_decided": approval_id, "already_decided": True}
        option = allow_once_option(row) if decision == "approve" \
            else deny_option(row)
        if option is None:
            if decision == "approve" and any(
                    _is_persistent_allow(o) for o in row.get("options") or []):
                raise BadRequest(
                    "this card only offers “always allow”; grant that "
                    "persistent scope deliberately in the F2 picker")
            raise BadRequest(
                f"this card offers no {decision} option (offered: "
                + ", ".join(str(o.get("kind"))
                            for o in row.get("options") or []) + ")")
        params = {"account_id": account_id, "id": approval_id,
                  "decision": option["kind"],
                  "revision": row.get("revision")}
        if option.get("scope"):
            params["scope"] = option["scope"]
        self.dispatch("approval_decide", params)
        return {"approval_decided": approval_id,
                "decision_kind": option["kind"]}

    def _spawn_runtime(self, acct):
        """Start monitoring a newly registered account; caller holds _lock."""
        cfg = cli.load_config(acct["id"])
        backend = Backend(self._tagged(acct["id"]), cfg=cfg,
                          account_id=acct["id"], account_label=acct["label"])
        tagged = self._tagged(acct["id"])
        backend.emit = tagged
        backend.tracker.emit = tagged
        backend.background = acct["id"] != self.active_id
        runtime = _Runtime(backend)
        self.runtimes[acct["id"]] = runtime
        runtime.start()  # eager connect runs on its own thread
        return backend

    def _add_account(self, params):
        if self.demo:
            raise BadRequest("demo accounts are fixed; add real accounts with "
                             "`muse-cli accounts add <label>`")
        label = params.get("label")
        if not isinstance(label, str) or not label.strip():
            raise BadRequest("'label' must be a non-empty string")
        with self._lock:
            acct = account_store.add_account(cli.CONFIG_DIR, label)
            backend = self._spawn_runtime(acct)
            return {"account": backend.account_row(),
                    "accounts": self.account_rows(),
                    "active_account_id": self.active_id}

    def _maybe_auto_sync(self):
        """First connect kicks off a background Chrome auto-import once.

        It must not slow that connect down, so it runs on its own thread
        and reports through the accounts_updated event when done."""
        with self._lock:
            if not self.auto_import or self._auto_sync_started:
                return
            self._auto_sync_started = True
        try:
            threading.Thread(target=self._auto_sync, daemon=True,
                             name="muse-auto-import").start()
        except BaseException as e:
            log_exception("starting Chrome auto-import failed", e)

    def _auto_sync(self):
        try:
            self._sync_chrome({})
        except BaseException as e:
            # Background import (browser scan/decrypt/probe) failing
            # must never take the bridge or any account down with it.
            log_exception("Chrome account auto-import failed", e)
            try:
                self.emit("log", {"level": "error",
                                  "text": f"Chrome account auto-import failed: {e}"})
            except BaseException:
                pass

    def _sync_chrome(self, params):
        if self.demo:
            raise BadRequest("demo accounts are fixed; auto-import runs "
                             "against real Chrome profiles")
        dry_run = params.get("dry_run", False)
        if not isinstance(dry_run, bool):
            raise BadRequest("'dry_run' must be a boolean")
        # Serialized: a manual sync and the background auto-sync must not
        # register the same profile twice. Other requests are unaffected.
        with self._sync_lock:
            summary = cli.sync_chrome_accounts(dry_run=dry_run)
            if not isinstance(summary, dict):
                raise RuntimeError(f"sync returned {type(summary).__name__}")
            for key in ("imported", "updated", "skipped"):
                if not isinstance(summary.get(key), list):
                    summary[key] = []
            if not dry_run:
                # Remember which profile each account came from so the
                # login picker can match it without decrypting again.
                for row in summary["imported"] + summary["updated"]:
                    if isinstance(row, dict) and row.get("id") \
                            and row.get("browser") and row.get("profile"):
                        try:
                            account_store.update_account(
                                cli.CONFIG_DIR, row["id"],
                                **self._login_meta_fields(
                                    row["browser"], row["profile"],
                                    row.get("profile_name"),
                                    row.get("email")))
                        except Exception:
                            pass
                with self._lock:
                    for row in summary["imported"]:
                        row_id = row.get("id") if isinstance(row, dict) else None
                        if not row_id or row_id in self.runtimes:
                            continue
                        try:
                            acct, _ = account_store.get_account(
                                cli.CONFIG_DIR, row_id)
                            self._spawn_runtime(acct)
                        except BaseException as e:
                            # Registered but not monitored this run; the
                            # next launch picks it up. Other imports and
                            # the sync result itself must still land.
                            log_exception(
                                f"spawning imported account {row_id} failed", e)
                    for row in summary["updated"]:
                        row_id = row.get("id") if isinstance(row, dict) else None
                        runtime = self.runtimes.get(row_id)
                        if runtime is not None:
                            # Reconnect with the refreshed cookies on the
                            # account's own queue; nobody waits on it here.
                            runtime.enqueue("account_refresh", {})
            result = {"accounts": self.account_rows(),
                      "active_account_id": self.active_id,
                      "summary": summary, **summary}
        try:
            self.emit("accounts_updated", result)
        except BaseException as e:
            log_exception("accounts_updated emit failed", e)
        return result

    # -- login picker ------------------------------------------------------
    # login_profiles_list: every browser profile (signed in or not) with
    # its account match; login_profile_import: import/refresh the chosen
    # signed-in profile, deduped by vm; login_profile_open: open a
    # signed-out profile at muse.ai, poll for the sign-in (timeout
    # configurable, cancellable), then import it and emit
    # accounts_updated. Cookie values never enter any payload.

    @staticmethod
    def _profile_ref(params):
        """(browser, profile) from {browser, profile} or {id|profile_id}."""
        browser = params.get("browser")
        profile = params.get("profile") or params.get("profile_dir")
        ident = params.get("profile_id") or params.get("id")
        if ident is not None:
            if not isinstance(ident, str) or ":" not in ident:
                raise BadRequest("'profile_id' must look like "
                                 "'chrome:Profile 1'")
            browser, profile = ident.split(":", 1)
        if not isinstance(browser, str) or not browser:
            raise BadRequest("'browser' must be a non-empty string "
                             "(or pass 'profile_id')")
        if not isinstance(profile, str) or not profile:
            raise BadRequest("'profile' must be a non-empty string "
                             "(or pass 'profile_id')")
        return browser, profile

    @staticmethod
    def _login_meta_fields(browser, profile, profile_name=None, email=None):
        """Registry kwargs for an account's source profile.

        A profile_name that is just the directory adds nothing over
        login_profile and must not overwrite a real display name, so it
        is left out (update_account also ignores None values).
        """
        return {"login_browser": browser, "login_profile": profile,
                "login_profile_name": profile_name
                if profile_name and profile_name != profile else None,
                "login_email": email}

    def _backfill_login_source(self, acct, browser, profile,
                               profile_name=None, email=None,
                               identity_name=None):
        """Fill source metadata an older registry entry is missing.

        A picker rescan that matches a profile to an account (by source
        or by vm) heals accounts registered before the metadata existed,
        without overwriting values already recorded.
        """
        wanted = self._login_meta_fields(browser, profile, profile_name,
                                         email)
        if identity_name:
            wanted["identity_name"] = identity_name
        missing = {k: v for k, v in wanted.items()
                   if v and not acct.get(k)}
        if not missing:
            return
        try:
            account_store.update_account(cli.CONFIG_DIR, acct["id"],
                                         **missing)
        except Exception:
            return
        acct.update(missing)

    @staticmethod
    def _bool_param(params, key, default):
        value = params.get(key, default)
        if not isinstance(value, bool):
            raise BadRequest(f"'{key}' must be a boolean")
        return value

    @staticmethod
    def _seconds_param(params, key, default, low, high):
        value = params.get(key, default)
        if isinstance(value, bool) or not isinstance(value, (int, float)) \
                or not low <= value <= high:
            raise BadRequest(f"'{key}' must be a number from {low} to {high}")
        return float(value)

    def _demo_login_profiles(self):
        if self._demo_profiles is None:
            from .demo import DemoLoginProfiles
            self._demo_profiles = DemoLoginProfiles()
        return self._demo_profiles

    def _known_accounts_by_vm(self, probe_missing=False):
        """{vm_id: account} for the registry, optionally probing logins
        whose vm was never recorded (the legacy default) so they match
        instead of registering a duplicate — same rule as sync-chrome."""
        accounts, _active = account_store.list_accounts(cli.CONFIG_DIR)
        known = {a["vm_id"]: a for a in accounts if a.get("vm_id")}
        if probe_missing:
            for acct in accounts:
                if acct.get("vm_id"):
                    continue
                # The picker rescans every few seconds; a login that
                # would not probe must not be re-probed on every rescan.
                if time.monotonic() - self._known_probe_at.get(
                        acct["id"], 0) < 300:
                    continue
                cookies_file = self._account_cookies_file(acct)
                if not os.path.isfile(cookies_file):
                    continue
                self._known_probe_at[acct["id"]] = time.monotonic()
                vm_id = cli._probe_vm_id(cookies_file)
                if vm_id and vm_id not in known:
                    known[vm_id] = acct
                    account_store.mark_checked(
                        cli.CONFIG_DIR, acct["id"], status="signed_in",
                        vm_id=vm_id)
        return accounts, known

    @staticmethod
    def _account_cookies_file(acct):
        cookies_file = account_store.account_paths(
            cli.CONFIG_DIR, acct)["cookies_file"]
        if acct["id"] == "default" and cli.COOKIES_FILE != os.path.join(
                cli.CONFIG_DIR, "cookies.txt"):
            cookies_file = cli.COOKIES_FILE
        return cookies_file

    def _login_profiles_list(self, params):
        probe = self._bool_param(params, "probe", True)
        if self.demo:
            rows = self._demo_login_profiles().list()
        else:
            rows = browsers.all_browser_profiles()
            accounts, known = self._known_accounts_by_vm(
                probe_missing=probe)
            by_source = {(a.get("login_browser"), a.get("login_profile")): a
                         for a in accounts
                         if a.get("login_browser") and a.get("login_profile")}
            for row in rows:
                row.update({"vm_id": None, "account_id": None,
                            "account_label": None, "account_alias": None,
                            "identity_name": None, "identity_email": None,
                            "imported": False,
                            "waiting": (row["browser"], row["profile"])
                            in self._login_waits})
                acct = by_source.get((row["browser"], row["profile"]))
                if acct is not None:
                    # Rescan self-heals: an account that recorded its
                    # source directory before display names existed
                    # gains the name the browser shows for it.
                    self._backfill_login_source(
                        acct, row["browser"], row["profile"],
                        profile_name=row.get("profile_name"))
                    row.update({"vm_id": acct.get("vm_id"),
                                "account_id": acct["id"],
                                "account_label": acct["label"],
                                "account_alias": acct["label"],
                                "identity_name": acct.get("identity_name"),
                                "identity_email": acct.get("login_email"),
                                "imported": True})
                    continue
                if not probe or row["login_state"] != "signed_in" \
                        or not row["readable"]:
                    continue
                # Match by vm: decrypt this profile's login and ask
                # muse.ai whose it is. A failure is per-profile data,
                # never a failed list, and values stay in memory. The
                # picker rescans every few seconds while waiting, so
                # probe results are cached per login expiry instead of
                # decrypting + probing on every rescan.
                cache_key = (row["browser"], row["profile"], row["expires"])
                cached = self._profile_probe_cache.get(cache_key)
                if cached is not None and time.monotonic() - cached[0] < 300:
                    _at, vm_id, name, email, probe_error = cached
                    if probe_error:
                        row["probe_error"] = probe_error
                        continue
                else:
                    try:
                        jar, _source = browsers.read_profile_login(
                            row["browser"], row["profile"])
                        info = cli.fetch_session_info(cli._jar_header(jar))
                    except Exception as e:
                        self._profile_probe_cache[cache_key] = (
                            time.monotonic(), None, None, None, str(e))
                        row["probe_error"] = str(e)
                        continue
                    vm_id = info.get("vm_id") if isinstance(info, dict) else None
                    name, email = cli._session_identity(info)
                    self._profile_probe_cache[cache_key] = (
                        time.monotonic(), vm_id, name, email, None)
                row["vm_id"] = vm_id
                row["identity_name"] = name
                row["identity_email"] = email
                acct = known.get(vm_id)
                if acct is not None:
                    # Matched by vm: record where this account lives so
                    # later rescans match by source and its row can name
                    # the profile/email to sign in again.
                    self._backfill_login_source(
                        acct, row["browser"], row["profile"],
                        profile_name=row.get("profile_name"), email=email,
                        identity_name=name)
                    row.update({"account_id": acct["id"],
                                "account_label": acct["label"],
                                "account_alias": acct["label"],
                                "identity_name": name
                                or acct.get("identity_name"),
                                "identity_email": email
                                or acct.get("login_email"),
                                "imported": True})
        return {"profiles": rows, "accounts": self.account_rows(),
                "active_account_id": self.active_id}

    def _import_login_jar(self, browser, profile, jar, profile_row=None):
        """Register/refresh the account this jar belongs to (vm dedupe).

        Caller holds _sync_lock. Emits accounts_updated + login_profile
        and returns the result payload. Raises BadRequest with a clear
        reason when the login cannot be verified.
        """
        try:
            info = cli.fetch_session_info(cli._jar_header(jar))
        except Exception as e:
            raise BadRequest(
                f"could not verify the muse.ai login in {browser} "
                f"profile '{profile}': {e}") from None
        vm_id = info.get("vm_id") if isinstance(info, dict) else None
        if not vm_id:
            raise BadRequest(
                f"muse.ai did not return a vm_id for {browser} profile "
                f"'{profile}'; the login may have expired — sign in "
                "there again and retry")
        name, email = cli._session_identity(info)
        # Session OK is not import OK: prove the gateway accepts this
        # login before writing anything, so a 400 (stale VM/token
        # pairing, VM not ready) is reported as the failing step
        # instead of a false "imported" that stays offline.
        try:
            cli._probe_gateway(jar, vm_id)
        except Exception as e:
            raise BadRequest(
                f"login in {browser} profile '{profile}' verified "
                f"but was not imported: {e}") from None
        accounts, known = self._known_accounts_by_vm(probe_missing=True)
        acct = known.get(vm_id)
        if acct is None:
            # Re-signing-in in an account's own source profile updates
            # that account even when the VM changed (handoff), instead
            # of creating a duplicate while the old row stays offline.
            acct = next((a for a in accounts
                         if a.get("login_browser") == browser
                         and a.get("login_profile") == profile), None)
        vm_changed = bool(acct is not None and acct.get("vm_id")
                          and acct["vm_id"] != vm_id)
        created = acct is None
        if created:
            label = name or email or (
                f"{browsers.BROWSER_LABELS.get(browser, browser.title())} "
                f"{(profile_row or {}).get('profile_name') or profile}")
            acct = account_store.add_account(cli.CONFIG_DIR, label)
        try:
            paths = account_store.account_paths(cli.CONFIG_DIR, acct)
            account_store.write_cookie_jar(
                self._account_cookies_file(acct), jar)
            usage_store.clear_usage_cache(acct["id"])
            cli._drop_tokens(paths["tokens_file"])
            cli._clear_vm_pin({"config_file": paths["config_file"]})
            account_store.mark_checked(
                cli.CONFIG_DIR, acct["id"], status="signed_in",
                vm_id=vm_id, identity_name=name)
            account_store.update_account(
                cli.CONFIG_DIR, acct["id"],
                **self._login_meta_fields(
                    browser, profile,
                    (profile_row or {}).get("profile_name"), email))
        except BaseException:
            if created:
                try:
                    account_store.remove_account(
                        cli.CONFIG_DIR, acct["id"], purge=True)
                except Exception:
                    pass
            raise
        acct, _ = account_store.get_account(cli.CONFIG_DIR, acct["id"])
        with self._lock:
            runtime = self.runtimes.get(acct["id"])
            if runtime is None:
                try:
                    self._spawn_runtime(acct)
                except BaseException as e:
                    log_exception(
                        f"spawning imported account {acct['id']} failed", e)
            else:
                runtime.enqueue("account_refresh", {})
        action = "imported" if created else "updated"
        summary = {"imported": [], "updated": [], "skipped": []}
        profile_name = (profile_row or {}).get("profile_name") or profile
        summary[action].append(
            {"browser": browser,
             "browser_label": (profile_row or {}).get("browser_label")
             or browsers.browser_label(browser),
             "profile": profile, "profile_name": profile_name,
             "email": email, "vm_id": vm_id,
             "identity_name": name, "id": acct["id"], "label": acct["label"]})
        profile_out = {**(profile_row or {}), "browser": browser,
                       "browser_label": (profile_row or {}).get(
                           "browser_label")
                       or browsers.browser_label(browser),
                       "profile": profile, "profile_name": profile_name,
                       "login_state": "signed_in",
                       "signed_in": True, "has_login": True,
                       "vm_id": vm_id, "account_id": acct["id"],
                       "account_label": acct["label"],
                       "account_alias": acct["label"],
                       "identity_name": name, "identity_email": email,
                       "imported": True, "waiting": False}
        result = {"ok": True, "action": action, "profile": profile_out,
                  "gateway_ok": True, "vm_changed": vm_changed,
                  "account": next(
                      (r for r in self.account_rows()
                       if r["id"] == acct["id"]), None),
                  "accounts": self.account_rows(),
                  "active_account_id": self.active_id,
                  "summary": summary, **summary}
        self._emit_login_result(result)
        return result

    def _emit_login_result(self, result):
        try:
            self.emit("accounts_updated", result)
            self.emit("login_profile", {
                "state": result.get("action") or "imported",
                "profile": result.get("profile"),
                "account": result.get("account"),
                "accounts": result.get("accounts"),
                "active_account_id": result.get("active_account_id")})
        except BaseException as e:
            log_exception("accounts_updated emit failed", e)

    def _demo_import_result(self, row, action):
        # A guest profile imports as a new demo account runtime so the
        # accounts list and the profile row agree.
        if row["account_id"] is None:
            from .demo import DemoBackend
            account_id = account_store.slugify(row["account_label"]
                                               or row["profile_name"])
            with self._lock:
                if account_id not in self.runtimes:
                    backend = DemoBackend(
                        self._tagged(account_id), account_id=account_id,
                        account_label=row["account_label"]
                        or row["profile_name"], variant="personal")
                    tagged = self._tagged(account_id)
                    backend.emit = tagged
                    backend.tracker.emit = tagged
                    backend.background = True
                    backend.demo_login_source = {
                        "login_browser": row["browser"],
                        "login_profile": row["profile"],
                        "login_profile_name": row.get("profile_name"),
                        "login_email": row.get("identity_email")}
                    runtime = _Runtime(backend)
                    self.runtimes[account_id] = runtime
                    runtime.start()
            row = {**row, "account_id": account_id}
            stored = self._demo_login_profiles().find(
                row["browser"], row["profile"])
            if stored is not None:
                stored["account_id"] = account_id
        else:
            # Signing in again inside the source profile brings the
            # offline demo account back online.
            with self._lock:
                runtime = self.runtimes.get(row["account_id"])
            sign_in = getattr(runtime.backend, "demo_sign_in", None) \
                if runtime is not None else None
            if sign_in is not None and sign_in():
                runtime.enqueue("account_refresh", {})
        summary = {"imported": [], "updated": [], "skipped": []}
        summary[action].append(
            {"browser": row["browser"],
             "browser_label": row.get("browser_label"),
             "profile": row["profile"],
             "profile_name": row.get("profile_name"),
             "email": row.get("identity_email"),
             "vm_id": row["vm_id"], "id": row["account_id"],
             "label": row["account_label"]})
        result = {"ok": True, "action": action, "profile": row,
                  "account": next(
                      (r for r in self.account_rows()
                       if r["id"] == row["account_id"]), None),
                  "accounts": self.account_rows(),
                  "active_account_id": self.active_id,
                  "summary": summary, **summary}
        self._emit_login_result(result)
        return result

    def _login_profile_import(self, params):
        browser, profile = self._profile_ref(params)
        if self.demo:
            row, action = self._demo_login_profiles().import_profile(
                browser, profile)
            return self._demo_import_result(row, action)
        with self._sync_lock:
            try:
                row = browsers.find_browser_profile(browser, profile)
                if not row["readable"]:
                    raise BadRequest(row["error"])
                if row["login_state"] != "signed_in":
                    raise BadRequest(
                        f"{row['browser_label']} profile "
                        f"'{row['profile_name']}' has no muse.ai login "
                        "yet; open it with login_profile_open and sign "
                        "in first")
                jar, _source = browsers.read_profile_login(browser, profile)
            except browsers.BrowserCookieError as e:
                raise BadRequest(str(e)) from None
            return self._import_login_jar(browser, profile, jar, row)

    def _login_profile_open(self, params):
        browser, profile = self._profile_ref(params)
        timeout = self._seconds_param(params, "timeout_s", 600, 1, 3600)
        poll = self._seconds_param(params, "poll_s", 2, 0.2, 30)
        wait = self._bool_param(params, "wait", False)
        force_open = self._bool_param(params, "force_open", False)
        key = (browser, profile)
        if self.demo:
            return self._demo_login_profile_open(
                browser, profile, timeout, wait, force_open)
        try:
            row = browsers.find_browser_profile(browser, profile)
        except browsers.BrowserCookieError as e:
            raise BadRequest(str(e)) from None
        if not row["readable"]:
            raise BadRequest(row["error"])
        if row["login_state"] == "signed_in" and not force_open:
            # Nothing to sign in to: import/refresh it directly.
            result = self._login_profile_import(params)
            return {**result, "opened": False, "waiting": False}
        with self._login_lock:
            existing = self._login_waits.get(key)
            if existing is not None:
                return {"ok": True, "opened": True, "waiting": True,
                        "wait_id": existing["wait_id"], "profile": row,
                        "timeout_s": existing["timeout_s"],
                        "accounts": self.account_rows(),
                        "active_account_id": self.active_id}
            cancel = threading.Event()
            wait_id = f"{browser}:{profile}"
            self._login_waits[key] = {"wait_id": wait_id, "cancel": cancel,
                                      "timeout_s": timeout,
                                      "started_at_ms": _now_ms()}
        baseline = None
        if row["login_state"] == "signed_in":
            # force_open on a signed-in profile: only a *changed* login
            # (switching accounts in that window) gets imported.
            try:
                jar, _source = browsers.read_profile_login(browser, profile)
                baseline = browsers._sess_fingerprint(jar)
            except browsers.BrowserCookieError:
                baseline = None
        try:
            opened = browsers.open_browser_profile(browser, profile)
        except browsers.BrowserCookieError as e:
            with self._login_lock:
                self._login_waits.pop(key, None)
            raise BadRequest(str(e)) from None
        self.emit("login_profile", {"state": "waiting", "profile": row,
                                    "wait_id": wait_id,
                                    "timeout_s": timeout})
        if wait:
            return self._wait_and_import(browser, profile, row, timeout,
                                         poll, cancel, baseline, opened)
        thread = threading.Thread(
            target=self._wait_and_import,
            args=(browser, profile, row, timeout, poll, cancel, baseline,
                  opened),
            kwargs={"background": True}, daemon=True,
            name=f"muse-login-{browser}-{profile}")
        thread.start()
        return {"ok": True, "opened": True, "waiting": True,
                "wait_id": wait_id, "profile": row, "timeout_s": timeout,
                "poll_s": poll, "url": opened["url"],
                "accounts": self.account_rows(),
                "active_account_id": self.active_id}

    def _wait_and_import(self, browser, profile, row, timeout, poll,
                         cancel, baseline, opened, background=False):
        key = (browser, profile)
        try:
            jar, _source = browsers.wait_for_profile_login(
                browser, profile, timeout=timeout, poll=poll,
                cancel=cancel, baseline_fingerprint=baseline)
            with self._sync_lock:
                result = self._import_login_jar(browser, profile, jar, row)
            return {**result, "opened": True, "waiting": False,
                    "url": opened["url"]}
        except browsers.LoginWaitCancelled as e:
            self.emit("login_profile", {"state": "cancelled",
                                        "profile": row, "error": str(e)})
            if background:
                return None
            raise BadRequest(str(e)) from None
        except browsers.BrowserCookieError as e:
            state = "timeout" if "timed out" in str(e) else "error"
            self.emit("login_profile", {"state": state, "profile": row,
                                        "error": str(e)})
            self.emit("log", {"level": "error", "text": str(e)})
            if background:
                return None
            raise BadRequest(str(e)) from None
        except BadRequest as e:
            self.emit("login_profile", {"state": "error", "profile": row,
                                        "error": str(e)})
            if background:
                self.emit("log", {"level": "error", "text": str(e)})
                return None
            raise
        finally:
            with self._login_lock:
                current = self._login_waits.get(key)
                if current is not None and current["cancel"] is cancel:
                    self._login_waits.pop(key, None)

    def _demo_login_profile_open(self, browser, profile, timeout, wait,
                                 force_open):
        demo = self._demo_login_profiles()
        row = demo.find(browser, profile)
        if row is None:
            raise BadRequest(f"no {browser} profile named '{profile}' "
                             "(demo); rescan the profile list")
        if not row["readable"]:
            raise BadRequest(row["error"])
        if row["login_state"] == "signed_in" and not force_open:
            result = self._login_profile_import(
                {"browser": browser, "profile": profile})
            return {**result, "opened": False, "waiting": False}
        row = demo.open_profile(browser, profile)
        self.emit("login_profile", {"state": "waiting", "profile": row,
                                    "wait_id": row["id"],
                                    "timeout_s": timeout})
        if wait:
            done, action = demo.complete_open(browser, profile)
            result = self._demo_import_result(done, action)
            return {**result, "opened": True, "waiting": False}
        def finish():
            # The simulated sign-in lands shortly after the window
            # "opens", unless cancelled first.
            if threading.Event().wait(0.3):
                return
            done, action = demo.complete_open(browser, profile)
            if done is not None:
                self._demo_import_result(done, action)
        threading.Thread(target=finish, daemon=True,
                         name="muse-demo-login").start()
        return {"ok": True, "opened": True, "waiting": True,
                "wait_id": row["id"], "profile": row,
                "timeout_s": timeout,
                "accounts": self.account_rows(),
                "active_account_id": self.active_id}

    def _login_profile_cancel(self, params):
        browser = profile = None
        if params.get("browser") or params.get("profile") \
                or params.get("profile_id") or params.get("id"):
            browser, profile = self._profile_ref(params)
        cancelled = []
        if self.demo:
            rows = self._demo_login_profiles().list()
            for row in rows:
                if browser and (row["browser"], row["profile"]) != (
                        browser, profile):
                    continue
                if self._demo_login_profiles().cancel_open(
                        row["browser"], row["profile"]):
                    cancelled.append(row["id"])
                    self.emit("login_profile",
                              {"state": "cancelled", "profile": row})
        else:
            with self._login_lock:
                keys = [(browser, profile)] if browser else list(
                    self._login_waits)
                for key in keys:
                    entry = self._login_waits.get(key)
                    if entry is not None:
                        entry["cancel"].set()
                        cancelled.append(entry["wait_id"])
        with self._login_lock:
            waiting = [entry["wait_id"]
                       for entry in self._login_waits.values()
                       if entry["wait_id"] not in cancelled]
        return {"ok": True, "cancelled": bool(cancelled),
                "cancelled_waits": cancelled, "waiting": waiting,
                "profiles": self._login_profiles_list(
                    {"probe": False})["profiles"]}


    def _remove_account(self, params):
        account_id = params.get("account_id")
        if not isinstance(account_id, str) or not account_id:
            raise BadRequest("'account_id' must be a non-empty string")
        purge = params.get("purge", False)
        if not isinstance(purge, bool):
            raise BadRequest("'purge' must be a boolean")
        with self._lock:
            runtime = self.runtimes.get(account_id)
            if runtime is None:
                raise BadRequest(f"unknown account '{account_id}'")
            if len(self.runtimes) <= 1:
                raise BadRequest("cannot remove the last account")
            # Claim it atomically, silence it first so a blocked worker
            # cannot emit for a removed account, then stop it outside the
            # lock (bounded join: a busy worker never hangs removal).
            runtime.backend.emit = lambda name, data: None
            runtime.backend.tracker.emit = runtime.backend.emit
            if self.audio_owner == account_id:
                self.audio_owner = None
            del self.runtimes[account_id]
            was_active = self.active_id == account_id
            if was_active:
                self._set_focus(next(iter(self.runtimes)))
        runtime.close()
        if not self.demo:
            try:
                account_store.remove_account(cli.CONFIG_DIR, account_id,
                                             purge=purge)
            except account_store.AccountError as e:
                raise BadRequest(str(e)) from None
            usage_store.clear_usage_cache(account_id)
        if was_active and not self.demo:
            try:
                account_store.set_active(cli.CONFIG_DIR, self.active_id)
            except account_store.AccountError:
                pass
        return {"accounts": self.account_rows(),
                "active_account_id": self.active_id}

    def _rename_account(self, params):
        account_id = params.get("account_id")
        label = params.get("label")
        if not isinstance(account_id, str) or not account_id:
            raise BadRequest("'account_id' must be a non-empty string")
        if not isinstance(label, str) or not label.strip():
            raise BadRequest("'label' must be a non-empty string")
        label = label.strip()
        with self._lock:
            runtime = self.runtimes.get(account_id)
            if runtime is None:
                raise BadRequest(f"unknown account '{account_id}'")
            if not self.demo:
                try:
                    account_store.rename_account(cli.CONFIG_DIR, account_id, label)
                except account_store.AccountError as e:
                    raise BadRequest(str(e)) from None
            runtime.backend.account_label = label
            if runtime.backend.cfg is not None:
                runtime.backend.cfg["account_label"] = label
            return {"accounts": self.account_rows(),
                    "active_account_id": self.active_id}

    def _set_auto_approve(self, params):
        """Set a policy: one account's, or the global default.

        {account_id, policy: off|safe|all} sets that account (persisted
        + applied live + waiting cards re-evaluated on its queue).
        {account_id, policy: "default"} clears it back to inheriting.
        {global: true, policy} (or scope:"global", or no account_id)
        sets the default unset and newly imported accounts inherit,
        applying live to every account without its own policy; an
        explicit per-account off is never overridden by the default
        alone. {all_accounts: true, policy} (scope:"all_accounts") is
        the explicit "everywhere" command: every account's own policy
        plus the global default, applied live to all runtimes. It is
        only ever run on the user's explicit request.
        """
        account_id = params.get("account_id")
        policy = params.get("policy")
        if params.get("all_accounts") or params.get("all") \
                or params.get("scope") in ("all_accounts", "all"):
            if policy not in account_store.AUTO_APPROVE_POLICIES:
                raise BadRequest("'policy' must be one of "
                                 + ", ".join(
                                     account_store.AUTO_APPROVE_POLICIES))
            with self._lock:
                if self.demo:
                    self._demo_auto_approve_default = policy
                    applied = list(self.runtimes)
                else:
                    try:
                        applied = account_store.set_auto_approve_all(
                            cli.CONFIG_DIR, policy)
                    except account_store.AccountError as e:
                        raise BadRequest(str(e)) from None
                for aid, runtime in self.runtimes.items():
                    runtime.backend.set_auto_approve(
                        policy, source="account", own=policy,
                        default=policy)
                    runtime.enqueue("approvals", {})
                return {"accounts": self.account_rows(),
                        "active_account_id": self.active_id,
                        "auto_approve_default": policy,
                        "applied_account_ids": applied}
        want_global = bool(params.get("global")) \
            or params.get("scope") == "global" or not account_id
        if want_global:
            if policy not in account_store.AUTO_APPROVE_POLICIES:
                raise BadRequest("'policy' must be one of "
                                 + ", ".join(
                                     account_store.AUTO_APPROVE_POLICIES))
            with self._lock:
                # Snapshot each account's own policy from the registry
                # (the persisted truth) before writing the default: a
                # backend whose in-memory source is stale must not let
                # the global default override an explicit off.
                own_policies = {}
                if not self.demo:
                    try:
                        registry = account_store.load_registry(
                            cli.CONFIG_DIR)
                        own_policies = {
                            a["id"]: a.get("auto_approve")
                            for a in registry["accounts"]}
                    except Exception:
                        own_policies = {}
                if self.demo:
                    self._demo_auto_approve_default = policy
                else:
                    try:
                        account_store.set_auto_approve_default(
                            cli.CONFIG_DIR, policy)
                    except account_store.AccountError as e:
                        raise BadRequest(str(e)) from None
                applied = []
                for aid, runtime in self.runtimes.items():
                    backend = runtime.backend
                    own = own_policies.get(
                        aid, getattr(backend, "auto_approve_set", None))
                    if own not in account_store.AUTO_APPROVE_POLICIES:
                        backend.set_auto_approve(
                            policy, source="global_default", own=None,
                            default=policy)
                        runtime.enqueue("approvals", {})
                        applied.append(aid)
                    else:
                        # Own policy stands; only the default it would
                        # inherit if cleared moves.
                        backend.set_auto_approve(
                            own, clear_failures=False,
                            source="account", own=own, default=policy)
                return {"accounts": self.account_rows(),
                        "active_account_id": self.active_id,
                        "auto_approve_default": policy,
                        "applied_account_ids": applied}
        if not isinstance(account_id, str) or not account_id:
            raise BadRequest("'account_id' must be a non-empty string")
        inherit = policy in account_store.AUTO_APPROVE_INHERIT[1:]
        if not inherit and policy not in account_store.AUTO_APPROVE_POLICIES:
            raise BadRequest("'policy' must be one of "
                             + ", ".join(account_store.AUTO_APPROVE_POLICIES)
                             + ", default")
        with self._lock:
            runtime = self.runtimes.get(account_id)
            if runtime is None:
                raise BadRequest(f"unknown account '{account_id}'")
            default = self.auto_approve_default()
            if not self.demo:
                try:
                    account_store.set_auto_approve(
                        cli.CONFIG_DIR, account_id,
                        None if inherit else policy)
                except account_store.AccountError as e:
                    raise BadRequest(str(e)) from None
            if inherit:
                runtime.backend.set_auto_approve(
                    default, source="global_default", own=None,
                    default=default)
            else:
                runtime.backend.set_auto_approve(
                    policy, source="account", own=policy, default=default)
            # Apply to cards already waiting, on the account's own queue.
            runtime.enqueue("approvals", {})
            return {"accounts": self.account_rows(),
                    "active_account_id": self.active_id,
                    "auto_approve_default": default}

    def error_of(self, e):
        return getattr(e, "error_dict", None) or {
            "kind": "bad_request" if isinstance(e, BadRequest) else "internal",
            "message": str(e)}

    def next_wake(self):
        return self.clock() + 1

    def tick(self):
        pass  # each runtime thread ticks its own backend

    def close(self):
        with self._login_lock:
            for entry in self._login_waits.values():
                entry["cancel"].set()
        with self._lock:
            runtimes = list(self.runtimes.values())
        threads = [threading.Thread(target=r.close, daemon=True)
                   for r in runtimes]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=3)


def handle(backend, writer, raw):
    """Answer one request line; False when the bridge should exit.

    Safe to run concurrently for many lines: dispatch returns this
    request's own after-events, and the Writer serializes protocol lines.
    Responses may therefore arrive out of order; the app matches by id.
    Ordering is preserved where it matters — requests for one account
    still serialize on that account's runtime queue.
    """
    try:
        req = json.loads(raw)
    except ValueError as e:
        writer.send({"id": None, "error": {"kind": "bad_request", "message": f"bad JSON: {e}"}})
        return True
    rid = req.get("id") if isinstance(req, dict) else None
    method = req.get("method") if isinstance(req, dict) else None
    try:
        if not isinstance(method, str):
            raise BadRequest("a request is an object with 'id' and 'method'")
        result, after = backend.dispatch_with_after(method, req.get("params") or {})
    except BaseException as e:
        # SystemExit included: CLI helpers shared with the bridge call
        # sys.exit, and one request doing so must answer with an error,
        # not silently kill its thread (or, on the main thread, us).
        if isinstance(e, KeyboardInterrupt):
            raise
        if not isinstance(e, (BadRequest, AuthError, GatewayError)):
            log_exception(f"request {method} failed", e)
        try:
            error = backend.error_of(e)
        except BaseException:
            error = {"kind": "internal",
                     "message": f"{type(e).__name__}: {e}"}
        writer.send({"id": rid, "error": error})
        return True
    if not writer.send({"id": rid, "result": result}):
        # Unserializable result (or broken pipe): still answer this id
        # with a plain error so the app is not left waiting.
        writer.send({"id": rid, "error": {
            "kind": "internal",
            "message": f"{method} result could not be sent"}})
        return method != "shutdown"
    for name, data in after or []:
        writer.event(name, data)
    return method != "shutdown"


def serve(backend, fd, writer, grace=2.0):
    """Read requests from file descriptor fd until EOF or `shutdown`.

    Each request runs on its own thread. This matters: a dedicated-browser
    login can wait ten minutes and a usage hash discovery a minute, and
    neither may queue account_add/account_remove/ping (or another
    account's work) behind it — that queueing is what made adding an
    account take minutes and time out in the app. Per-account ordering
    still holds via each runtime's queue.
    """
    q = queue.Queue()
    stop = threading.Event()
    workers = set()
    workers_lock = threading.Lock()

    def reader():
        # os.read, not sys.stdin: a daemon thread blocked inside a buffered
        # reader aborts the interpreter at exit.
        buf = b""
        try:
            while True:
                chunk = os.read(fd, 65536)
                if not chunk:
                    break
                buf += chunk
                while b"\n" in buf:
                    line, buf = buf.split(b"\n", 1)
                    if line.strip():
                        q.put(line.decode("utf-8", "replace"))
            if buf.strip():
                q.put(buf.decode("utf-8", "replace"))
        except BaseException as e:
            if not isinstance(e, OSError):
                log_exception("bridge stdin reader failed", e)
        finally:
            q.put(None)

    def work(raw):
        try:
            if not handle(backend, writer, raw):
                stop.set()  # shutdown: its response is already written
        except BaseException as e:
            # handle() answers its own errors; this is the last net so a
            # request thread can never take serve down with it.
            log_exception("request worker failed", e)
        finally:
            with workers_lock:
                workers.discard(threading.current_thread())

    threading.Thread(target=reader, daemon=True,
                     name="muse-bridge-reader").start()
    try:
        while not stop.is_set():
            try:
                timeout = min(1.0, max(0.01,
                                       backend.next_wake() - backend.clock()))
            except BaseException as e:
                log_exception("next_wake failed", e)
                timeout = 1.0
            try:
                raw = q.get(timeout=timeout)
            except queue.Empty:
                raw = ""
            if raw is None:
                break
            if raw:
                t = threading.Thread(target=work, args=(raw,), daemon=True)
                with workers_lock:
                    workers.add(t)
                try:
                    t.start()
                except BaseException as e:
                    log_exception("starting request worker failed", e)
                    with workers_lock:
                        workers.discard(t)
                    work(raw)  # answer inline rather than dropping it
            try:
                backend.tick()
            except BaseException as e:
                log_exception("poll failed", e)
                try:
                    backend.emit("log", {"level": "error",
                                         "text": f"poll failed: {e}"})
                except BaseException:
                    pass
    finally:
        # Give in-flight requests a bounded chance to write their response,
        # then close regardless: a minutes-long login must not hang exit.
        deadline = time.monotonic() + grace
        while time.monotonic() < deadline:
            with workers_lock:
                pending = [t for t in workers if t.is_alive()]
            if not pending:
                break
            for t in pending:
                t.join(timeout=max(0.01, deadline - time.monotonic()))
        try:
            backend.close()
        except BaseException as e:
            log_exception("backend close failed", e)


def isolate_stdout():
    """Keep fd 1 for the protocol; send stray prints to stderr instead."""
    sys.stdout.flush()
    fd = os.dup(1)
    os.dup2(2, 1)
    sys.stdout = sys.stderr
    return os.fdopen(fd, "w", encoding="utf-8", newline="\n")


def make_backend(demo, emit):
    return Supervisor(emit, demo=demo)


def main(argv=None):
    ap = argparse.ArgumentParser(prog="python -m muse_cli.bridge",
                                 description="JSON-lines bridge for the muse-cli app")
    ap.add_argument("--demo", action="store_true", help="made-up data, no network")
    args = ap.parse_args(argv)
    demo = args.demo or os.environ.get("MUSE_CLI_DEMO") == "1"
    install_exception_hooks()
    writer = Writer(isolate_stdout())
    try:
        writer.event("ready", {**build_stamp(), "build": build_stamp(),
                               "demo": demo})
        serve(make_backend(demo, writer.event), sys.stdin.fileno(), writer)
    except (KeyboardInterrupt, BrokenPipeError):
        pass
    except BaseException as e:
        # Last resort: say why in tui.log (stderr) and to the app before
        # exiting, instead of a bare "bridge stopped" with no trace.
        log_exception("bridge main failed", e)
        writer.event("log", {"level": "error",
                             "text": f"bridge failed: {type(e).__name__}: {e}"})
    try:
        writer.fh.close()
    except OSError:
        pass


if __name__ == "__main__":
    main()

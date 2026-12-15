"""Export one conversation to a Markdown, JSON or HTML file.

The bridge and the CLI are thin adapters: they supply a page fetcher
(chat.history with before_seq pagination) and a file downloader
(gateway download_file), and this module does the rest — fetching the
whole history, mapping events to readable entries, redacting anything
credential-shaped, downloading attachments next to the export, and
writing the file atomically without ever overwriting an existing one.
"""
import html
import json
import mimetypes
import os
import re
import tempfile
import unicodedata
import urllib.parse
from datetime import datetime, timezone

FORMATS = ("md", "json", "html")
PAGE_SIZE = 200          # as far back as one chat.history call reaches
MAX_PAGES = 5000         # runaway guard; no-progress stops long before
MAX_ATTACHMENTS = 100
MAX_ATTACHMENT_BYTES = 50 * 1024 * 1024    # per file
MAX_ATTACHMENTS_BYTES = 200 * 1024 * 1024  # total
ENV_DIR = "MUSE_CLI_EXPORT_DIR"
REDACTED = "[redacted]"


class ExportError(ValueError):
    """Bad export parameters (format, name, directory)."""


# -- redaction ---------------------------------------------------------------
# Exports get shared, so anything credential-shaped in message text or
# metadata is scrubbed before rendering. Cookies/tokens themselves are
# never read here at all; this catches secrets pasted into the chat.
_REDACTIONS = [
    # PEM private key blocks
    (re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?-----END [A-Z ]*PRIVATE KEY-----",
                re.S), REDACTED),
    # Authorization: Bearer <token>
    (re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]{8,}"), "Bearer " + REDACTED),
    # GitHub tokens
    (re.compile(r"\bgh[pousr]_[A-Za-z0-9_]{20,}\b"), REDACTED),
    (re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}\b"), REDACTED),
    # OpenAI/Anthropic-style keys
    (re.compile(r"\bsk-[A-Za-z0-9][A-Za-z0-9_-]{15,}\b"), REDACTED),
    # Slack, Google, AWS keys
    (re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}\b"), REDACTED),
    (re.compile(r"\bAIza[0-9A-Za-z_-]{20,}\b"), REDACTED),
    (re.compile(r"\bAKIA[0-9A-Z]{16}\b"), REDACTED),
    # JWTs
    (re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\b"),
     REDACTED),
    # name=value / name: value credential pairs (cookies included)
    (re.compile(r"(?i)\b(hatch_sess|hatch_token|access_token|refresh_token|id_token|"
                r"auth_token|api[_-]?key|apikey|password|passwd|secret|token|cookie)"
                r"(\s*[:=]\s*)(\"[^\"]*\"|'[^']*'|[^\s,;\"']+)"),
     r"\1\2" + REDACTED),
    # sensitive URL query parameters
    (re.compile(r"(?i)([?&](?:token|api[_-]?key|access_token|signature|sig|key)=)"
                r"[^&\s\"']+"), r"\1" + REDACTED),
]


def redact(text):
    if not isinstance(text, str):
        return text
    for pattern, replacement in _REDACTIONS:
        text = pattern.sub(replacement, text)
    return text


def _redact_deep(value):
    if isinstance(value, str):
        return redact(value)
    if isinstance(value, list):
        return [_redact_deep(v) for v in value]
    if isinstance(value, dict):
        return {k: _redact_deep(v) for k, v in value.items()}
    return value


# -- fetching ----------------------------------------------------------------

def fetch_all_events(fetch_page, page_size=PAGE_SIZE, progress=None):
    """Every history event, oldest first.

    fetch_page(limit, before_seq) returns one page (any order). Pages
    walk backwards with before_seq until an empty page or a page that
    makes no progress (nothing new, or its oldest seq is not older
    than the cursor), so a server that ignores before_seq cannot loop
    us forever. Duplicates across pages are dropped by seq.
    """
    by_key = {}
    order = []
    before = None
    for _ in range(MAX_PAGES):
        page = fetch_page(page_size, before) or []
        if not page:
            break
        seqs = [e.get("seq") for e in page if isinstance(e, dict)
                and isinstance(e.get("seq"), int)]
        added = 0
        for ev in page:
            if not isinstance(ev, dict):
                continue
            seq = ev.get("seq")
            if isinstance(seq, int):
                key = ("seq", seq)
            elif ev.get("message_id"):
                key = ("id", ev.get("event_name"), ev.get("message_id"))
            else:
                key = ("obj", id(ev))
            if key in by_key:
                continue
            by_key[key] = ev
            order.append(ev)
            added += 1
        if progress:
            progress(len(order))
        if not seqs or not added:
            break
        oldest = min(seqs)
        if before is not None and oldest >= before:
            break
        before = oldest
    return sorted(order, key=lambda e: (not isinstance(e.get("seq"), int),
                                        e.get("seq") or 0))


# -- event mapping -----------------------------------------------------------
# Same shapes bridge.to_message / cli.event_resources read, kept local
# so this module stays a leaf both adapters can import.

_WIDGET_RE = re.compile(r"[ \t]*\[\[?hatch_widget:[^\]\s]+\]\]?")
_UPLOAD_RE = re.compile(r"[ \t]*\[(?:image|video|audio|file|document):[^\]\s]+ [^\]]+\]")
_SANDBOX_RE = re.compile(r"sandbox://[^\s)\]\"'>]+")


def _payload(ev):
    return ev.get("payload") if isinstance(ev.get("payload"), dict) else {}


def _plain(value):
    if not isinstance(value, str):
        return ""
    return value.replace("\u2068", "").replace("\u2069", "").strip()


def _iso(at_ms):
    if isinstance(at_ms, bool) or not isinstance(at_ms, (int, float)) or at_ms <= 0:
        return None
    try:
        dt = datetime.fromtimestamp(at_ms / 1000, timezone.utc)
    except (OverflowError, OSError, ValueError):
        return None
    return dt.isoformat().replace("+00:00", "Z")


def _attachment_name(path, label, mime):
    base = os.path.basename(
        urllib.parse.unquote(str(path).split("?", 1)[0]).rstrip("/"))
    name = _plain(label) or base
    if name in ("", ".", ".."):
        ext = mimetypes.guess_extension(mime or "") or ""
        name = "attachment" + ext
    elif not os.path.splitext(name)[1]:
        # A display label ("Book swap poster") with no extension:
        # borrow the real one so the saved file opens correctly.
        ext = os.path.splitext(base)[1] or mimetypes.guess_extension(mime or "") or ""
        name += ext
    return name


def _event_files(ev):
    """Downloadable files one event references, as attachment rows."""
    p = _payload(ev)
    found = {}

    def add(item, kind):
        if isinstance(item, str):
            item = {"path": item}
        if not isinstance(item, dict) or item.get("missing"):
            return
        path = item.get("path") or (item.get("variants") or {}).get("original")
        if not path or not isinstance(path, str):
            return
        if not (path.startswith("sandbox://") or "/media/raw/" in path):
            return
        row = found.setdefault(path, {"path": path})
        row.setdefault("kind", kind)
        for key in ("mime", "byte_len", "label"):
            if item.get(key) is not None:
                row.setdefault(key, item[key])

    data = p.get("data") if isinstance(p.get("data"), dict) else {}
    for key, val in data.items():
        if isinstance(val, list):
            for item in val:
                add(item, key.rstrip("s"))
        elif isinstance(val, dict) and val.get("path"):
            add(val, key)
    for src in (ev.get("resources"), p.get("resources")):
        for item in src or []:
            add(item, "resource")
    meta = p.get("metadata") if isinstance(p.get("metadata"), dict) else {}
    for a in meta.get("attachments") or []:
        if not isinstance(a, dict) or not a.get("path"):
            continue
        path = a["path"]
        if "://" not in path:
            path = "sandbox://" + path.lstrip("/")
        mime = a.get("mime_type") or ""
        add({"path": path, "mime": mime or None, "label": a.get("filename"),
             "byte_len": a.get("bytes_len")},
            mime.split("/")[0] if mime.split("/")[0] in ("image", "video", "audio")
            else "file")
    for text in (p.get("fallback_text"), data.get("fallback_text"),
                 p.get("display_text"), p.get("content")):
        if isinstance(text, str):
            for match in _SANDBOX_RE.findall(text):
                add(match, "link")
    rows = []
    for row in found.values():
        mime = row.get("mime") or None
        rows.append({
            "name": _attachment_name(row["path"], row.get("label"), mime),
            "mime": mime, "kind": row.get("kind") or "file",
            "byte_len": row.get("byte_len") if isinstance(row.get("byte_len"), int)
            else None,
            "source": row["path"], "local": None, "error": None,
        })
    return rows


def _choices(p):
    rows = []
    for w in p.get("widgets") or []:
        if not isinstance(w, dict) or w.get("kind") != "option":
            continue
        data = w.get("data") if isinstance(w.get("data"), dict) else {}
        opts = [o for o in data.get("options") or [] if isinstance(o, str) and o]
        if not opts:
            continue
        state = w.get("state") if isinstance(w.get("state"), dict) else {}
        picked = (state.get("data") or {}).get("selectedText") \
            if isinstance(state.get("data"), dict) else None
        rows.append({"options": opts,
                     "selected": picked if isinstance(picked, str) and picked else None})
    return rows


def _card_summary(ev):
    """Readable card/tool summary for a non-message event, or None.

    Only whitelisted display fields are read — never a raw payload
    dump, which could carry fields that were not meant to be shared.
    """
    p = _payload(ev)
    data = p.get("data") if isinstance(p.get("data"), dict) else {}
    inner = data.get("data") if isinstance(data.get("data"), dict) else {}
    shown = _plain(p.get("display_text")) or _plain(p.get("fallback_text"))
    head, _, rest = shown.partition("\n")
    title = (_plain(data.get("title")) or _plain(p.get("title"))
             or _plain(data.get("summary")) or _plain(p.get("summary"))
             or head.strip())
    subtitle = (_plain(data.get("subtitle")) or _plain(p.get("subtitle"))
                or _plain(data.get("summary")) or _plain(p.get("summary"))
                or _plain(p.get("description")) or rest.strip() or None)
    if subtitle == title:
        subtitle = None
    status = None
    for src in (data, inner, p):
        for key in ("display_state", "status", "state", "activity_state", "phase"):
            value = src.get(key)
            if isinstance(value, dict):
                value = value.get("display_state") or value.get("status") \
                    or value.get("state") or value.get("name")
            if isinstance(value, str) and value.strip():
                status = value.strip()
                break
        if status:
            break
    url = None
    for candidate in (data.get("url"), inner.get("url"), p.get("url")):
        if isinstance(candidate, str) and candidate.startswith(("http://", "https://")):
            url = candidate
            break
    if not title and not subtitle:
        return None
    kind = p.get("kind") if isinstance(p.get("kind"), str) and p.get("kind") \
        else ev.get("event_name")
    return {"id": p.get("id"), "kind": kind, "title": title or subtitle,
            "subtitle": subtitle if title else None, "status": status, "url": url}


def _stamp(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return value if 0 < value < float("inf") else None


def _effective_at_ms(ev, p, latest):
    """The stamp an entry sorts and displays by (bridge.to_message's rule).

    An assistant reply's seq/occurred_at_ms date from its turn start,
    but its text may finalize after later user follow-ups;
    display_text_updated_at_ms is when the text last changed, so
    assistant/widget entries use the newest stamp. A user message
    keeps occurred_at_ms, updated only as fallback.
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


def _seq_key(indexed):
    index, entry = indexed
    seq = entry.get("seq")
    valid = isinstance(seq, int) and not isinstance(seq, bool)
    return (not valid, seq if valid else 0, index)


def _sort_entries(entries):
    """Effective-time order (at_ms, then seq), as in the transcript.

    A stamp-less entry keeps its seq place: it inherits the stamp of
    the nearest earlier-seq stamped entry (or the first stamp when it
    leads) instead of jumping to the head.
    """
    indexed = list(enumerate(entries))
    by_seq = sorted(indexed, key=_seq_key)
    effective = {}
    last = None
    for index, entry in by_seq:
        at = _stamp(entry.get("at_ms"))
        if at is not None:
            last = at
        if last is not None:
            effective[index] = last
    first = next((at for _i, entry in by_seq
                  if (at := _stamp(entry.get("at_ms"))) is not None), 0)
    return [entry for index, entry in sorted(
        indexed,
        key=lambda indexed: (effective.get(indexed[0], first),
                             _seq_key(indexed)))]


def entries_from_events(events):
    """History events -> export entries (messages, cards, other events)."""
    entries = []
    for ev in events:
        name = ev.get("event_name")
        p = _payload(ev)
        at_ms = _effective_at_ms(ev, p, name != "message.user")
        base = {"seq": ev.get("seq") if isinstance(ev.get("seq"), int) else None,
                "id": p.get("message_id") or ev.get("message_id"),
                "timestamp": _iso(at_ms), "at_ms": at_ms}
        files = _event_files(ev)
        if name in ("message.user", "message.assistant"):
            text = p.get("display_text") or p.get("content") or ""
            if not isinstance(text, str):
                text = ""
            picks = _choices(p)
            if picks:
                text = _WIDGET_RE.sub("", text)
            if files:
                text = _UPLOAD_RE.sub("", text)
            text = text.strip()
            if not text and not files and not picks:
                continue
            entry = {**base,
                     "role": "assistant" if name == "message.assistant" else "user",
                     "text": text, "choices": picks, "attachments": files,
                     "card": None}
            status = p.get("status")
            if isinstance(status, str) and status and status != "completed":
                entry["status"] = status
            entries.append(entry)
        else:
            card = _card_summary(ev)
            if not card and not files:
                continue
            role = "assistant" if name == "delta.presentation" else "event"
            entries.append({**base, "role": role, "text": "", "choices": [],
                            "attachments": files, "card": card})
    # A card that changes (a browser task finishing) returns under its
    # old id; keep only its latest state by seq, like the transcript.
    last = {}
    for indexed in enumerate(entries):
        card = indexed[1].get("card")
        if card and card.get("id"):
            key = _seq_key(indexed)
            if card["id"] not in last or key >= last[card["id"]][0]:
                last[card["id"]] = (key, indexed[0])
    keep = {index for _key, index in last.values()}
    entries = [e for i, e in enumerate(entries)
               if not (e.get("card") and e["card"].get("id")) or i in keep]
    return _sort_entries(entries)


# -- naming ------------------------------------------------------------------

def resolve_format(name, fmt):
    if fmt is not None:
        if not isinstance(fmt, str) or fmt.lower() not in FORMATS:
            raise ExportError(f"'format' must be one of {', '.join(FORMATS)}")
        return fmt.lower()
    if isinstance(name, str):
        suffix = os.path.splitext(name.strip())[1].lower().lstrip(".")
        if suffix in FORMATS:
            return suffix
    return "md"


def _slug(text, fallback="chat", limit=60):
    text = unicodedata.normalize("NFC", redact(str(text or ""))).lower()
    slug = re.sub(r"[^\w]+", "-", text, flags=re.UNICODE).strip("-_")
    slug = slug[:limit].strip("-_")
    return slug or fallback


def sanitize_stem(name):
    """A user-chosen file name -> a safe stem (no dirs, no extension)."""
    raw = redact(str(name or "")).replace("\\", "/").rstrip("/")
    raw = raw.rsplit("/", 1)[-1]          # drop any path/traversal
    stem, dot, suffix = raw.rpartition(".")
    if dot and suffix.lower() in FORMATS + ("markdown",):
        raw = stem
    raw = unicodedata.normalize("NFC", raw)
    raw = re.sub(r"[^\w.\-]+", "-", raw, flags=re.UNICODE)
    raw = re.sub(r"-{2,}", "-", raw).strip("-._")
    return raw[:100].strip("-._")


def default_stem(chat_title, session_id, now):
    slug = "main" if session_id is None else _slug(chat_title)
    return f"muse-export-{now:%Y%m%d-%H%M}-{slug}"


def resolve_dir(directory=None):
    """Explicit dir > $MUSE_CLI_EXPORT_DIR > ~/Downloads > cwd."""
    chosen = directory or os.environ.get(ENV_DIR) or None
    if chosen:
        if not isinstance(chosen, str) or not chosen.strip():
            raise ExportError("'dir' must be a non-empty string")
        return os.path.abspath(os.path.expanduser(chosen.strip()))
    downloads = os.path.expanduser(os.path.join("~", "Downloads"))
    if os.path.isdir(downloads):
        return downloads
    return os.getcwd()


def _unique_stem(directory, stem, fmt):
    """First stem whose file (and attachment dir) do not exist yet."""
    candidate, n = stem, 1
    while os.path.exists(os.path.join(directory, f"{candidate}.{fmt}")) \
            or os.path.exists(os.path.join(directory, candidate)):
        n += 1
        candidate = f"{stem}-{n}"
    return candidate


def _write_unique(directory, stem, fmt, data):
    """Write data to <stem>.<fmt> atomically, never overwriting.

    Returns (path, stem actually used): if the name was taken between
    the check and the write, the next -2/-3 suffix is tried instead.
    """
    candidate = stem
    while True:
        final = os.path.join(directory, f"{candidate}.{fmt}")
        fd, tmp = tempfile.mkstemp(dir=directory, prefix=".muse-export-",
                                   suffix=".part")
        try:
            with os.fdopen(fd, "wb") as fh:
                fh.write(data)
                fh.flush()
                os.fsync(fh.fileno())
            try:
                os.link(tmp, final)   # atomic, fails if final exists
            except FileExistsError:
                candidate = _unique_stem(directory, stem, fmt)
                if candidate == os.path.basename(final)[:-len(fmt) - 1]:
                    candidate = f"{stem}-2"
                continue
            except OSError:
                # Filesystem without hard links: checked replace.
                if os.path.exists(final):
                    candidate = _unique_stem(directory, stem, fmt)
                    continue
                os.replace(tmp, final)
                tmp = None
            return final, candidate
        finally:
            if tmp and os.path.exists(tmp):
                os.remove(tmp)


# -- attachments -------------------------------------------------------------

def _safe_attachment_name(name):
    name = redact(str(name or "")).replace("\\", "/").rsplit("/", 1)[-1]
    name = re.sub(r'[\x00-\x1f<>:"|?*]+', "-", name).strip(" .")
    return name[:150].strip(" .") or "attachment"


def _download_attachments(entries, stem, directory, download, progress=None):
    """Download each unique attachment into <stem>/ beside the export.

    Failures land on the attachment row as `error` instead of failing
    the whole export. Returns how many files were saved.
    """
    unique = {}
    for entry in entries:
        for att in entry["attachments"]:
            unique.setdefault(att["source"], []).append(att)
    saved = 0
    total = 0
    used_names = set()
    subdir = os.path.join(directory, stem)
    for i, (source, rows) in enumerate(unique.items()):
        error = None
        local = None
        known = next((r["byte_len"] for r in rows if r["byte_len"]), None)
        if i >= MAX_ATTACHMENTS:
            error = f"skipped: export caps attachments at {MAX_ATTACHMENTS} files"
        elif known and known > MAX_ATTACHMENT_BYTES:
            error = f"skipped: {known} bytes is over the " \
                    f"{MAX_ATTACHMENT_BYTES // (1024 * 1024)} MB per-file cap"
        elif known and total + known > MAX_ATTACHMENTS_BYTES:
            error = "skipped: export attachment size cap reached"
        else:
            try:
                data = download({"path": source})
                if not isinstance(data, (bytes, bytearray)):
                    raise ValueError("download returned no bytes")
                if len(data) > MAX_ATTACHMENT_BYTES:
                    error = f"skipped: {len(data)} bytes is over the " \
                            f"{MAX_ATTACHMENT_BYTES // (1024 * 1024)} MB per-file cap"
                elif total + len(data) > MAX_ATTACHMENTS_BYTES:
                    error = "skipped: export attachment size cap reached"
                else:
                    os.makedirs(subdir, exist_ok=True)
                    filename = _safe_attachment_name(rows[0]["name"])
                    base, dot, suffix = filename.rpartition(".")
                    candidate, n = filename, 1
                    while candidate in used_names or \
                            os.path.exists(os.path.join(subdir, candidate)):
                        n += 1
                        candidate = f"{base}-{n}.{suffix}" if dot and base \
                            else f"{filename}-{n}"
                    used_names.add(candidate)
                    fd, tmp = tempfile.mkstemp(dir=subdir, prefix=".part-")
                    try:
                        with os.fdopen(fd, "wb") as fh:
                            fh.write(bytes(data))
                        os.replace(tmp, os.path.join(subdir, candidate))
                    finally:
                        if os.path.exists(tmp):
                            os.remove(tmp)
                    local = f"{stem}/{candidate}"
                    total += len(data)
                    saved += 1
            except Exception as e:  # one bad file must not fail the export
                error = redact(f"{type(e).__name__}: {e}")[:300]
        for row in rows:
            row["local"] = local
            row["error"] = error
        if progress:
            progress(i + 1)
    return saved


# -- rendering ---------------------------------------------------------------

def _role_label(entry):
    if entry.get("card"):
        return "Card"
    return {"user": "User", "assistant": "Assistant"}.get(entry["role"], "Event")


def _attachment_md(att):
    label = att["name"].replace("[", "\\[").replace("]", "\\]")
    bits = [b for b in (att.get("mime"),
                        f"{att['byte_len']} bytes" if att.get("byte_len") else None)
            if b]
    suffix = f" ({', '.join(bits)})" if bits else ""
    if att.get("local"):
        target = urllib.parse.quote(att["local"])
        return f"- [{label}]({target}){suffix}"
    line = f"- {label}{suffix} — source: `{att['source']}`"
    if att.get("error"):
        line += f" — download failed: {att['error']}"
    return line


def render_markdown(metadata, entries):
    title = (metadata.get("chat_title") or "main chat").replace("\n", " ")
    lines = [f"# {title}", ""]
    account = metadata.get("account_label") or metadata.get("account_id")
    if account:
        lines.append(f"- Account: {account}"
                     + (f" ({metadata['account_id']})"
                        if metadata.get("account_id")
                        and metadata["account_id"] != account else ""))
    lines.append(f"- Chat: {title}")
    lines.append(f"- Session: {metadata.get('session_id') or 'main'}")
    lines.append(f"- Exported: {metadata['exported_at']}")
    lines.append(f"- Messages: {len(entries)}")
    for entry in entries:
        lines += ["", "---", ""]
        heading = f"## {_role_label(entry)}"
        if entry.get("timestamp"):
            heading += f" — {entry['timestamp']}"
        lines.append(heading)
        if entry.get("status"):
            lines += ["", f"_Status: {entry['status']}_"]
        card = entry.get("card")
        if card:
            lines.append("")
            kind = f"**{card['kind']}** — " if card.get("kind") else ""
            lines.append(f"{kind}{card['title']}")
            if card.get("subtitle"):
                lines.append(card["subtitle"])
            if card.get("status"):
                lines.append(f"Status: {card['status']}")
            if card.get("url"):
                lines.append(card["url"])
        if entry.get("text"):
            lines += ["", entry["text"]]
        for pick in entry.get("choices") or []:
            lines += ["", "**Choices:**"]
            for option in pick["options"]:
                mark = "x" if option == pick.get("selected") else " "
                lines.append(f"- [{mark}] {option}")
        if entry.get("attachments"):
            lines += ["", "**Attachments:**"]
            lines += [_attachment_md(a) for a in entry["attachments"]]
    return "\n".join(lines) + "\n"


def render_json(metadata, entries):
    return json.dumps({"metadata": metadata, "messages": entries},
                      indent=2, ensure_ascii=False) + "\n"


def render_html(metadata, entries):
    esc = html.escape
    title = metadata.get("chat_title") or "main chat"
    parts = [
        "<!DOCTYPE html>",
        '<html lang="en"><head><meta charset="utf-8">',
        f"<title>{esc(title)}</title>",
        "<style>body{font-family:system-ui,sans-serif;max-width:46rem;"
        "margin:2rem auto;padding:0 1rem;line-height:1.5}"
        ".meta{color:#666}.msg{border-top:1px solid #ddd;padding:1rem 0}"
        ".role{font-weight:600}.time{color:#666;font-weight:400}"
        ".text{white-space:pre-wrap;word-wrap:break-word}"
        ".card{background:#f6f6f6;border-radius:.5rem;padding:.75rem 1rem}"
        "</style></head><body>",
        f"<h1>{esc(title)}</h1>",
        '<p class="meta">'
        + "<br>".join(esc(line) for line in (
            f"Account: {metadata.get('account_label') or metadata.get('account_id') or ''}",
            f"Session: {metadata.get('session_id') or 'main'}",
            f"Exported: {metadata['exported_at']}",
            f"Messages: {len(entries)}"))
        + "</p>",
    ]
    for entry in entries:
        parts.append('<div class="msg">')
        heading = esc(_role_label(entry))
        if entry.get("timestamp"):
            heading += f' <span class="time">{esc(entry["timestamp"])}</span>'
        parts.append(f'<p class="role">{heading}</p>')
        card = entry.get("card")
        if card:
            body = f"<strong>{esc(card.get('kind') or '')}</strong> {esc(card['title'])}"
            if card.get("subtitle"):
                body += f"<br>{esc(card['subtitle'])}"
            if card.get("status"):
                body += f"<br>Status: {esc(card['status'])}"
            if card.get("url"):
                body += f'<br><a href="{esc(card["url"], quote=True)}">' \
                        f"{esc(card['url'])}</a>"
            parts.append(f'<div class="card">{body}</div>')
        if entry.get("text"):
            parts.append(f'<div class="text">{esc(entry["text"])}</div>')
        for pick in entry.get("choices") or []:
            items = "".join(
                f"<li>{'[x] ' if o == pick.get('selected') else ''}{esc(o)}</li>"
                for o in pick["options"])
            parts.append(f"<p>Choices:</p><ul>{items}</ul>")
        if entry.get("attachments"):
            items = []
            for att in entry["attachments"]:
                label = esc(att["name"])
                if att.get("local"):
                    href = esc(urllib.parse.quote(att["local"]), quote=True)
                    label = f'<a href="{href}">{label}</a>'
                else:
                    label += f" — source: {esc(att['source'])}"
                    if att.get("error"):
                        label += f" — download failed: {esc(att['error'])}"
                if att.get("mime"):
                    label += f" ({esc(att['mime'])})"
                items.append(f"<li>{label}</li>")
            parts.append("<p>Attachments:</p><ul>" + "".join(items) + "</ul>")
        parts.append("</div>")
    parts.append("</body></html>")
    return "\n".join(parts) + "\n"


_RENDERERS = {"md": render_markdown, "json": render_json, "html": render_html}


# -- the export itself -------------------------------------------------------

def write_export(fetch_page, account_id=None, account_label=None,
                 chat_title=None, session_id=None, name=None, fmt=None,
                 directory=None, attachments=True, download=None,
                 progress=None, now=None):
    """Fetch the whole chat and write it out; return the result row.

    progress(stage, count) is called as pages arrive ("fetch") and as
    attachments download ("attachments"). The result is the bridge
    contract: {path, dir, format, messages, attachments, bytes}.
    """
    fmt = resolve_format(name, fmt)
    now = now or datetime.now().astimezone()
    events = fetch_all_events(
        fetch_page,
        progress=(lambda n: progress("fetch", n)) if progress else None)
    entries = entries_from_events(events)
    directory = resolve_dir(directory)
    os.makedirs(directory, exist_ok=True)
    stem = sanitize_stem(name) if name else ""
    if not stem:
        stem = default_stem(chat_title, session_id, now)
    stem = _unique_stem(directory, stem, fmt)
    saved = 0
    if attachments and download is not None:
        saved = _download_attachments(
            entries, stem, directory, download,
            progress=(lambda n: progress("attachments", n)) if progress else None)
    metadata = {
        "account_id": account_id,
        "account_label": account_label,
        "chat_title": chat_title or ("main chat" if session_id is None else None),
        "session_id": session_id,
        "exported_at": now.isoformat(timespec="seconds"),
        "format": fmt,
        "messages": len(entries),
        "attachments": saved,
    }
    # Scrub once, over everything that will be rendered. The local
    # attachment paths were already built from redacted names.
    metadata = _redact_deep(metadata)
    entries = _redact_deep(entries)
    content = _RENDERERS[fmt](metadata, entries)
    data = content.encode("utf-8")
    path, stem = _write_unique(directory, stem, fmt, data)
    return {"path": path, "dir": directory, "format": fmt,
            "messages": len(entries), "attachments": saved,
            "bytes": len(data)}

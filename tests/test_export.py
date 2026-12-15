import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import datetime, timezone
from unittest.mock import patch

from muse_cli import bridge, cli, demo, export as chat_export

NOW = datetime(2026, 12, 14, 15, 30, tzinfo=timezone.utc)


def read(path):
    with open(path, encoding="utf-8") as fh:
        return fh.read()


def ev(seq, role="user", text=None, at=1700000000000, **payload):
    p = {"display_text": text if text is not None else f"message {seq}",
         "message_id": f"m{seq}", "role": role}
    if role == "assistant":
        p["status"] = "completed"
    p.update(payload)
    return {"event_name": f"message.{role}", "seq": seq,
            "message_id": f"m{seq}", "occurred_at_ms": at + seq * 1000,
            "resources": [], "payload": p}


def pager(events, calls=None):
    def fetch(limit, before_seq):
        if calls is not None:
            calls.append((limit, before_seq))
        page = [e for e in events if before_seq is None or e["seq"] < before_seq]
        return page[-limit:]
    return fetch


class FetchTest(unittest.TestCase):
    def test_pages_until_empty_and_sorts(self):
        events = [ev(i) for i in range(1, 451)]
        calls = []
        got = chat_export.fetch_all_events(pager(events, calls))
        self.assertEqual([e["seq"] for e in got], list(range(1, 451)))
        self.assertEqual(calls, [(200, None), (200, 251), (200, 51), (200, 1)])

    def test_dedupes_overlapping_pages(self):
        events = [ev(i) for i in range(1, 11)]

        def fetch(limit, before_seq):
            # Server overlaps by 3 each page.
            page = [e for e in events
                    if before_seq is None or e["seq"] < before_seq + 3]
            return page[-limit:]

        got = chat_export.fetch_all_events(fetch, page_size=4)
        self.assertEqual([e["seq"] for e in got], list(range(1, 11)))

    def test_stops_when_server_ignores_before_seq(self):
        events = [ev(i) for i in range(1, 11)]
        calls = []

        def fetch(limit, before_seq):
            calls.append(before_seq)
            return events[-limit:]

        got = chat_export.fetch_all_events(fetch, page_size=4)
        self.assertEqual([e["seq"] for e in got], [7, 8, 9, 10])
        self.assertEqual(len(calls), 2)  # second page made no progress

    def test_empty_history(self):
        self.assertEqual(chat_export.fetch_all_events(pager([])), [])


class OrderTest(unittest.TestCase):
    # Same effective-time rule as the transcript: a reply that
    # finalized after later user follow-ups exports after them.
    T15, T16, T17 = 1_700_000_000_000, 1_700_000_060_000, 1_700_000_120_000

    def late_reply_events(self):
        reply = ev(1, "assistant", "late reply", at=self.T15 - 1000)
        reply["display_text_updated_at_ms"] = self.T17
        users = []
        for seq in (2, 3):  # occurred 10:16 and 10:16+1s
            user = ev(seq, "user", f"follow {seq}", at=self.T16 - 2000)
            user["display_text_updated_at_ms"] = self.T17 + 60_000  # ignored
            users.append(user)
        return [reply] + users

    def test_reply_finalizing_after_followups_exports_after_them(self):
        entries = chat_export.entries_from_events(self.late_reply_events())
        self.assertEqual([e["seq"] for e in entries], [2, 3, 1])
        self.assertEqual([e["at_ms"] for e in entries],
                         [self.T16, self.T16 + 1000, self.T17])
        self.assertEqual(entries[-1]["timestamp"],
                         chat_export._iso(self.T17))
        # End to end: fetch returns seq order, the file is effective order.
        with tempfile.TemporaryDirectory() as directory:
            result = chat_export.write_export(
                pager(self.late_reply_events()), fmt="json",
                directory=directory, now=NOW, attachments=False)
            doc = json.loads(read(result["path"]))
        self.assertEqual([m["role"] for m in doc["messages"]],
                         ["user", "user", "assistant"])

    def test_missing_timestamp_keeps_its_seq_place(self):
        unstamped = ev(2, "assistant", "no stamp", at=-2000)  # occurred 0
        entries = chat_export.entries_from_events([
            ev(1, "user", "first", at=self.T16 - 1000), unstamped,
            ev(3, "user", "third", at=self.T16 - 2000)])
        self.assertEqual([e["seq"] for e in entries], [1, 2, 3])
        self.assertIsNone(entries[1]["at_ms"])
        self.assertIsNone(entries[1]["timestamp"])

    def test_widget_card_effective_stamp_and_latest_by_seq(self):
        def card(seq, title, at, updated=None):
            payload = {"kind": "browser_task", "id": "bt",
                       "display_text": title, "data": {"status": "completed"}}
            if updated is not None:
                payload["display_text_updated_at_ms"] = updated
            return {"event_name": "delta.presentation", "seq": seq,
                    "message_id": f"m{seq}", "occurred_at_ms": at,
                    "resources": [], "payload": payload}

        old = card(2, "Book", self.T15, updated=self.T17 + 120_000)
        self.assertEqual(chat_export.entries_from_events([old])[0]["at_ms"],
                         self.T17 + 120_000)
        # Latest by seq wins even though the dropped stamp is later.
        entries = chat_export.entries_from_events([
            card(4, "Book done", self.T17),
            ev(3, "user", "follow", at=self.T16 - 3000), old])
        self.assertEqual([e["seq"] for e in entries], [3, 4])
        self.assertEqual(entries[1]["card"]["title"], "Book done")
        self.assertEqual(entries[1]["at_ms"], self.T17)


class NamingTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()

    def write(self, **kw):
        kw.setdefault("directory", self.dir)
        kw.setdefault("now", NOW)
        return chat_export.write_export(pager([ev(1)]), **kw)

    def test_default_name_from_title(self):
        r = self.write(chat_title="Trip to Lisbon!", session_id="s1")
        self.assertEqual(os.path.basename(r["path"]),
                         "muse-export-20261214-1530-trip-to-lisbon.md")
        self.assertEqual(r["format"], "md")
        self.assertEqual(r["dir"], self.dir)
        self.assertEqual(r["messages"], 1)
        self.assertEqual(r["bytes"], os.path.getsize(r["path"]))

    def test_default_name_main_chat(self):
        r = self.write(session_id=None)
        self.assertTrue(os.path.basename(r["path"]).endswith("-main.md"))

    def test_custom_name_and_format_inferred_from_suffix(self):
        r = self.write(name="My Chat.json")
        self.assertEqual(os.path.basename(r["path"]), "My-Chat.json")
        self.assertEqual(r["format"], "json")
        json.loads(read(r["path"]))

    def test_explicit_format_replaces_suffix(self):
        r = self.write(name="notes.json", fmt="html")
        self.assertEqual(os.path.basename(r["path"]), "notes.html")
        self.assertEqual(r["format"], "html")

    def test_sanitize_traversal_and_strange_chars(self):
        r = self.write(name="../../etc/passwd<>|?*")
        self.assertEqual(os.path.dirname(r["path"]), self.dir)
        self.assertEqual(os.path.basename(r["path"]), "passwd.md")
        r = self.write(name="Báo cáo tuần 1")
        self.assertEqual(os.path.basename(r["path"]), "Báo-cáo-tuần-1.md")

    def test_never_overwrites(self):
        first = self.write(name="chat")
        second = self.write(name="chat")
        third = self.write(name="chat")
        self.assertEqual(os.path.basename(first["path"]), "chat.md")
        self.assertEqual(os.path.basename(second["path"]), "chat-2.md")
        self.assertEqual(os.path.basename(third["path"]), "chat-3.md")

    def test_bad_format(self):
        with self.assertRaises(chat_export.ExportError):
            self.write(fmt="pdf")
        with self.assertRaises(chat_export.ExportError):
            chat_export.resolve_format(None, "txt")

    def test_dir_created_and_env_and_downloads(self):
        nested = os.path.join(self.dir, "a", "b")
        r = self.write(directory=nested)
        self.assertTrue(os.path.isfile(r["path"]))
        with patch.dict(os.environ, {chat_export.ENV_DIR: self.dir}):
            self.assertEqual(chat_export.resolve_dir(), self.dir)
            self.assertEqual(chat_export.resolve_dir(nested), nested)
        with patch.dict(os.environ, {}, clear=True), \
                patch("os.path.expanduser", return_value=self.dir), \
                patch("os.path.isdir", return_value=True):
            self.assertEqual(chat_export.resolve_dir(), self.dir)


def rich_events():
    return [
        ev(1, "user", "hello, see [image:abc photo.png]",
           metadata={"attachments": [{
               "path": "uploads/photo.png", "mime_type": "image/png",
               "filename": "photo.png", "bytes_len": 4}]}),
        ev(2, "assistant", "here is the **report** [[hatch_widget:w1]]",
           widgets=[{"kind": "option", "widget_id": "w1",
                     "data": {"options": ["Yes", "No"]},
                     "state": {"data": {"selectedText": "Yes"}}}]),
        {"event_name": "delta.presentation", "seq": 3, "message_id": "m3",
         "occurred_at_ms": 1700000003000, "resources": [],
         "payload": {"kind": "browser_task", "id": "card1",
                     "display_text": "Compare hotels",
                     "data": {"status": "completed",
                              "current_site": {"domain": "example.com"}}}},
        {"event_name": "tool.finished", "seq": 4, "message_id": "m4",
         "occurred_at_ms": 1700000004000, "resources": [],
         "payload": {"kind": "shell", "title": "Ran tests",
                     "summary": "42 passed", "status": "completed"}},
        {"event_name": "chat.typing", "seq": 5, "occurred_at_ms": 1700000005000,
         "resources": [], "payload": {"status": "typing"}},
    ]


class RenderTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()

    def write(self, fmt, **kw):
        return chat_export.write_export(
            pager(rich_events()), account_id="work", account_label="Work",
            chat_title="Planning", session_id="s1", fmt=fmt,
            directory=self.dir, now=NOW, attachments=False, **kw)

    def test_markdown(self):
        r = self.write("md")
        text = read(r["path"])
        self.assertIn("# Planning", text)
        self.assertIn("- Account: Work (work)", text)
        self.assertIn("- Session: s1", text)
        self.assertIn("- Exported: 2026-12-14T15:30:00+00:00", text)
        self.assertIn("## User — 2023-11-14T22:13:21Z", text)
        self.assertIn("hello, see", text)
        self.assertNotIn("[image:abc", text)
        self.assertIn("photo.png", text)
        self.assertIn("image/png", text)
        self.assertIn("sandbox://uploads/photo.png", text)
        self.assertIn("## Assistant", text)
        self.assertIn("here is the **report**", text)
        self.assertNotIn("hatch_widget", text)
        self.assertIn("- [x] Yes", text)
        self.assertIn("- [ ] No", text)
        self.assertIn("Compare hotels", text)       # card summary
        self.assertIn("Ran tests", text)            # non-message event
        self.assertIn("42 passed", text)
        self.assertNotIn("typing", text)            # nothing readable: skipped
        self.assertEqual(r["messages"], 4)

    def test_json_structure(self):
        r = self.write("json")
        doc = json.loads(read(r["path"]))
        self.assertEqual(doc["metadata"]["account_id"], "work")
        self.assertEqual(doc["metadata"]["chat_title"], "Planning")
        self.assertEqual(doc["metadata"]["exported_at"],
                         "2026-12-14T15:30:00+00:00")
        self.assertEqual([m["role"] for m in doc["messages"]],
                         ["user", "assistant", "assistant", "event"])
        first = doc["messages"][0]
        self.assertEqual(first["timestamp"], "2023-11-14T22:13:21Z")
        self.assertEqual(first["attachments"][0]["name"], "photo.png")
        self.assertEqual(first["attachments"][0]["mime"], "image/png")
        self.assertEqual(first["attachments"][0]["source"],
                         "sandbox://uploads/photo.png")
        self.assertEqual(doc["messages"][1]["choices"][0]["selected"], "Yes")
        self.assertEqual(doc["messages"][2]["card"]["title"], "Compare hotels")
        self.assertEqual(doc["messages"][3]["card"]["kind"], "shell")

    def test_html_escapes(self):
        events = [ev(1, "user", "<script>alert(1)</script>")]
        r = chat_export.write_export(pager(events), chat_title="<b>x</b>",
                                     session_id="s1", fmt="html",
                                     directory=self.dir, now=NOW)
        text = read(r["path"])
        self.assertIn("<!DOCTYPE html>", text)
        self.assertNotIn("<script>alert", text)
        self.assertIn("&lt;script&gt;", text)
        self.assertIn("&lt;b&gt;x&lt;/b&gt;", text)


class RedactTest(unittest.TestCase):
    SECRETS = [
        "ghp_" + "a" * 36,
        "github_pat_" + "b" * 30,
        "sk-ant-" + "c" * 30,
        "sk-" + "d" * 30,
        "xoxb-1234567890-abcdef",
        "AIza" + "e" * 30,
        "AKIA" + "F" * 16,
    ]

    def test_redact_patterns(self):
        for secret in self.SECRETS:
            self.assertNotIn(secret, chat_export.redact(f"key is {secret} ok"))
        self.assertEqual(chat_export.redact("Authorization: Bearer abc.def-123456"),
                         "Authorization: Bearer [redacted]")
        self.assertNotIn("hunter2", chat_export.redact("password=hunter2"))
        self.assertNotIn("s3cr3tvalue",
                         chat_export.redact("hatch_sess=s3cr3tvalue; other=1"))
        self.assertNotIn("tokvalue123",
                         chat_export.redact("api_key: tokvalue123"))
        self.assertNotIn("abc123token",
                         chat_export.redact("https://x.test/?token=abc123token&y=1"))
        jwt = "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.signaturepart"
        self.assertNotIn(jwt, chat_export.redact(jwt))

    def test_secrets_scrubbed_from_export_and_filename(self):
        secret = "ghp_" + "a" * 36
        events = [ev(1, "user", f"my token {secret}")]
        with tempfile.TemporaryDirectory() as d:
            r = chat_export.write_export(
                pager(events), chat_title=f"chat {secret}", session_id="s1",
                directory=d, now=NOW)
            self.assertNotIn(secret, r["path"])
            self.assertNotIn(secret, read(r["path"]))


class AttachmentTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()

    def events(self):
        return [
            ev(1, "assistant", "files attached", data={"images": [
                {"path": "sandbox://workspace/cat.png", "mime": "image/png",
                 "byte_len": 3, "label": "cat.png"},
                {"path": "sandbox://workspace/broken.pdf",
                 "mime": "application/pdf", "label": "broken.pdf"},
            ]}),
            ev(2, "assistant", "same cat again", data={"images": [
                {"path": "sandbox://workspace/cat.png", "mime": "image/png",
                 "byte_len": 3, "label": "cat.png"}]}),
        ]

    def test_downloads_into_sibling_dir_and_references_locally(self):
        def download(ref):
            if "broken" in ref["path"]:
                raise RuntimeError("gone")
            return b"png"

        r = chat_export.write_export(
            pager(self.events()), chat_title="Cats", session_id="s1",
            name="cats", fmt="json", directory=self.dir, now=NOW,
            download=download)
        self.assertEqual(r["attachments"], 1)  # unique file, broken one noted
        saved = os.path.join(self.dir, "cats", "cat.png")
        self.assertEqual(open(saved, "rb").read(), b"png")
        doc = json.loads(read(r["path"]))
        atts = doc["messages"][0]["attachments"]
        self.assertEqual(atts[0]["local"], "cats/cat.png")
        self.assertIsNone(atts[0]["error"])
        self.assertIsNone(atts[1]["local"])
        self.assertIn("gone", atts[1]["error"])
        # The repeat reference points at the same local file.
        self.assertEqual(doc["messages"][1]["attachments"][0]["local"],
                         "cats/cat.png")

    def test_markdown_links_local_file(self):
        r = chat_export.write_export(
            pager(self.events()[:1]), chat_title="Cats", session_id="s1",
            name="cats", directory=self.dir, now=NOW,
            download=lambda ref: b"png")
        self.assertIn("[cat.png](cats/cat.png)", read(r["path"]))

    def test_attachments_can_be_disabled(self):
        def download(ref):
            raise AssertionError("must not download")

        r = chat_export.write_export(
            pager(self.events()), chat_title="Cats", session_id="s1",
            directory=self.dir, now=NOW, attachments=False, download=download)
        self.assertEqual(r["attachments"], 0)
        self.assertIn("sandbox://workspace/cat.png", read(r["path"]))

    def test_size_cap_notes_instead_of_failing(self):
        big = [ev(1, "assistant", "big", data={"files": [
            {"path": "sandbox://workspace/big.bin",
             "byte_len": chat_export.MAX_ATTACHMENT_BYTES + 1,
             "label": "big.bin"}]})]
        r = chat_export.write_export(
            pager(big), chat_title="Big", session_id="s1", fmt="json",
            directory=self.dir, now=NOW, download=lambda ref: b"x")
        self.assertEqual(r["attachments"], 0)
        doc = json.loads(read(r["path"]))
        self.assertIn("cap", doc["messages"][0]["attachments"][0]["error"])


class FakeGW:
    vm_id = "vm-1"

    def __init__(self, events, sessions=()):
        self.events = events
        self.sessions = list(sessions)
        self.calls = []

    def call_json(self, method, path_params=None, body=None, query=None, timeout=30):
        self.calls.append((method, body))
        if method == "chat.history":
            page = [e for e in self.events
                    if not (body or {}).get("before_seq")
                    or e["seq"] < body["before_seq"]]
            return {"chat_events": page[-body.get("limit", 20):]}
        if method == "sessions.list":
            return {"sessions": self.sessions}
        return {}

    def download_file(self, ref, timeout=300):
        return b"png"

    def close(self):
        pass


def make_backend(gw, events):
    b = bridge.Backend(lambda name, data: events.append((name, data)),
                       connect=lambda cfg: gw,
                       cfg={"node_id": "n1", "cookies_file": "x",
                            "account_id": "work", "account_label": "Work"},
                       account_id="work", account_label="Work")
    st = {"session_id": None, "title": "main chat"}
    b.load_state = lambda: dict(st)
    b.save_state = lambda s: st.update(s)
    return b


class BridgeExportTest(unittest.TestCase):
    def test_export_open_chat_with_progress_log(self):
        gw = FakeGW([ev(i) for i in range(1, 601)])
        emitted = []
        b = make_backend(gw, emitted)
        b.tracker.open(None, [])
        with tempfile.TemporaryDirectory() as d:
            result = b.dispatch("export_chat", {"dir": d})
            self.assertEqual(result["messages"], 600)
            self.assertEqual(result["format"], "md")
            self.assertTrue(os.path.isfile(result["path"]))
            self.assertIn("-main.md", result["path"])
        logs = [data["text"] for name, data in emitted if name == "log"]
        self.assertTrue(any("Exporting" in t for t in logs))
        self.assertTrue(any("600" in t or "400" in t for t in logs))

    def test_session_id_main_and_named_chat(self):
        gw = FakeGW([ev(1)], sessions=[{"session_id": "s9", "title": "Side"}])
        b = make_backend(gw, [])
        with tempfile.TemporaryDirectory() as d:
            main = b.dispatch("export_chat", {"dir": d, "session_id": "main",
                                              "name": "a.json"})
            side = b.dispatch("export_chat", {"dir": d, "session_id": "s9"})
            self.assertEqual(main["format"], "json")
            self.assertIn("side", os.path.basename(side["path"]))
            history = [body for method, body in gw.calls
                       if method == "chat.history"]
            self.assertNotIn("session_id", history[0])
            self.assertEqual(history[-1]["session_id"], "s9")

    def test_bad_params_are_bad_requests(self):
        b = make_backend(FakeGW([ev(1)]), [])
        for params in ({"format": "pdf"}, {"session_id": 3},
                       {"attachments": "yes"}, {"name": 5}):
            with self.assertRaises(bridge.BadRequest):
                b.dispatch("export_chat", params)

    def test_no_open_chat_and_no_session_id(self):
        b = make_backend(FakeGW([ev(1)]), [])
        with self.assertRaises(bridge.BadRequest):
            b.dispatch("export_chat", {})

    def test_demo_export_writes_real_file(self):
        emitted = []
        b = demo.DemoBackend(lambda n, d: emitted.append((n, d)), speed=100)
        b.tracker.open(None, [])
        with tempfile.TemporaryDirectory() as d:
            result = b.dispatch("export_chat", {"dir": d})
            self.assertGreater(result["messages"], 5)
            text = open(result["path"]).read()
            self.assertIn("Good morning", text)
            # The demo poster attachment is downloaded for real.
            self.assertEqual(result["attachments"], 1)
            stem = os.path.splitext(result["path"])[0]
            self.assertEqual(os.listdir(stem), ["Book swap poster.png"])
            self.assertIn("Book%20swap%20poster.png", text)


class CliExportTest(unittest.TestCase):
    def test_parse(self):
        args = cli.build_parser().parse_args(
            ["export", "--account", "work", "--chat", "s9", "--out", "x",
             "--format", "json", "--dir", "/tmp/out", "--no-attachments"])
        self.assertEqual(args.cmd, "export")
        self.assertEqual(args.export_account, "work")
        self.assertEqual(args.chat, "s9")
        self.assertEqual(args.out, "x")
        self.assertEqual(args.format, "json")
        self.assertEqual(args.dir, "/tmp/out")
        self.assertTrue(args.no_attachments)
        args = cli.build_parser().parse_args(["--account", "work", "export"])
        self.assertEqual(args.muse_account, "work")
        self.assertIsNone(args.chat)

    def test_cmd_export_prints_json_result(self):
        gw = FakeGW([ev(1), ev(2, "assistant", "hi there")],
                    sessions=[{"session_id": "s9", "title": "Side chat"}])
        cfg = {"account_id": "work", "account_label": "Work"}
        with tempfile.TemporaryDirectory() as d, \
                patch.object(cli, "load_config", return_value=cfg), \
                patch.object(cli, "connect", return_value=gw):
            args = cli.build_parser().parse_args(
                ["export", "--chat", "s9", "--dir", d, "--format", "json"])
            buf = io.StringIO()
            with redirect_stdout(buf):
                cli.cmd_export(args)
            result = json.loads(buf.getvalue())
            self.assertEqual(result["messages"], 2)
            self.assertEqual(result["format"], "json")
            self.assertIn("side-chat", os.path.basename(result["path"]))
            self.assertTrue(os.path.isfile(result["path"]))


if __name__ == "__main__":
    unittest.main()

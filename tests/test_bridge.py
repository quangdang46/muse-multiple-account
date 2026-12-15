import importlib.util
import io
import json
import os
import queue
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import MagicMock, patch

from muse_cli import bridge, demo, dictation, extras, gateway, media
from muse_cli.gateway import AuthError, GatewayError, TransientError, is_transient

NOT_FOUND = '{"ok":false,"error":{"code":"not_found","message":"session not found"}}'


def ev(seq, role="assistant", text="hi", status="completed", reply_to="", data=None,
       at=None, session_id=None):
    mid = f"{role}-msg-{seq}"
    payload = {"display_text": text, "content": text, "role": role, "message_id": mid,
               "reply_to_message_id": reply_to, "session_id": session_id or "main-uuid",
               "is_thread": bool(session_id)}
    if status:
        payload["status"] = status
    if data:
        payload["data"] = data
    e = {"event_name": f"message.{role}", "seq": seq, "message_id": mid, "role": role,
         "occurred_at_ms": 1794117896000 + seq if at is None else at,
         "display_text_updated_at_ms": 1794117899999, "reply_to_message_id": reply_to,
         "resources": [], "payload": payload}
    return e


def widget(seq, kind, text="", data=None, fallback=None, wid=None):
    mid = f"widget-msg-{seq}"
    payload = {"kind": kind, "id": wid or f"w{seq}", "role": "assistant", "message_id": mid,
               "display_text": text, "fallback_text": text if fallback is None else fallback,
               "data": data or {}, "state": {"data": {}, "version": 0}}
    return {"event_name": "delta.presentation", "seq": seq, "message_id": mid, "role": "assistant",
            "occurred_at_ms": 1794117896000 + seq, "reply_to_message_id": "", "resources": [],
            "payload": payload}


class Clock:
    def __init__(self, t=1000.0):
        self.t = t

    def __call__(self):
        return self.t


class FakeGW:
    vm_id = "vm-1"

    def __init__(self):
        self.events = []
        self.events_by_session = {}
        self.sessions = []
        self.fail = None
        self.calls = []
        self.opened = []
        self.approvals = {"pending_approvals": []}

    def call_json(self, method, path_params=None, body=None, query=None, timeout=30):
        self.calls.append((method, body))
        if self.fail:
            raise self.fail
        if method == "chat.history":
            evs = list(self.events_by_session.get(
                (body or {}).get("session_id"), self.events))
            if body.get("before_seq"):
                evs = [e for e in evs if e["seq"] < body["before_seq"]]
            return {"chat_events": evs[-body.get("limit", 20):]}
        if method == "sessions.list":
            return {"sessions": [dict(s) for s in self.sessions]}
        if method == "chat.unread_count":
            return {"unread_count": 2}
        if method == "identity":
            return {"name": "Muse"}
        if method == "egress.approvals":
            return self.approvals
        if method == "egress.approval.decide":
            return {"ok": True}
        return {}

    def _open(self, method, path_params=None, body=None, query=None):
        self.opened.append((method, body))
        return 3

    def close(self):
        pass


def make(gw=None, clock=None):
    events = []
    gw = gw or FakeGW()
    clock = clock or Clock()
    b = bridge.Backend(lambda name, data: events.append((name, data)), clock=clock,
                       connect=lambda cfg: gw, cfg={"node_id": "n1", "cookies_file": "x"})
    st = {"session_id": None, "title": "main chat"}
    b.load_state = lambda: dict(st)
    b.save_state = lambda s: st.update(s)
    return b, gw, clock, events


def names(events):
    return [n for n, _ in events]


class MessageMappingTest(unittest.TestCase):
    def test_final_reply_with_image(self):
        img = {"path": "sandbox://workspace/cat.png", "mime": "image/png", "byte_len": 123,
               "label": "cat", "variants": {"original": "https://x/media/raw/workspace/cat.png"}}
        m = bridge.to_message(ev(5, text="Here", data={"images": [img]}))
        # at_ms is the effective stamp: display_text_updated_at_ms
        # (…9999, when the text last changed), not occurred_at_ms (…6005).
        self.assertEqual(m, {"seq": 5, "id": "assistant-msg-5", "role": "assistant",
                             "text": "Here", "at_ms": 1794117899999, "final": True,
                             "push": False, "reply_to": None,
                             "files": [{"path": "sandbox://workspace/cat.png", "kind": "image",
                                        "mime": "image/png", "label": "cat", "byte_len": 123}],
                             "choices": [], "card": None, "widget": False})

    def test_option_widget_becomes_choices(self):
        e = ev(10, text="Which one?\n\n[hatch_widget:widget-abc]\n\nTell me.")
        e["payload"]["widgets"] = [
            {"kind": "option", "widget_id": "widget-abc", "data": {"options": ["Red", "Blue", 3]},
             "state": {"data": {}, "version": 0}},
            {"kind": "map", "widget_id": "widget-map", "data": {}}]
        m = bridge.to_message(e)
        self.assertEqual(m["text"], "Which one?\n\n\n\nTell me.")
        self.assertEqual(m["choices"], [{"id": "widget-abc", "options": ["Red", "Blue"], "selected": None}])
        e["payload"]["widgets"][0]["state"] = {"data": {"selectedText": "Blue"}, "version": 1}
        self.assertEqual(bridge.to_message(e)["choices"][0]["selected"], "Blue")
        e["payload"]["display_text"] = e["payload"]["content"] = "Pick one\n\n[[hatch_widget:widget-abc]]"
        self.assertEqual(bridge.to_message(e)["text"], "Pick one")

    def test_user_attachment_becomes_a_file(self):
        e = ev(11, role="user", status=None,
               text="[image:image/jpeg workspace/uploads/u1/shot.jpg] what is this?")
        e["payload"]["metadata"] = {"attachments": [
            {"path": "workspace/uploads/u1/shot.jpg", "mime_type": "image/jpeg",
             "filename": "image_0.jpg", "bytes_len": 2048}]}
        m = bridge.to_message(e)
        self.assertEqual(m["text"], "what is this?")
        self.assertEqual(m["files"], [{"path": "sandbox://workspace/uploads/u1/shot.jpg", "kind": "image",
                                       "mime": "image/jpeg", "label": "image_0.jpg", "byte_len": 2048}])
        e["payload"]["display_text"] = e["payload"]["content"] = "[image:image/jpeg workspace/uploads/u1/shot.jpg]"
        self.assertEqual(bridge.to_message(e)["text"], "")

    def test_draft_push_user_and_fallback_time(self):
        self.assertFalse(bridge.to_message(ev(6, status=None))["final"])
        self.assertTrue(bridge.to_message(ev(7, reply_to="assistant-msg-7"))["push"])
        user = bridge.to_message(ev(8, role="user", status=None, at=0))
        self.assertEqual((user["role"], user["final"], user["push"]), ("user", True, False))
        self.assertEqual(user["at_ms"], 1794117899999)

    def test_a_push_points_at_itself_but_is_not_a_quote(self):
        m = bridge.to_message(ev(7, reply_to="assistant-msg-7"))
        self.assertEqual((m["push"], m["reply_to"]), (True, None))

    def test_an_assistant_message_quoting_another_keeps_the_target(self):
        m = bridge.to_message(ev(17, reply_to="assistant-msg-3"))
        self.assertEqual((m["push"], m["reply_to"]), (False, "assistant-msg-3"))

    def test_skips_other_events_and_empty_messages(self):
        self.assertIsNone(bridge.to_message({"event_name": "agent.status", "seq": 1}))
        self.assertIsNone(bridge.to_message(ev(9, text="")))

    def test_presented_image_becomes_a_widget_message(self):
        img = {"path": "sandbox://workspace/imagine_media/sq.webp", "mime": "image/webp",
               "byte_len": 17394, "label": "blue square", "missing": False}
        m = bridge.to_message(widget(12, "image", text="blue square",
                                     data={"fallback_text": f"![blue square]({img['path']})", "images": [img]}))
        self.assertEqual(m, {"seq": 12, "id": "widget-msg-12", "role": "assistant", "text": "",
                             "at_ms": 1794117896012, "final": True, "push": False,
                             "files": [{"path": img["path"], "kind": "image", "mime": "image/webp",
                                        "label": "blue square", "byte_len": 17394}],
                             "choices": [], "card": None, "widget": True})

    def test_presented_file_keeps_its_details(self):
        f = {"path": "sandbox://workspace/seats.pdf", "mime": "application/pdf",
             "byte_len": 667438, "label": "Seat map PDF"}
        m = bridge.to_message(widget(13, "file", text="Seat map PDF",
                                     data={"fallback_text": f"[Seat map PDF]({f['path']})", "file": f}))
        self.assertEqual(m["files"], [{"path": f["path"], "kind": "file", "mime": "application/pdf",
                                       "label": "Seat map PDF", "byte_len": 667438}])

    def test_presented_links_and_tasks_become_cards(self):
        link = bridge.to_message(widget(14, "external_link", text="[Start the survey](https://e.com/s?a=1)",
                                        data={"url": "https://e.com/s?a=1"}))
        self.assertEqual(link["card"], {"id": "w14", "kind": "external_link", "title": "Start the survey",
                                        "subtitle": None, "url": "https://e.com/s?a=1", "status": None})
        conn = bridge.to_message(widget(15, "internal_link_action_card", text="",
                                        fallback="[Connect Google Calendar](https://agent.meta.ai/c/gc)",
                                        data={"title": "Google Calendar", "subtitle": "Connector",
                                              "data": {"url": "https://agent.meta.ai/c/gc"}}))["card"]
        self.assertEqual((conn["title"], conn["subtitle"], conn["url"]),
                         ("Google Calendar", "Connector", "https://agent.meta.ai/c/gc"))
        space = bridge.to_message(widget(16, "space_build_completed", text="\u2068Our trip\u2069 is ready",
                                         fallback="[Our trip](https://agent.meta.ai/space/our-trip)",
                                         data={"summary": "Our trip is ready \u2014 a scrapbook."}))["card"]
        self.assertEqual((space["title"], space["subtitle"], space["url"]),
                         ("Our trip is ready", "a scrapbook.", "https://agent.meta.ai/space/our-trip"))
        task = bridge.to_message(widget(17, "browser_task", text="Book a table",
                                        data={"title": "Browser", "status": "Completed",
                                              "display_state": "completed",
                                              "current_site": {"domain": "example.com"}}))["card"]
        self.assertEqual((task["title"], task["subtitle"], task["status"], task["url"]),
                         ("Book a table", "example.com", "completed", None))
        generic = bridge.to_message(widget(20, "browser_task", text="Task completed",
                                           data={"activity_title_source": "state", "display_state": "completed",
                                                 "current_site": {"domain": "e.com", "page_title": "Your trip"}}))
        self.assertEqual(generic["card"]["title"], "Your trip")
        bare = bridge.to_message(widget(21, "browser_task", text="Stopped",
                                        data={"activity_title_source": "state", "display_state": "stopped"}))
        self.assertEqual((bare["card"]["title"], bare["card"]["status"]), ("Browser task", "stopped"))
        note = bridge.to_message(widget(18, "html", text="Seat recheck\n\nChecks the map on Thursday.",
                                        data={"html": "<p>…</p>"}))["card"]
        self.assertEqual((note["title"], note["subtitle"]), ("Seat recheck", "Checks the map on Thursday."))
        self.assertIsNone(bridge.to_message(widget(19, "voice_options", text="", data={"options": []})))

    def test_repeated_widget_keeps_only_its_latest_version(self):
        first, third = ev(1), ev(3)
        for e in (first, third):  # no late update: effective stamp is occurred
            e["display_text_updated_at_ms"] = e["occurred_at_ms"]
        rows = bridge.to_messages([first, widget(2, "browser_task", text="Book", wid="bt"),
                                   third, widget(4, "browser_task", text="Book", wid="bt")])
        self.assertEqual([m["seq"] for m in rows], [1, 3, 4])

    def test_reply_finalizing_after_followups_sorts_after_them(self):
        # The screenshot bug: the reply's seq/occurred date from 10:15,
        # the user sent two follow-ups at 10:16, the reply only
        # finalized at 10:17 — it must not jump above the follow-ups.
        t15, t16, t17 = 1_700_000_000_000, 1_700_000_060_000, 1_700_000_120_000

        def events():
            reply = ev(1, text="late reply", at=t15)
            reply["display_text_updated_at_ms"] = None
            reply["payload"]["display_text_updated_at_ms"] = t17
            users = []
            for seq, at in ((2, t16), (3, t16 + 1000)):
                user = ev(seq, role="user", status=None, text=f"follow {seq}", at=at)
                user["display_text_updated_at_ms"] = t17 + 60_000  # ignored
                users.append(user)
            return [reply] + users

        reply, user2, user3 = events()
        self.assertEqual(bridge.to_message(reply)["at_ms"], t17)
        reply["display_text_updated_at_ms"] = t17 + 5000  # newest stamp wins
        self.assertEqual(bridge.to_message(reply)["at_ms"], t17 + 5000)
        self.assertEqual(bridge.to_message(user2)["at_ms"], t16)
        self.assertEqual(bridge.to_message(user3)["at_ms"], t16 + 1000)

        rows = bridge.to_messages(events())
        self.assertEqual([m["seq"] for m in rows], [2, 3, 1])
        self.assertEqual([m["role"] for m in rows],
                         ["user", "user", "assistant"])
        # Arrival order does not matter (history reload, shuffled page).
        shuffled = events()
        rows = bridge.to_messages([shuffled[2], shuffled[0], shuffled[1]])
        self.assertEqual([m["seq"] for m in rows], [2, 3, 1])
        # Open/history/cached-open all return the same order.
        b, gw, _clock, _events = make()
        gw.events = events()
        opened = b.dispatch("open", {"session_id": None})
        self.assertEqual([m["seq"] for m in opened["messages"]], [2, 3, 1])
        history = b.dispatch("history", {"limit": 10})
        self.assertEqual([m["seq"] for m in history["messages"]], [2, 3, 1])
        cached = b.dispatch("open", {"session_id": None, "cached": True})
        self.assertEqual([m["seq"] for m in cached["messages"]], [2, 3, 1])

    def test_missing_timestamp_keeps_its_seq_place(self):
        t15, t16, t17 = 1_700_000_000_000, 1_700_000_060_000, 1_700_000_120_000

        def unstamped(seq, role="assistant"):
            e = ev(seq, role=role, status=None if role == "user" else "completed",
                   at=0)
            e["display_text_updated_at_ms"] = 0
            return e

        self.assertIsNone(bridge.to_message(unstamped(9))["at_ms"])
        reply = ev(4, text="late", at=t15)
        reply["display_text_updated_at_ms"] = t17
        rows = bridge.to_messages([
            ev(1, role="user", status=None, at=t16), unstamped(2),
            ev(3, role="user", status=None, at=t16 + 1000), reply])
        # Not the head: the unstamped seq 2 stays between its neighbours.
        self.assertEqual([m["seq"] for m in rows], [1, 2, 3, 4])
        # Leading unstamped message: first stamp, seq breaks the tie.
        reply3 = ev(3, text="late", at=t15)
        reply3["display_text_updated_at_ms"] = t17
        rows = bridge.to_messages([
            unstamped(1, role="user"),
            ev(2, role="user", status=None, at=t16), reply3])
        self.assertEqual([m["seq"] for m in rows], [1, 2, 3])
        # No stamps at all: plain seq order, whatever the arrival order.
        rows = bridge.to_messages([unstamped(3), unstamped(1), unstamped(2)])
        self.assertEqual([m["seq"] for m in rows], [1, 2, 3])

    def test_widget_card_effective_stamp_and_latest_by_seq(self):
        t15, t16, t17, t19 = (1_700_000_000_000, 1_700_000_060_000,
                              1_700_000_120_000, 1_700_000_240_000)
        old = widget(2, "browser_task", text="Book", wid="bt")
        old["occurred_at_ms"] = t15
        old["payload"]["display_text_updated_at_ms"] = t19
        self.assertEqual(bridge.to_message(old)["at_ms"], t19)
        old["display_text_updated_at_ms"] = t17
        old["payload"]["display_text_updated_at_ms"] = t16
        self.assertEqual(bridge.to_message(old)["at_ms"], t17)
        # Dedupe is by seq even when the dropped version's stamp is
        # later: the seq-4 card wins and sorts by its own stamp.
        old["payload"]["display_text_updated_at_ms"] = t19
        user = ev(3, role="user", status=None, at=t16)
        new = widget(4, "browser_task", text="Book done", wid="bt")
        new["occurred_at_ms"] = t17
        rows = bridge.to_messages([new, user, old])
        self.assertEqual([m["seq"] for m in rows], [3, 4])
        self.assertEqual(rows[1]["card"]["title"], "Book done")
        self.assertEqual(rows[1]["at_ms"], t17)

    def test_sessions_main_first_then_pinned_then_recent(self):
        rows = [bridge.to_session(s) for s in [
            {"session_id": "a", "title": "old", "is_thread": True, "updated_at_ms": 1},
            {"session_id": "b", "title": "new", "is_thread": True, "updated_at_ms": 9},
            {"session_id": "p", "title": "pin", "is_thread": True, "pinned": True, "updated_at_ms": 2},
            {"session_id": "m", "title": "", "is_primary": True, "is_thread": False,
             "updated_at_ms": 0, "unread_count": 4},
        ]]
        out = bridge.sort_sessions(rows)
        self.assertEqual([r["title"] for r in out], ["main chat", "pin", "new", "old"])
        self.assertIsNone(out[0]["session_id"])
        self.assertEqual(out[0]["unread"], 4)


class FramingTest(unittest.TestCase):
    def run_lines(self, backend, lines):
        buf = io.StringIO()
        w = bridge.Writer(buf)
        for line in lines:
            bridge.handle(backend, w, line)
        return [json.loads(x) for x in buf.getvalue().splitlines()]

    def test_responses_match_ids_one_per_line(self):
        b, *_ = make()
        out = self.run_lines(b, ['{"id": 7, "method": "ping", "params": {}}',
                                 '{"id": "x", "method": "ping"}'])
        self.assertEqual([o["id"] for o in out], [7, "x"])
        self.assertTrue(all(o["result"]["pong"] for o in out))
        self.assertTrue(all(o["result"]["bridge_path"].endswith("bridge.py")
                            for o in out))

    def test_bad_requests(self):
        b, *_ = make()
        out = self.run_lines(b, ["not json", '{"id": 1, "method": "nope"}',
                                 '{"id": 2, "method": "ping", "params": [1]}',
                                 '{"id": 3, "method": "send", "params": {}}',
                                 '{"id": 4, "method": "session_op", "params": {"op": "zap"}}'])
        self.assertEqual([o["id"] for o in out], [None, 1, 2, 3, 4])
        self.assertTrue(all(o["error"]["kind"] == "bad_request" for o in out))

    def test_shutdown_stops(self):
        b, *_ = make()
        w = bridge.Writer(io.StringIO())
        self.assertFalse(bridge.handle(b, w, '{"id": 1, "method": "shutdown"}'))
        self.assertTrue(bridge.handle(b, w, '{"id": 2, "method": "ping"}'))

    def test_send_events_follow_its_response(self):
        b, gw, *_ = make()
        gw.events = [ev(1)]
        out = self.run_lines(b, ['{"id": 1, "method": "open", "params": {"session_id": null}}',
                                 '{"id": 2, "method": "send", "params": {"text": "hello"}}'])
        self.assertEqual(out[-2], {"id": 2, "result": {"sent": True, "baseline": 1}})
        self.assertEqual(out[-1]["event"], "thinking")
        self.assertEqual(gw.opened[0][0], "chat.stream")
        self.assertEqual(gw.opened[0][1]["items"], [{"type": "text", "text": "hello"}])
        self.assertNotIn("session_id", gw.opened[0][1])
        self.assertNotIn("in_reply_to", gw.opened[0][1])

    def test_send_quotes_a_message_natively(self):
        b, gw, *_ = make()
        gw.events = [ev(1)]
        self.run_lines(b, ['{"id": 1, "method": "open", "params": {"session_id": null}}',
                           '{"id": 2, "method": "send", "params": {"text": "hi", '
                           '"in_reply_to": "assistant-msg-1"}}'])
        self.assertEqual(gw.opened[0][1]["in_reply_to"], "assistant-msg-1")

    def test_reply_target_survives_the_history_mapping(self):
        e = ev(7, role="user", text="hi")
        e["reply_to_message_id"] = "assistant-msg-3"
        self.assertEqual(bridge.to_message(e)["reply_to"], "assistant-msg-3")


class ServeConcurrencyTest(unittest.TestCase):
    def test_slow_request_does_not_block_ping_or_shutdown(self):
        # A dedicated-browser login can wait ten minutes; ping/shutdown and
        # every other request must not queue behind it in serve().
        entered = threading.Event()

        class Stub:
            clock = time.monotonic
            emit = staticmethod(lambda name, data: None)

            def next_wake(self):
                return time.monotonic() + 1

            def tick(self):
                pass

            def close(self):
                pass

            def error_of(self, e):
                return {"kind": "internal", "message": str(e)}

            def dispatch_with_after(self, method, params):
                if method == "login":
                    entered.set()
                    time.sleep(5)
                    return {"ok": True}, []
                return {"pong": True} if method == "ping" else {}, []

        read_fd, write_fd = os.pipe()
        buf = io.StringIO()
        serve_thread = threading.Thread(
            target=bridge.serve,
            args=(Stub(), read_fd, bridge.Writer(buf)),
            kwargs={"grace": 0.2}, daemon=True)
        serve_thread.start()
        try:
            os.write(write_fd, b'{"id": 1, "method": "login", "params": {}}\n')
            self.assertTrue(entered.wait(2))
            start = time.monotonic()
            os.write(write_fd, b'{"id": 2, "method": "ping", "params": {}}\n')
            os.write(write_fd, b'{"id": 3, "method": "shutdown", "params": {}}\n')
            serve_thread.join(3)
            self.assertFalse(serve_thread.is_alive())
            self.assertLess(time.monotonic() - start, 2)
            out = [json.loads(x) for x in buf.getvalue().splitlines()]
            self.assertEqual([o["id"] for o in out], [2, 3])
        finally:
            os.close(write_fd)
            os.close(read_fd)


class BridgeRobustnessTest(unittest.TestCase):
    """No request/background failure may kill the bridge process."""

    def run_lines(self, backend, lines):
        buf = io.StringIO()
        w = bridge.Writer(buf)
        for line in lines:
            self.assertTrue(bridge.handle(backend, w, line))
        return [json.loads(x) for x in buf.getvalue().splitlines()]

    def supervisor(self, **kw):
        b, *_ = make()
        events = []
        sup = bridge.Supervisor(lambda n, d: events.append((n, d)),
                                backends=[b], active_id="default", **kw)
        self.addCleanup(sup.close)
        return sup, events

    def test_sync_chrome_exception_answers_error_then_ping(self):
        sup, _events = self.supervisor()
        with patch.object(bridge.cli, "sync_chrome_accounts",
                          side_effect=RuntimeError("keychain exploded")):
            out = self.run_lines(sup, [
                '{"id": 1, "method": "accounts_sync_chrome", "params": {}}',
                '{"id": 2, "method": "ping", "params": {}}'])
        self.assertEqual(out[0]["id"], 1)
        self.assertIn("keychain exploded", out[0]["error"]["message"])
        self.assertTrue(out[1]["result"]["pong"])

    def test_auto_sync_exception_does_not_kill_bridge(self):
        sup, events = self.supervisor(auto_import=True)
        with patch.object(bridge.cli, "sync_chrome_accounts",
                          side_effect=SystemExit(1)):
            sup.dispatch("connect", {"account_id": "default"})
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline and not any(
                    n == "log" for n, _d in events):
                time.sleep(0.02)
            self.assertTrue(any(n == "log" for n, _d in events))
            self.assertTrue(sup.dispatch("ping", {})["pong"])

    def test_image_preview_failure_answers_error_then_ping(self):
        b, gw, *_ = make()
        gw.download_file = lambda p: (_ for _ in ()).throw(
            RuntimeError("download died"))
        out = self.run_lines(b, [
            '{"id": 1, "method": "image_preview",'
            ' "params": {"path": "sandbox://workspace/cat.png"}}',
            '{"id": 2, "method": "ping", "params": {}}'])
        self.assertIn("download died", out[0]["error"]["message"])
        self.assertTrue(out[1]["result"]["pong"])
        gw.download_file = lambda p: "not bytes"
        out = self.run_lines(b, [
            '{"id": 3, "method": "image_preview",'
            ' "params": {"path": "sandbox://workspace/cat.png"}}'])
        self.assertEqual(out[0]["error"]["kind"], "bad_request")

    def test_request_thread_system_exit_answers_error_with_id(self):
        class Stub:
            clock = time.monotonic
            emit = staticmethod(lambda name, data: None)

            def next_wake(self):
                return time.monotonic() + 1

            def tick(self):
                raise RuntimeError("tick died")

            def close(self):
                raise RuntimeError("close died")

            def error_of(self, e):
                raise RuntimeError("error_of died")

            def dispatch_with_after(self, method, params):
                if method == "login":
                    raise SystemExit(1)  # CLI helper calling sys.exit
                return {"pong": True}, []

        read_fd, write_fd = os.pipe()
        buf = io.StringIO()
        serve_thread = threading.Thread(
            target=bridge.serve, args=(Stub(), read_fd, bridge.Writer(buf)),
            kwargs={"grace": 0.5}, daemon=True)
        serve_thread.start()
        try:
            os.write(write_fd, b'{"id": 1, "method": "login", "params": {}}\n')
            os.write(write_fd, b'{"id": 2, "method": "ping", "params": {}}\n')
            os.write(write_fd, b'{"id": 3, "method": "shutdown", "params": {}}\n')
            serve_thread.join(5)
            self.assertFalse(serve_thread.is_alive())
            out = {o["id"]: o for o in
                   (json.loads(x) for x in buf.getvalue().splitlines())}
            self.assertIn("SystemExit", out[1]["error"]["message"])
            self.assertTrue(out[2]["result"]["pong"])
            self.assertIn(3, out)
        finally:
            os.close(write_fd)
            os.close(read_fd)

    def test_writer_broken_pipe_never_raises(self):
        class Broken:
            def write(self, _s):
                raise BrokenPipeError("app gone")

            def flush(self):
                raise BrokenPipeError("app gone")

        w = bridge.Writer(Broken())
        self.assertFalse(w.send({"id": 1, "result": {}}))
        self.assertFalse(w.event("log", {"text": "x"}))
        b, *_ = make()
        self.assertTrue(bridge.handle(
            b, w, '{"id": 2, "method": "ping", "params": {}}'))


class ErrorKindTest(unittest.TestCase):
    def test_problem_detail_uses_server_reason(self):
        problem = {"type": "emailMailboxNotFound", "title": "Email Mailbox Not Found",
                   "detail": "The requested Muse VM does not have a mailbox.", "status": 404}
        message = json.dumps(problem)
        payload = json.dumps({"ok": False, "error": {"code": "email_upstream_rejected", "message": message}})
        self.assertEqual(bridge.server_reason(GatewayError(404, payload)),
                         ("emailMailboxNotFound", problem["detail"]))
        self.assertEqual(bridge.server_reason(GatewayError(502, payload)), ("email_upstream_rejected", message))

    def call(self, b, method, params=None):
        try:
            return {"result": b.dispatch(method, params or {})}
        except Exception as e:
            return {"error": b.error_of(e)}

    def test_auth_emits_auth_needed(self):
        b, gw, _, events = make()
        gw.fail = AuthError("expired")
        err = self.call(b, "sessions")["error"]
        self.assertEqual(err["kind"], "auth")
        self.assertEqual(events[-2], ("connection", {"state": "auth_needed", "detail": "expired"}))
        self.assertEqual(events[-1][0], "account_status")
        self.assertEqual(events[-1][1]["activity"], "auth")

    def test_auth_on_connect(self):
        def boom(cfg):
            raise AuthError("no cookies")
        b, *_ = make()
        b.connect_fn = boom
        self.assertEqual(self.call(b, "connect")["error"]["kind"], "auth")

    def test_not_found_gateway_timeout(self):
        b, gw, *_ = make()
        gw.fail = GatewayError(404, NOT_FOUND)
        err = self.call(b, "open", {"session_id": "gone"})["error"]
        self.assertEqual((err["kind"], err["status"]), ("not_found", 404))
        gw.fail = GatewayError(500, "boom")
        self.assertEqual(self.call(b, "feed")["error"]["kind"], "gateway")
        gw.fail = TimeoutError("slow")
        self.assertEqual(self.call(b, "goals")["error"]["kind"], "timeout")

    def test_gateway_error_uses_server_reason(self):
        b, gw, *_ = make()
        gw.fail = GatewayError(403, '{"ok":false,"error":{"code":"email_not_enabled",'
                                    '"message":"Muse mail is not enabled for this account"}}')
        err = self.call(b, "email")["error"]
        self.assertEqual(err, {"kind": "gateway", "status": 403, "code": "email_not_enabled",
                               "message": "Muse mail is not enabled for this account"})
        gw.fail = GatewayError(500, "boom")
        err = self.call(b, "feed")["error"]
        self.assertNotIn("code", err)
        self.assertIn("boom", err["message"])

    def test_internal_reconnects_once(self):
        b, gw, *_ = make()
        connects = []
        b.connect_fn = lambda cfg: connects.append(1) or gw
        gw.fail = OSError("connection reset")
        err = self.call(b, "ideas")["error"]
        self.assertEqual(err["kind"], "internal")
        self.assertEqual(len(connects), 2)

    def test_deleted_open_chat_resets_saved_chat(self):
        b, gw, *_ = make()
        b.save_state({"session_id": "gone", "title": "Old"})
        gw.fail = GatewayError(404, NOT_FOUND)
        self.call(b, "open", {"session_id": "gone"})
        self.assertIsNone(b.load_state()["session_id"])


class PollingTest(unittest.TestCase):
    def setUp(self):
        self.b, self.gw, self.clock, self.events = make()
        self.gw.events = [ev(1, role="user"), ev(2)]
        res = self.b.dispatch("connect", {})
        self.assertEqual(res["chat"], {"session_id": None, "title": "main chat"})
        res = self.b.dispatch("open", {"session_id": None})
        self.assertEqual([m["seq"] for m in res["messages"]], [1, 2])
        self.events.clear()

    def advance(self, seconds):
        self.clock.t += seconds
        self.b.tick()

    def messages(self):
        return [d["message"]["seq"] for n, d in self.events if n == "message"]

    def test_each_seq_once_and_not_already_opened(self):
        self.advance(8)
        self.assertEqual(self.messages(), [])
        self.gw.events += [ev(3, reply_to="assistant-msg-3", text="push")]
        self.advance(8)
        self.advance(8)
        self.assertEqual(self.messages(), [3])
        message = [d for n, d in self.events if n == "message"][0]
        self.assertTrue(message["message"]["push"])

    def test_main_chat_keeps_its_name(self):
        res = self.b.dispatch("open", {"session_id": None, "title": "About the weather"})
        self.assertEqual(res["chat"], {"session_id": None, "title": "main chat"})
        self.assertEqual(self.b.load_state()["title"], "main chat")

    def test_idle_poll_is_slow(self):
        polls = lambda: sum(1 for m, _ in self.gw.calls if m == "chat.history")
        before = polls()
        self.advance(2)
        self.assertEqual(polls(), before)
        self.advance(2)   # idle_poll: 4 s focused
        self.assertEqual(polls(), before + 1)

    def test_draft_then_final(self):
        self.gw.events.append(ev(3, status=None, text="Hel"))
        self.advance(4)   # idle cadence finds the draft
        self.gw.events[-1] = ev(3, status=None, text="Hello wor")
        self.advance(2)   # working cadence re-reads it
        self.gw.events[-1] = ev(3, text="Hello world")
        self.advance(2)
        self.assertEqual([n for n in names(self.events) if n != "unread"],
                         ["draft", "account_status", "draft", "message",
                          "account_status"])
        statuses = [d for n, d in self.events if n == "account_status"]
        self.assertEqual([d["activity"] for d in statuses],
                         ["working", "idle"])
        final = [d for n, d in self.events if n == "message"][0]
        self.assertEqual(final["message"]["text"], "Hello world")

    def test_widget_after_reply_is_a_message_not_a_reply(self):
        self.b.dispatch("send", {"text": "draw it"})
        self.gw.events += [ev(3, role="user", text="draw it"), ev(4, text="Here it is")]
        self.advance(1)
        self.gw.events.append(widget(5, "image", data={"images": [{"path": "sandbox://workspace/a.png"}]}))
        self.advance(1)
        msgs = [d["message"] for n, d in self.events if n == "message"]
        self.assertEqual([(m["seq"], m["widget"]) for m in msgs], [(3, False), (4, False), (5, True)])
        self.assertEqual(self.b.dispatch("files", {})["files"][0]["path"], "sandbox://workspace/a.png")

    def test_draft_seen_at_open_is_reported_when_done(self):
        self.gw.events = [ev(1), ev(2, status=None, text="half")]
        self.b.dispatch("open", {"session_id": None})
        self.events.clear()
        self.advance(8)
        self.assertEqual(self.events, [])
        self.gw.events[-1] = ev(2, text="half and whole")
        self.advance(8)
        self.assertEqual(self.messages(), [2])

    def test_send_polls_every_second_until_idle(self):
        self.b.dispatch("send", {"text": "hi"})
        self.gw.events.append(ev(3, role="user", status=None, text="hi"))
        self.advance(1)
        self.assertEqual(self.messages(), [3])
        self.gw.events.append(ev(4, status=None, text="Wri"))
        self.advance(1)
        self.gw.events[-1] = ev(4, text="Written")
        self.advance(1)
        self.assertEqual(self.messages(), [3, 4])
        self.advance(9)
        self.assertNotIn("idle", names(self.events))
        self.advance(1.01)
        self.assertEqual(self.events[-2], ("idle", {"session_id": None, "replied": True}))
        self.assertEqual(self.events[-1][0], "account_status")
        self.assertFalse(self.events[-1][1]["working"])
        polls = sum(1 for m, _ in self.gw.calls if m == "chat.history")
        self.advance(1)
        self.assertEqual(sum(1 for m, _ in self.gw.calls if m == "chat.history"), polls)

    def test_follow_up_extends_quiet(self):
        self.b.dispatch("send", {"text": "hi"})
        self.gw.events.append(ev(3))
        self.advance(1)
        self.advance(6)
        self.gw.events.append(ev(4, text="one more thing"))
        self.advance(1)
        self.advance(5)
        self.assertNotIn("idle", names(self.events))
        self.advance(5)
        self.assertIn("idle", names(self.events))

    def test_no_reply_goes_idle_after_wait(self):
        self.b.dispatch("send", {"text": "hi"})
        self.gw.events.append(ev(3, reply_to="assistant-msg-3"))
        for _ in range(299):
            self.clock.t += 1
            self.b.tick()
        self.assertNotIn("idle", names(self.events))
        self.advance(1)
        self.assertEqual(self.events[-2], ("idle", {"session_id": None, "replied": False}))
        self.assertEqual(self.events[-1][1]["activity"], "idle")

    def test_final_assistant_quote_finishes_a_send(self):
        self.b.dispatch("send", {"text": "hi"})
        self.gw.events.append(ev(3, reply_to="user-msg-1", text="reply with a quote"))
        # The target can appear only inside the payload.
        del self.gw.events[-1]["reply_to_message_id"]
        self.advance(1)
        message = next(d["message"] for n, d in self.events if n == "message")
        self.assertEqual((message["push"], message["reply_to"]), (False, "user-msg-1"))
        self.advance(10.01)
        self.assertEqual(self.events[-2], ("idle", {"session_id": None, "replied": True}))
        self.assertEqual(self.events[-1][1]["activity"], "idle")

    def test_unread_every_15s(self):
        for _ in range(4):
            self.advance(4)
        unread = [d for n, d in self.events if n == "unread"]
        self.assertEqual(unread, [{"unread_count": 2}])

    def test_three_failures_go_offline_then_reconnect(self):
        self.gw.fail = GatewayError(500, "boom")
        self.advance(4)
        self.advance(4)
        self.assertNotIn("connection", names(self.events))
        self.advance(4)
        self.assertEqual(self.events[-2][1]["state"], "offline")
        self.assertEqual(self.events[-1][1]["activity"], "offline")
        self.gw.fail = None
        self.advance(2)
        states = [d["state"] for n, d in self.events if n == "connection"]
        self.assertEqual(states, ["offline", "connecting", "online"])

    def test_reconnect_backs_off(self):
        self.b.failures = 2
        self.b.failed(OSError("down"))
        self.b.connect_fn = MagicMock(side_effect=OSError("still down"))
        self.advance(2)
        self.assertEqual(self.b.backoff, 4)
        self.advance(3)
        self.assertEqual(self.b.connect_fn.call_count, 1)
        self.advance(1)
        self.assertEqual(self.b.connect_fn.call_count, 2)

    def test_auth_failure_stops_polling(self):
        self.gw.fail = AuthError("expired")
        self.advance(8)
        self.assertEqual(self.events[-2][1]["state"], "auth_needed")
        self.assertEqual(self.events[-1][1]["activity"], "auth")
        calls = len(self.gw.calls)
        self.advance(60)
        self.assertEqual(len(self.gw.calls), calls)

    def test_deleted_chat_stops_tracking(self):
        self.gw.events = []
        self.b.dispatch("open", {"session_id": "s1", "title": "Side"})
        self.gw.fail = GatewayError(404, NOT_FOUND)
        self.advance(8)
        self.assertFalse(self.b.tracker.active)
        self.assertEqual(self.events[-1][0], "log")

    def test_history_page_and_files(self):
        self.gw.events = [ev(i) for i in range(1, 6)]
        self.gw.events[1]["payload"]["data"] = {"videos": [{"path": "sandbox://workspace/a.mp4"}]}
        page = self.b.dispatch("history", {"limit": 2, "before_seq": 4})
        self.assertEqual([m["seq"] for m in page["messages"]], [2, 3])
        self.gw.events[3]["payload"]["metadata"] = {"attachments": [
            {"path": "workspace/up/me.png", "mime_type": "image/png", "filename": "me.png", "bytes_len": 9}]}
        files = self.b.dispatch("files", {})["files"]
        # Newest first.
        self.assertEqual(files, [{"seq": 4, "message_id": "assistant-msg-4",
                                  "path": "sandbox://workspace/up/me.png", "kind": "image",
                                  "mime": "image/png", "label": "me.png", "byte_len": 9},
                                 {"seq": 2, "message_id": "assistant-msg-2",
                                  "path": "sandbox://workspace/a.mp4", "kind": "video",
                                  "mime": None, "label": None, "byte_len": None}])
        self.advance(8)
        # 3 came back in the page above, so only 4 and 5 are new.
        self.assertEqual(self.messages(), [4, 5])


class AccountStatusTest(unittest.TestCase):
    def statuses(self, events):
        return [d for n, d in events if n == "account_status"]

    def test_row_fields_and_connection_priority(self):
        b, gw, clock, events = make()
        row = b.account_row()
        self.assertEqual(
            {k: row[k] for k in ("working", "thinking", "working_since",
                                 "last_activity_at", "activity",
                                 "activity_label", "pending_approvals",
                                 "approvals", "unread")},
            {"working": False, "thinking": False, "working_since": None,
             "last_activity_at": None, "activity": "connecting",
             "activity_label": "connecting", "pending_approvals": 0,
             "approvals": 0, "unread": 0})
        b.dispatch("connect", {})
        row = b.account_row()
        self.assertEqual((row["activity"], row["activity_label"]),
                         ("idle", "idle"))
        self.assertIsNotNone(row["last_activity_at"])
        # A waiting approval does not outrank a lost connection/auth.
        b.publish_approvals([{"id": "a1", "expires_at_ms": None}])
        self.assertEqual(b.account_row()["activity"], "approval")
        b.set_state("offline", "down")
        self.assertEqual(b.account_row()["activity"], "offline")
        b.set_state("auth_needed", "expired")
        row = b.account_row()
        self.assertEqual((row["activity"], row["activity_label"],
                          row["pending_approvals"]),
                         ("auth", "sign-in needed", 1))
        self.assertEqual([d["activity"] for d in self.statuses(events)],
                         ["connecting", "idle", "approval", "offline",
                          "auth"])

    def test_external_draft_is_working_until_final(self):
        with patch("muse_cli.bridge.time.time", return_value=1_800_000_000.0):
            b, gw, clock, events = make()
            started = 1_800_000_000_000 - 120_000
            gw.events = [ev(1, role="user", at=started - 1000),
                         ev(2, status=None, text="half", at=started)]
            b.dispatch("connect", {})
            b.dispatch("open", {"session_id": None})
            row = b.account_row()
            self.assertTrue(row["working"])
            self.assertTrue(row["thinking"])
            # The turn began at the unanswered user message, before the draft.
            self.assertEqual(row["working_since"], started - 1000)
            self.assertEqual(row["activity"], "working")
            self.assertEqual(row["last_activity_at"], 1_800_000_000_000)
            events.clear()
            # Polling the same draft neither re-emits draft nor status.
            clock.t += 2   # working cadence
            b.tick()
            self.assertEqual(events, [])
            gw.events[-1] = ev(2, text="done", at=started + 1000)
            clock.t += 2
            b.tick()
            self.assertEqual(names(events), ["message", "account_status"])
            self.assertFalse(events[-1][1]["working"])
            self.assertIsNone(events[-1][1]["working_since"])
            self.assertEqual(b.account_row()["activity"], "idle")

    def test_send_working_since_and_idle_transition(self):
        with patch("muse_cli.bridge.time.time", return_value=1_800_000_000.0):
            b, gw, clock, events = make()
            gw.events = [ev(1, at=1_799_999_000_000)]
            b.dispatch("connect", {})
            b.dispatch("open", {"session_id": None})
            events.clear()
            b.dispatch("send", {"text": "hi"})
            row = b.account_row()
            self.assertTrue(row["working"])
            self.assertEqual(row["working_since"], 1_800_000_000_000)
            self.assertEqual([d["activity"] for d in self.statuses(events)],
                             ["working"])
            gw.events.append(ev(2, text="reply", at=1_800_000_000_000))
            clock.t += 1
            b.tick()
            # Final reply alone does not end a send; idle (quiet) does.
            self.assertTrue(b.account_row()["working"])
            clock.t += 10.01
            b.tick()
            self.assertEqual(names(events)[-2:], ["idle", "account_status"])
            self.assertFalse(b.account_row()["working"])

    def test_approval_outranks_working_and_publish_dedupes(self):
        b, gw, clock, events = make()
        gw.events = [ev(1, status=None, text="half", at=int(time.time() * 1000))]
        b.dispatch("connect", {})
        b.dispatch("open", {"session_id": None})
        events.clear()
        rows = [{"id": "a1", "expires_at_ms": None}]
        b.publish_approvals(rows)
        b.publish_approvals(list(rows))
        self.assertEqual(names(events), ["approvals", "account_status"])
        row = b.account_row()
        self.assertTrue(row["working"])
        self.assertEqual((row["activity"], row["activity_label"],
                          row["pending_approvals"], row["approvals"]),
                         ("approval", "waiting approval", 1, 1))
        b.publish_approvals([])
        self.assertEqual(b.account_row()["activity"], "working")

    def test_browser_and_tool_cards_only_when_shown(self):
        b, gw, clock, events = make()
        b.dispatch("connect", {})
        b.dispatch("open", {"session_id": None})
        events.clear()
        gw.events.append(widget(
            3, "browser_task", text="Book a table",
            data={"display_state": "running",
                  "current_site": {"domain": "example.com"}}))
        clock.t += 8
        b.tick()
        row = b.account_row()
        self.assertTrue(row["working"])
        self.assertEqual((row["activity"], row["activity_label"]),
                         ("browser", "browser task"))
        gw.events.append(widget(
            4, "browser_task", text="Book a table", wid="w3",
            data={"display_state": "completed",
                  "current_site": {"domain": "example.com"}}))
        clock.t += 8
        b.tick()
        self.assertEqual(b.account_row()["activity"], "idle")
        self.assertFalse(b.account_row()["working"])
        gw.events.append(widget(
            5, "tool_call", text="Running tool: search",
            data={"status": "running"}))
        clock.t += 8
        b.tick()
        row = b.account_row()
        self.assertEqual((row["activity"], row["activity_label"]),
                         ("tool", "running tool"))
        # A finished/unknown card is not evidence of work.
        gw.events.append(widget(6, "external_link", text="[Docs](https://e.com)",
                                data={"url": "https://e.com"}))
        clock.t += 8
        b.tick()
        self.assertEqual(b.account_row()["activity"], "idle")

    def test_older_history_draft_is_not_current_work(self):
        b, gw, clock, events = make()
        gw.events = [ev(1), ev(2, status=None, text="old draft"), ev(3),
                     ev(4), ev(5)]
        b.dispatch("connect", {})
        b.dispatch("open", {"session_id": None, "limit": 2})
        self.assertEqual(b.account_row()["activity"], "idle")
        b.dispatch("history", {"limit": 2, "before_seq": 4})
        self.assertFalse(b.account_row()["working"])
        self.assertEqual(b.account_row()["activity"], "idle")

    def test_statusless_card_only_names_latest_work(self):
        b, gw, clock, events = make()
        gw.events = [ev(1), widget(2, "browser_task", text="Book a table",
                                   data={"current_site": {"domain": "e.com"}})]
        b.dispatch("connect", {})
        b.dispatch("open", {"session_id": None})
        # No status: not evidence of work on its own.
        self.assertEqual(b.account_row()["activity"], "idle")
        b.dispatch("send", {"text": "hi"})
        self.assertEqual(b.account_row()["activity"], "browser")
        gw.events.append(ev(3, role="user", text="hi"))
        clock.t += 1
        b.tick()
        # A newer message supersedes the old card.
        self.assertEqual(b.account_row()["activity"], "working")

    def test_unread_status_event_dedupes(self):
        b, gw, clock, events = make()
        b.dispatch("connect", {})
        events.clear()
        b.poll_unread()
        b.poll_unread()
        self.assertEqual(names(events),
                         ["unread", "account_status", "unread"])
        self.assertEqual(events[1][1]["unread"], 2)
        self.assertEqual(b.account_row()["unread"], 2)

    def test_empty_draft_from_background_poll_is_working(self):
        # The agent is thinking/running a tool before any text: the
        # status-less assistant event has no text, maps to no message,
        # and used to be dropped by Tracker.update entirely.
        b, gw, clock, events = make()
        b.background = True
        gw.events = [ev(1, role="user"), ev(2, text="done")]
        b.dispatch("connect", {})
        b.dispatch("open", {"session_id": None})
        events.clear()
        gw.events.append(ev(3, status=None, text=""))
        clock.t += 8   # background idle poll (4 s focused, doubled)
        b.tick()
        self.assertTrue(b.account_row()["working"])
        self.assertEqual([d["working"] for d in self.statuses(events)], [True])
        self.assertNotIn("draft", names(events))   # nothing to draw yet
        events.clear()
        gw.events[-1] = ev(3, text="answer")
        clock.t += 2   # working cadence, background or not
        b.tick()
        self.assertFalse(b.account_row()["working"])
        self.assertEqual(b.account_row()["activity"], "idle")
        self.assertEqual(self.statuses(events)[0]["working"], False)

    def test_unanswered_user_message_is_working_until_final(self):
        # A turn started elsewhere (web/phone/MCP): no draft yet, just a
        # user message with no final reply. That alone is working, and
        # it bridges silent tool/subagent stretches between messages.
        now = 1_800_000_000.0
        with patch("muse_cli.bridge.time.time", return_value=now):
            b, gw, clock, events = make()
            gw.events = [ev(1, role="user", at=int(now * 1000) - 60_000),
                         ev(2, text="done", at=int(now * 1000) - 59_000)]
            b.dispatch("connect", {})
            b.dispatch("open", {"session_id": None})
            self.assertFalse(b.account_row()["working"])
            events.clear()
            gw.events.append(ev(3, role="user", text="do the long thing",
                                at=int(now * 1000) - 5_000))
            clock.t += 4   # idle cadence finds the external turn
            b.tick()
            row = b.account_row()
            self.assertTrue(row["working"])
            self.assertEqual(row["working_since"], int(now * 1000) - 5_000)
            self.assertEqual([d["working"] for d in self.statuses(events)],
                             [True])
            gw.events.append(ev(4, text="finished", at=int(now * 1000)))
            clock.t += 2   # working cadence sees the final reply
            b.tick()
            self.assertFalse(b.account_row()["working"])
            self.assertEqual([d["working"] for d in self.statuses(events)],
                             [True, False])
        # A chat already abandoned mid-turn at open does not spin.
        with patch("muse_cli.bridge.time.time", return_value=now):
            b, gw, clock, events = make()
            gw.events = [ev(1, role="user",
                            at=int(now * 1000) - 3 * 3600_000)]
            b.dispatch("connect", {})
            b.dispatch("open", {"session_id": None})
            self.assertFalse(b.account_row()["working"])

    def test_work_in_other_session_found_by_sessions_probe(self):
        # Work runs in a side chat while the tracker polls main: only
        # sessions.list (updated_at/snippet change) can reveal it.
        now = 1_800_000_000.0
        now_ms = int(now * 1000)
        with patch("muse_cli.bridge.time.time", return_value=now):
            b, gw, clock, events = make()
            b.background = True
            gw.events = [ev(1, role="user", at=now_ms - 3600_000),
                         ev(2, text="done", at=now_ms - 3599_000)]
            gw.events_by_session["side"] = [
                ev(1, role="user", text="old", at=now_ms - 7200_000,
                   session_id="side"),
                ev(2, text="old answer", at=now_ms - 7199_000,
                   session_id="side")]
            gw.sessions = [
                {"session_id": "main-uuid", "is_primary": True,
                 "updated_at_ms": now_ms - 3599_000, "snippet": "done",
                 "status": "active", "unread_count": 0},
                {"session_id": "side", "is_thread": True,
                 "updated_at_ms": now_ms - 7199_000, "snippet": "old answer",
                 "status": "active", "unread_count": 0}]
            b.dispatch("connect", {})
            b.dispatch("open", {"session_id": None})
            events.clear()
            b.poll_sessions()
            self.assertFalse(b.account_row()["working"])
            # status "active" alone never counts; nothing probed yet.
            probes = [body for m, body in gw.calls
                      if m == "chat.history" and (body or {}).get("session_id")]
            self.assertEqual(probes, [])
            # A turn starts in the side chat from elsewhere: user message
            # plus an empty draft, sessions row moves.
            gw.events_by_session["side"] += [
                ev(3, role="user", text="research this", at=now_ms - 30_000,
                   session_id="side"),
                ev(4, status=None, text="", at=now_ms - 20_000,
                   session_id="side")]
            gw.sessions[1].update(updated_at_ms=now_ms - 20_000,
                                  snippet="research this")
            b.poll_sessions()
            row = b.account_row()
            self.assertTrue(row["working"])
            self.assertEqual(row["working_since"], now_ms - 30_000)
            self.assertEqual([d["working"] for d in self.statuses(events)],
                             [True])
            probes = [body for m, body in gw.calls
                      if m == "chat.history" and (body or {}).get("session_id")]
            self.assertEqual([p["session_id"] for p in probes], ["side"])
            # Final reply lands there; the fingerprint moves again.
            gw.events_by_session["side"][-1] = ev(
                4, text="researched", at=now_ms, session_id="side")
            gw.sessions[1].update(updated_at_ms=now_ms, snippet="researched")
            b.poll_sessions()
            self.assertFalse(b.account_row()["working"])
            self.assertEqual([d["working"] for d in self.statuses(events)],
                             [True, False])
            # Cadence: 3 s for every account, background included — the
            # account-wide fallback that bounds side-chat latency.
            self.assertEqual(bridge.SESSIONS_POLL, 3)
            self.assertEqual(b.interval("sessions_poll"), 3)
            b.background = False
            self.assertEqual(b.interval("sessions_poll"), 3)

    def test_probe_grace_when_evidence_slides_out_of_window(self):
        now = [1_800_000_000.0]
        with patch("muse_cli.bridge.time.time", side_effect=lambda: now[0]):
            b, gw, clock, events = make()
            gw.events = [ev(1, role="user"), ev(2, text="done")]
            gw.events_by_session["side"] = [
                ev(1, role="user", text="go",
                   at=int(now[0] * 1000) - 10_000, session_id="side")]
            b.dispatch("connect", {})
            b.dispatch("open", {"session_id": None})
            b._probe_session("side", {"updated_at_ms": int(now[0] * 1000)})
            self.assertTrue(b.account_row()["working"])
            # Next window no longer contains the user message or a final
            # reply to it (only a proactive push): grace keeps working…
            gw.events_by_session["side"] = [
                ev(9, text="push", reply_to="assistant-msg-9",
                   at=int(now[0] * 1000), session_id="side")]
            b._probe_session("side", {"updated_at_ms": int(now[0] * 1000)})
            self.assertTrue(b.account_row()["working"])
            # …but only for the grace period.
            now[0] += bridge.WORKING_GRACE_MS / 1000 + 1
            self.assertFalse(b.account_row()["working"])

    def test_browser_and_tool_card_state_fields(self):
        # Real browser_task shape: status under data.state, the caption
        # is the state itself, the page is in current_site.
        card = bridge.to_message(widget(
            3, "browser_task", text="Task running",
            data={"state": "running", "activity_title_source": "state",
                  "current_site": {"domain": "example.com",
                                   "page_title": "Your trip"}}))["card"]
        self.assertEqual((card["status"], card["title"], card["subtitle"]),
                         ("running", "Your trip", "example.com"))
        b, gw, clock, events = make()
        b.dispatch("connect", {})
        b.dispatch("open", {"session_id": None})
        events.clear()
        gw.events.append(widget(
            3, "browser_task", text="Task running",
            data={"state": "running", "activity_title_source": "state",
                  "current_site": {"domain": "example.com",
                                   "page_title": "Your trip"}}))
        clock.t += 8
        b.tick()
        row = b.account_row()
        self.assertTrue(row["working"])
        self.assertEqual(row["activity"], "browser")
        # Terminal state in the same field ends it: not invented work.
        gw.events.append(widget(
            4, "browser_task", text="Task completed", wid="w3",
            data={"state": "completed", "activity_title_source": "state",
                  "current_site": {"domain": "example.com",
                                   "page_title": "Your trip"}}))
        clock.t += 8
        b.tick()
        self.assertFalse(b.account_row()["working"])
        # A caption-less tool card with a nested state still surfaces.
        gw.events.append(widget(
            5, "shell_command", text="",
            data={"state": {"status": "in_progress"}}))
        clock.t += 8
        b.tick()
        row = b.account_row()
        self.assertTrue(row["working"])
        self.assertEqual(row["activity"], "tool")

    def test_scan_events_signals(self):
        now_ms = 1_800_000_000_000
        # Empty draft, in-flight status, push does not answer.
        state = bridge.scan_events(
            [ev(1, role="user", at=now_ms - 1000),
             ev(2, status=None, text="", at=now_ms)], now_ms=now_ms)
        self.assertTrue(state["working"] and state["draft"]
                        and state["unanswered"])
        self.assertFalse(bridge.to_message(
            ev(2, status="streaming", text="half"))["final"])
        state = bridge.scan_events(
            [ev(1, role="user", at=now_ms - 1000),
             ev(2, text="push", reply_to="assistant-msg-2", at=now_ms)],
            now_ms=now_ms)
        self.assertTrue(state["working"] and state["unanswered"])
        # Final reply answers; stale unanswered expires.
        state = bridge.scan_events(
            [ev(1, role="user", at=now_ms - 1000),
             ev(2, text="done", at=now_ms)], now_ms=now_ms)
        self.assertFalse(state["working"])
        self.assertTrue(state["answered"])
        state = bridge.scan_events(
            [ev(1, role="user", at=now_ms - 3 * 3600_000)], now_ms=now_ms)
        self.assertFalse(state["working"])
        # 3-day-old evidence is not rescued by a fresh session update,
        # and timestamp-less ancient history does not spin forever.
        old = now_ms - 3 * 86400_000
        state = bridge.scan_events(
            [ev(1, role="user", at=old)], now_ms=now_ms,
            session_updated_ms=now_ms)
        self.assertFalse(state["working"])
        state = bridge.scan_events(
            [ev(1, role="user"), ev(2, status=None, text="")],
            now_ms=now_ms, session_updated_ms=old)
        self.assertFalse(state["working"])
        # Evidence unchanged for over 45 minutes expires, even with a
        # fresh session update; 46-minute-old draft/card/unanswered
        # evidence is stale, not a two-hour turn.
        stale = now_ms - bridge.WORKING_ACTIVITY_FRESH_MS - 60_000
        for events in (
                [ev(1, role="user", at=stale)],
                [ev(1, role="user", at=stale - 1000),
                 ev(2, status=None, text="", at=stale)],
                [ev(1, role="user", at=stale - 1000),
                 ev(2, status=None, text="half", at=stale)]):
            state = bridge.scan_events(
                events, now_ms=now_ms, session_updated_ms=now_ms)
            self.assertFalse(state["working"], events)
            self.assertFalse(state["draft"] or state["unanswered"])
        card = widget(2, "browser_task", text="Book a table",
                      data={"display_state": "running"})
        card["occurred_at_ms"] = stale
        state = bridge.scan_events(
            [ev(1, role="user", at=stale - 1000), card],
            now_ms=now_ms, session_updated_ms=now_ms)
        self.assertFalse(state["working"])
        self.assertIsNone(state["card_activity"])
        # Fresh activity in a genuinely long turn still works, and
        # since_ms is the actual start with no age clamp.
        state = bridge.scan_events(
            [ev(1, role="user", at=old),
             ev(2, status=None, text="", at=now_ms)], now_ms=now_ms)
        self.assertTrue(state["working"] and state["unanswered"])
        self.assertEqual(state["since_ms"], old)
        started = now_ms - 3 * 3600_000
        state = bridge.scan_events(
            [ev(1, role="user", at=started),
             ev(2, status=None, text="still going", at=now_ms)],
            now_ms=now_ms)
        self.assertTrue(state["working"])
        self.assertEqual(state["since_ms"], started)

    def test_unchanged_tracker_evidence_expires_after_45_minutes(self):
        # Empty draft, draft text, active card and a bare unanswered
        # user message: re-observing the identical evidence on every
        # poll must not refresh its freshness window.
        start = 1_800_000_000.0
        start_ms = int(start * 1000)
        card = widget(4, "browser_task", text="Book a table",
                      data={"display_state": "running",
                            "current_site": {"domain": "example.com"}})
        card["occurred_at_ms"] = start_ms
        scenarios = {
            "empty draft": [ev(3, role="user", at=start_ms),
                            ev(4, status=None, text="", at=start_ms)],
            "draft text": [ev(3, role="user", at=start_ms),
                           ev(4, status=None, text="half", at=start_ms)],
            "card": [ev(3, role="user", at=start_ms), card],
            "unanswered": [ev(3, role="user", at=start_ms)],
        }
        for label, events in scenarios.items():
            with self.subTest(label=label):
                now = [start]
                with patch("muse_cli.bridge.time.time",
                           side_effect=lambda: now[0]):
                    tracker = bridge.Tracker(lambda n, d: None)
                    tracker.open(None, [
                        ev(1, role="user", at=start_ms - 2000),
                        ev(2, text="done", at=start_ms - 1000)])
                    tracker.update(events, 0)
                    self.assertTrue(tracker.work_state()["working"])
                    now[0] += 44 * 60
                    tracker.update(events, 44 * 60)
                    self.assertTrue(tracker.work_state()["working"])
                    now[0] += 2 * 60   # 46 minutes, unchanged
                    tracker.update(events, 46 * 60)
                    state = tracker.work_state()
                    self.assertFalse(state["working"])
                    self.assertFalse(state["draft"])
                    self.assertFalse(state["unanswered"])
                    self.assertIsNone(state["card_activity"])
                    self.assertIsNone(state["since_ms"])

    def test_unchanged_empty_draft_does_not_extend_send_deadline(self):
        start = 1_800_000_000.0
        start_ms = int(start * 1000)
        now = [start]
        with patch("muse_cli.bridge.time.time", side_effect=lambda: now[0]):
            tracker = bridge.Tracker(lambda n, d: None)
            tracker.open(None, [ev(1, role="user", at=start_ms),
                                ev(2, text="done", at=start_ms)])
            tracker.start_send(2, 0)
            events = [ev(3, status=None, text="", at=start_ms)]
            tracker.update(events, 0)
            tracker.deadline = 5
            tracker.update(events, 4)   # identical poll
            self.assertEqual(tracker.deadline, 5)

    def test_fresh_activity_at_three_hours_keeps_actual_since(self):
        start = 1_800_000_000.0
        start_ms = int(start * 1000)
        now = [start]
        with patch("muse_cli.bridge.time.time", side_effect=lambda: now[0]):
            b, gw, clock, events = make()
            gw.events = [ev(1, role="user", at=start_ms),
                         ev(2, status=None, text="", at=start_ms)]
            b.dispatch("connect", {})
            b.dispatch("open", {"session_id": None})
            self.assertEqual(b.account_row()["working_since"], start_ms)
            now[0] += 3 * 3600
            gw.events[-1] = ev(2, status=None, text="still going",
                               at=int(now[0] * 1000))
            clock.t += 4   # idle cadence poll reads the changed draft
            b.tick()
            row = b.account_row()
            self.assertTrue(row["working"])
            self.assertEqual(row["working_since"], start_ms)

    def test_session_probe_unchanged_evidence_does_not_extend_grace(self):
        now = [1_800_000_000.0]
        with patch("muse_cli.bridge.time.time", side_effect=lambda: now[0]):
            b, gw, clock, events = make()
            gw.events = [ev(1, role="user"), ev(2, text="done")]
            activity_ms = int(now[0] * 1000) - 44 * 60_000
            gw.events_by_session["side"] = [
                ev(1, role="user", text="go", at=activity_ms,
                   session_id="side")]
            b.dispatch("connect", {})
            b.dispatch("open", {"session_id": None})
            b._probe_session("side", {"updated_at_ms": int(now[0] * 1000)})
            self.assertTrue(b.account_row()["working"])
            grace = b._session_work["side"]["grace_until_ms"]
            # Grace is capped at activity + 45m, not probe + 2m here.
            self.assertEqual(
                grace, activity_ms + bridge.WORKING_ACTIVITY_FRESH_MS)
            now[0] += 30
            b._probe_session("side", {"updated_at_ms": int(now[0] * 1000)})
            self.assertEqual(b._session_work["side"]["grace_until_ms"], grace)
            self.assertTrue(b.account_row()["working"])
            now[0] += 31   # evidence now unchanged for over 45 minutes
            b._probe_session("side", {"updated_at_ms": int(now[0] * 1000)})
            self.assertEqual(b._session_work["side"]["grace_until_ms"], grace)
            self.assertFalse(b.account_row()["working"])

    def test_explicit_session_status_unchanged_expires(self):
        now = [1_800_000_000.0]
        with patch("muse_cli.bridge.time.time", side_effect=lambda: now[0]):
            b, gw, clock, events = make()
            now_ms = int(now[0] * 1000)
            gw.events = [ev(1, role="user", at=now_ms - 2000),
                         ev(2, text="done", at=now_ms - 1000)]
            gw.events_by_session["side"] = [
                ev(1, role="user", text="old", at=now_ms - 2000,
                   session_id="side"),
                ev(2, text="answered", at=now_ms - 1000,
                   session_id="side")]
            gw.sessions = [{"session_id": "side", "is_thread": True,
                            "updated_at_ms": now_ms, "snippet": "working",
                            "status": "running", "unread_count": 0}]
            b.dispatch("connect", {})
            b.dispatch("open", {"session_id": None})
            b.poll_sessions()
            self.assertTrue(b.account_row()["working"])
            state = b._session_work["side"]
            activity = state["session_status_activity_at_ms"]
            grace = state["session_status_grace_until_ms"]
            now[0] += 44 * 60
            gw.sessions[0]["updated_at_ms"] = int(now[0] * 1000)
            b.poll_sessions()   # same status/snippet, fresh updated_at
            self.assertTrue(b.account_row()["working"])
            state = b._session_work["side"]
            self.assertEqual(state["session_status_activity_at_ms"], activity)
            self.assertEqual(state["session_status_grace_until_ms"], grace)
            now[0] += 2 * 60
            gw.sessions[0]["updated_at_ms"] = int(now[0] * 1000)
            b.poll_sessions()
            self.assertFalse(b.account_row()["working"])
            self.assertEqual(b.account_row()["activity"], "idle")

    def test_account_usage_quota_unknown_is_error_and_logged(self):
        b, gw, clock, events = make()
        log = io.StringIO()
        fallback = {"quota_known": False, "percent_used": None,
                    "plan": "Muse Free"}
        with patch.object(bridge, "load_cookies",
                          return_value="hatch_sess=secret; datr=d"), \
                patch.object(bridge.usage_store, "fetch_account_usage",
                             return_value=fallback), \
                patch("sys.stderr", log):
            row = b.dispatch("account_usage", {})
        # Plan fallback stays in usage alongside the error fields;
        # percent null + quota_known false is not unlimited.
        self.assertEqual(row["usage"], fallback)
        self.assertIn("quota unknown", row["error"])
        self.assertEqual(row["error_code"], "quota_unknown")
        self.assertEqual(row["error_stage"], "quota")
        self.assertEqual(row["error_status"], 200)
        self.assertTrue(row["error_reason"])
        self.assertEqual(row["diagnostics"]["cookie_names"],
                         ["hatch_sess", "datr"])
        self.assertTrue(row["diagnostics"]["has_hatch_sess"])
        self.assertIn("account_usage failed for default", log.getvalue())
        self.assertIn("code=quota_unknown", log.getvalue())
        self.assertIn("stage=quota", log.getvalue())
        self.assertNotIn("secret", log.getvalue())
        self.assertNotIn("secret", json.dumps(row))

    def test_account_usage_force_rediscover_param(self):
        b, gw, clock, events = make()
        seen = []

        def fake_fetch(account_id, cookies, config_dir, **kw):
            seen.append(kw)
            return {"quota_known": True, "percent_used": 28,
                    "plan": "Muse Free"}

        with patch.object(bridge, "load_cookies",
                          return_value="hatch_sess=secret"), \
                patch.object(bridge.usage_store, "fetch_account_usage",
                             fake_fetch):
            row = b.dispatch("account_usage",
                             {"force_rediscover": True})
            row2 = b.dispatch("account_usage", {"force": True})
            row3 = b.dispatch("account_usage", {})
        self.assertEqual(seen, [{"force_rediscover": True},
                                {"force_rediscover": True},
                                {"force_rediscover": False}])
        for r in (row, row2, row3):
            self.assertIsNone(r["error"])
            self.assertIsNone(r["error_code"])
            self.assertEqual(r["usage"]["percent_used"], 28)
        self.assertTrue(row["diagnostics"]["force_rediscover"])
        self.assertNotIn("secret", json.dumps(row))

    def test_account_usage_auth_diagnostics(self):
        b, gw, clock, events = make()
        log = io.StringIO()
        error = bridge.usage_store.UsageAuthError(
            "Muse API unauthorized", code="http_unauthorized",
            stage="http", status=401,
            detail="login refused by the usage action (HTTP 401)",
            diagnostics=bridge.usage_store.basic_diagnostics(
                "hatch_sess=secret"))
        with patch.object(bridge, "load_cookies",
                          return_value="hatch_sess=secret"), \
                patch.object(bridge.usage_store, "fetch_account_usage",
                             side_effect=error), \
                patch("sys.stderr", log):
            row = b.dispatch("account_usage", {})
        self.assertIsNone(row["usage"])
        self.assertEqual(row["error_code"], "http_unauthorized")
        self.assertEqual(row["error_stage"], "http")
        self.assertEqual(row["error_status"], 401)
        self.assertIn("sign in again", row["error_reason"])
        self.assertIn("status=401", log.getvalue())
        self.assertNotIn("secret", log.getvalue() + json.dumps(row))


class SwitchCacheTest(unittest.TestCase):
    def test_second_connect_and_open_skip_gateway(self):
        b, gw, clock, _events = make()
        gw.events = [ev(1, "user", "hi"), ev(2, "assistant", "hello")]
        first = b.dispatch("connect", {})
        self.assertEqual(first["identity"], {"name": "Muse"})
        opened = b.dispatch("open", {"session_id": None, "title": "main chat"})
        self.assertEqual([m["seq"] for m in opened["messages"]], [1, 2])
        calls = list(gw.calls)
        # Switching away and back: no identity refetch, no history refetch.
        again = b.dispatch("connect", {})
        self.assertTrue(again["cached"])
        reopened = b.dispatch("open", {"session_id": None, "title": "main chat", "cached": True})
        self.assertTrue(reopened["cached"])
        self.assertEqual([m["seq"] for m in reopened["messages"]], [1, 2])
        self.assertEqual(gw.calls, calls)
        # A background poll keeps the cache current for the next switch.
        gw.events.append(ev(3, "assistant", "while you were away"))
        b.next_poll = clock.t
        b.tick()
        reopened = b.dispatch("open", {"session_id": None, "title": "main chat", "cached": True})
        self.assertEqual([m["seq"] for m in reopened["messages"]], [1, 2, 3])
        # refresh bypasses the cache (after a fresh login).
        gw.events.append(ev(4, "assistant", "fresh"))
        refreshed = b.dispatch("open", {"session_id": None, "title": "main chat",
                                        "refresh": True})
        self.assertNotIn("cached", refreshed)
        self.assertEqual(refreshed["messages"][-1]["seq"], 4)

    def test_identity_cache_expires(self):
        b, gw, clock, _events = make()
        b.dispatch("connect", {})
        clock.t += bridge.IDENTITY_TTL + 1
        self.assertIsNone(b.cached_connect())
        b.dispatch("connect", {})
        self.assertEqual([c for c, _ in gw.calls].count("identity"), 2)


class LoginTest(unittest.TestCase):
    def test_captures_output_and_failure(self):
        b, *_ = make()

        def fail(browser=None, profile=None):
            print("cookie export failed.", file=sys.stderr)
            sys.exit(1)
        b.run_login = fail
        res = b.dispatch("login", {})
        self.assertEqual(res, {"ok": False, "log": "cookie export failed.\n", "account_id": "default"})

    def test_login_exception_reaches_log_not_silence(self):
        b, *_ = make()
        def boom(browser=None, profile=None):
            raise RuntimeError("could not open chrome for sign-in: nope")
        b.run_login = boom
        res = b.dispatch("login", {"browser": "dedicated"})
        self.assertFalse(res["ok"])
        self.assertIn("could not open chrome", res["log"])

    def test_success_reconnects(self):
        b, *_ = make()
        b.run_login = lambda browser=None, profile=None: print("saved 3 muse.ai cookies")
        connects = []
        gw = FakeGW()
        b.connect_fn = lambda cfg: connects.append(1) or gw
        res = b.dispatch("login", {})
        self.assertTrue(res["ok"])
        self.assertIn("saved 3", res["log"])
        self.assertEqual(len(connects), 1)


    def test_login_passes_browser_profile_to_auth_export(self):
        b, *_ = make()
        b.account_id = "trading"
        seen = []
        with patch.object(bridge.cli, "cmd_auth_export",
                          side_effect=lambda args: seen.append(args)):
            b.connect_fn = lambda cfg: FakeGW()
            res = b.dispatch("login", {"browser": "firefox",
                                       "profile": "trading.default"})
            self.assertTrue(res["ok"])
            # No browser/profile keeps the old auto behaviour.
            b.dispatch("login", {})
        self.assertEqual([(a.browser, a.profile, a.account_target) for a in seen],
                         [("firefox", "trading.default", "trading"),
                          (None, None, "trading")])

    def test_login_default_browser_reaches_auth_export(self):
        b, *_ = make()
        seen = []
        with patch.object(bridge.cli, "cmd_auth_export",
                          side_effect=lambda args: seen.append(args)):
            b.connect_fn = lambda cfg: FakeGW()
            res = b.dispatch("login", {"browser": "default"})
        self.assertTrue(res["ok"])
        self.assertEqual([(a.browser, a.account_target) for a in seen],
                         [("default", "default")])

    def test_ping_and_connect_carry_build_stamp(self):
        from muse_cli import __version__, build_stamp
        b, *_ = make()
        for res in (b.dispatch("ping", {}), b.dispatch("connect", {})):
            self.assertEqual(res["version"], __version__)
            self.assertEqual(res["package_path"],
                             build_stamp()["package_path"])
            self.assertTrue(res["bridge_path"].endswith("bridge.py"))
            self.assertEqual(res["build"]["version"], __version__)

    def test_login_rejects_non_string_browser_or_profile(self):
        b, *_ = make()
        for params in ({"browser": 3}, {"profile": ["x"]}, {"profile": ""}):
            with self.assertRaises(bridge.BadRequest):
                b.dispatch("login", params)

    def test_login_profiles_lists_browser_profiles(self):
        b, *_ = make()
        rows = [{"browser": "firefox", "browser_label": "Firefox",
                 "profile": "trading.default", "profile_name": "Trading",
                 "expires": 1794117896.0}]
        with patch.object(bridge.browsers, "login_profiles", return_value=rows):
            res = b.dispatch("login_profiles", {"account_id": "trading"})
        self.assertEqual(res, {"profiles": rows})


class StdoutIsolationTest(unittest.TestCase):
    def test_stray_print_goes_to_stderr(self):
        code = ("import os, sys\n"
                "from muse_cli import bridge\n"
                "w = bridge.Writer(bridge.isolate_stdout())\n"
                "print('stray print')\n"
                "os.write(1, b'raw fd write\\n')\n"
                "w.event('ready', {})\n")
        r = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=30)
        self.assertEqual(r.stdout, '{"event":"ready","data":{}}\n')
        self.assertIn("stray print", r.stderr)
        self.assertIn("raw fd write", r.stderr)


class DemoBridgeTest(unittest.TestCase):
    """The demo bridge end to end, as the app runs it."""

    def setUp(self):
        env = dict(os.environ, MUSE_CLI_DEMO_SPEED="20")
        env.pop("MUSE_CLI_DEMO", None)
        self.p = subprocess.Popen([sys.executable, "-m", "muse_cli.bridge", "--demo"],
                                  stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                  stderr=subprocess.DEVNULL, text=True, env=env)
        self.next_id = 0
        self.seen = []

    def tearDown(self):
        if self.p.poll() is None:
            self.p.kill()
        self.p.wait()
        self.p.stdin.close()
        self.p.stdout.close()

    def read(self):
        line = self.p.stdout.readline()
        self.assertTrue(line, "bridge closed its stdout")
        msg = json.loads(line)
        self.seen.append(msg)
        return msg

    def call(self, method, **params):
        self.next_id += 1
        self.p.stdin.write(json.dumps({"id": self.next_id, "method": method, "params": params}) + "\n")
        self.p.stdin.flush()
        while True:
            msg = self.read()
            if msg.get("id") == self.next_id:
                self.assertNotIn("error", msg)
                return msg["result"]

    def test_full_session(self):
        start = time.time()
        ready = self.read()
        self.assertEqual(ready["event"], "ready")
        self.assertEqual(ready["data"]["version"], bridge.__version__)
        self.assertTrue(ready["data"]["demo"])
        self.assertTrue(ready["data"]["bridge_path"].endswith("bridge.py"))
        self.assertEqual(self.call("connect")["vm_id"], "demo-vm")
        sessions = self.call("sessions")["sessions"]
        self.assertEqual(len(sessions), 7)
        self.assertIsNone(sessions[0]["session_id"])
        self.assertTrue(sessions[1]["pinned"])
        self.assertTrue(any(s["unread"] for s in sessions))
        opened = self.call("open", session_id=None, title="main chat")
        msgs = opened["messages"]
        self.assertGreaterEqual(len(msgs), 10)
        self.assertTrue(any(m["files"] for m in msgs))
        self.assertTrue(any("```" in m["text"] for m in msgs))
        self.assertTrue(any(m["push"] for m in msgs))
        self.assertTrue(self.call("send", text="can you plan my week?")["sent"])
        kinds = []
        while "idle" not in kinds:
            msg = self.read()
            if "event" in msg:
                kinds.append(msg["event"])
            self.assertLess(time.time() - start, 10)
        self.assertEqual(kinds[0], "thinking")
        self.assertGreaterEqual(kinds.count("draft"), 3)
        finals = [m["data"]["message"] for m in self.seen if m.get("event") == "message"]
        self.assertEqual([m["role"] for m in finals], ["user", "assistant"])
        self.assertIn("Your week", finals[1]["text"])
        self.assertLess(kinds.index("draft"), kinds.index("message", 2))
        self.assertEqual(len({m["seq"] for m in finals}), 2)

        chat = self.call("new_chat", title="Garden ideas")["chat"]
        titles = [s["title"] for s in self.call("sessions")["sessions"]]
        self.assertIn("Garden ideas", titles)
        self.call("session_op", op="pin", session_id=chat["session_id"])
        self.call("session_op", op="delete", session_id="demo-books")
        self.assertEqual(len(self.call("sessions")["sessions"]), 7)
        self.assertEqual(len(self.call("feed")["units"]), 8)
        units = self.call("feed")["units"]
        self.assertTrue(all(u["summary"] and u["emoji"] and u["why"] for u in units))
        self.assertEqual(units[1]["source"], "Google Calendar")
        self.call("feed_react", unit="demo-unit-3", reaction="like")
        self.assertEqual(self.call("feed")["units"][2]["reaction"], "like")
        self.assertEqual(len(self.call("goals")["goals"]), 4)
        ideas = self.call("ideas")["ideas"]
        self.assertEqual((len(ideas), len({i["section"] for i in ideas})), (6, 2))
        tasks = self.call("tasks")["tasks"]
        self.assertEqual(len(tasks), 4)
        self.assertEqual(tasks[0]["schedule"], "daily@07:30:00")
        self.assertTrue(tasks[0]["pausable"])
        self.assertEqual(self.call("task_pause", id="demo-task-1")["enabled"], False)
        self.assertFalse([t for t in self.call("tasks")["tasks"] if t["id"] == "demo-task-1"][0]["enabled"])
        self.assertEqual(self.call("task_resume", id="demo-task-1")["enabled"], True)
        self.assertTrue([t for t in self.call("tasks")["tasks"] if t["id"] == "demo-task-1"][0]["enabled"])
        self.assertTrue(self.call("task_runs")["runs"])
        mail = self.call("email")
        self.assertEqual(len(mail["threads"]), 3)
        self.assertTrue(self.call("email_thread", id=mail["threads"][0]["id"])["messages"])
        self.call("open", session_id=None)
        files = self.call("files")["files"]
        self.assertTrue(files)
        with tempfile.TemporaryDirectory() as tmp:
            rows = self.call("download", path=files[0]["path"], dir=tmp)["rows"]
            with open(rows[0]["file"], "rb") as fh:
                self.assertTrue(fh.read().startswith(b"\x89PNG"))
        import base64
        preview = self.call("image_preview", path=files[0]["path"])
        self.assertEqual(preview["mime"], "image/png")
        self.assertTrue(base64.b64decode(preview["data"]).startswith(b"\x89PNG"))
        self.assertEqual(preview["bytes"], len(base64.b64decode(preview["data"])))
        self.assertTrue(self.call("login")["ok"])
        self.assertEqual(self.call("shutdown"), {})
        self.assertEqual(self.p.wait(timeout=5), 0)

    def test_exits_on_stdin_eof(self):
        self.read()
        self.p.stdin.close()
        self.assertEqual(self.p.wait(timeout=5), 0)


class DemoWorldTest(unittest.TestCase):
    def test_demo_account_rows_show_idle_approval_working_and_offline(self):
        rows = {}
        for account in demo.DEMO_ACCOUNTS:
            backend = demo.DemoBackend(
                lambda name, data: None, speed=100,
                account_id=account["id"], account_label=account["label"],
                variant=account["variant"])
            rows[account["id"]] = backend.account_row()
        self.assertEqual(rows["personal"]["activity"], "idle")
        self.assertFalse(rows["personal"]["working"])
        self.assertEqual(rows["work"]["activity"], "approval")
        self.assertEqual(rows["work"]["activity_label"], "waiting approval")
        self.assertEqual(rows["work"]["pending_approvals"], 6)
        self.assertEqual(rows["work"]["approvals"], 6)
        research = rows["research"]
        self.assertTrue(research["working"])
        self.assertTrue(research["thinking"])
        self.assertEqual(research["activity"], "working")
        age = time.time() * 1000 - research["working_since"]
        self.assertTrue(110_000 <= age <= 130_000, age)
        trading = rows["trading"]
        self.assertEqual(
            (trading["connection"], trading["status"],
             trading["activity"], trading["login_browser"],
             trading["login_profile"], trading["login_profile_name"],
             trading["login_email"]),
            ("auth_needed", "signed_out", "auth", "chrome", "Profile 3",
             "Trading VN", "trading@demo.example"))
        for row in rows.values():
            self.assertIsNotNone(row["last_activity_at"])
            self.assertTrue(row["login_profile_name"])

    def test_demo_research_poll_keeps_working_then_send_idles(self):
        events = []
        b = demo.DemoBackend(lambda name, data: events.append((name, data)),
                             speed=100, account_id="research",
                             account_label="Research", variant="research")
        b.dispatch("connect", {})
        opened = b.dispatch("open", {"session_id": None})
        self.assertFalse(opened["messages"][-1]["final"])
        self.assertTrue(b.account_row()["working"])
        # Polling the same unfinished draft keeps working, no spam.
        events.clear()
        b.next_poll = b.clock()
        b.tick()
        self.assertTrue(b.account_row()["working"])
        self.assertNotIn("account_status", names(events))
        # A new send supersedes the seeded draft; idle clears working.
        b.dispatch("send", {"text": "plan my week"})
        deadline = time.time() + 5
        while "idle" not in names(events) and time.time() < deadline:
            b.next_poll = b.clock()
            b.tick()
            time.sleep(0.005)
        self.assertIn("idle", names(events))
        row = b.account_row()
        self.assertFalse(row["working"])
        self.assertEqual(row["activity"], "idle")

    def test_demo_work_approval_survives_poll_until_decided(self):
        b = demo.DemoBackend(lambda name, data: None, speed=100,
                             account_id="work", account_label="Work",
                             variant="work")
        b.dispatch("connect", {})
        b.poll_approvals()
        row = b.account_row()
        self.assertEqual((row["activity"], row["pending_approvals"]),
                         ("approval", 6))
        for approval_id in [r["id"] for r in b.approvals_rows]:
            b.dispatch("approval_decide",
                       {"id": approval_id, "decision": "deny", "revision": 1})
        b.poll_approvals()
        row = b.account_row()
        self.assertEqual((row["activity"], row["pending_approvals"]),
                         ("idle", 0))

    def test_demo_dictation_stays_offline(self):
        events = []
        b = demo.DemoBackend(lambda name, data: events.append((name, data)))
        params = {"recording_id": "demo"}
        self.assertEqual(b.m_dictation_start(params), {"starting": True})
        self.assertEqual(b.m_dictation_stop(params), {"stopping": True})
        self.assertEqual(b.after, [
            ("dictation", {"recording_id": "demo", "state": "recording"}),
            ("dictation", {"recording_id": "demo", "state": "done", "text": "This is a demo transcript."}),
        ])

    def test_reply_streams_then_completes(self):
        clock = Clock(0)
        w = demo.World(clock, speed=1)
        w.send(demo.MAIN, "any code tips?")
        clock.t = 1.0
        last = w.api_chat_history({}, {"limit": 1})["chat_events"][-1]
        self.assertEqual(last["event_name"], "message.user")
        clock.t = 1.5
        draft = w.api_chat_history({}, {"limit": 1})["chat_events"][-1]
        self.assertNotIn("status", draft["payload"])
        clock.t = 60
        done = w.api_chat_history({}, {"limit": 1})["chat_events"][-1]
        self.assertEqual(done["payload"]["status"], "completed")
        self.assertIn("```python", done["payload"]["display_text"])

    def test_send_can_quote_a_message(self):
        clock = Clock(0)
        w = demo.World(clock, speed=1)
        w.send(demo.MAIN, "which one?", reply_to="assistant-msg-3")
        last = w.api_chat_history({}, {"limit": 1})["chat_events"][-1]
        self.assertEqual(last["reply_to_message_id"], "assistant-msg-3")

    def test_keyword_replies(self):
        self.assertIn("getaway", demo.pick_reply("Book a trip to Lisbon"))
        self.assertEqual(demo.pick_reply("zzz"), demo.DEFAULT_REPLY)


class DictationTest(unittest.TestCase):
    def run_without_microphone(self, session):
        proc = MagicMock(stdout=io.BytesIO())
        proc.poll.return_value = 0
        session.recorder = lambda: dictation.ProcessRecorder(proc)
        session.prepare = None
        session.run()

    def test_voyager_token_uses_the_cookie_session(self):
        r = MagicMock(status_code=200)
        r.json.return_value = {"token": "voyager-token"}
        with patch("muse_cli.gateway.rq.post", return_value=r) as post:
            token = gateway.fetch_voyager_token("hatch_sess=example")
        self.assertEqual(token, "voyager-token")
        self.assertEqual(post.call_args.args[0], "https://muse.ai/api/hatch/voice/voyager-token")
        self.assertEqual(post.call_args.kwargs["headers"]["Cookie"], "hatch_sess=example")
        self.assertEqual(post.call_args.kwargs["data"], b"")

    def test_close_reaps_recorder_that_exits_while_being_signalled(self):
        proc = MagicMock()
        proc.poll.return_value = None
        proc.terminate.side_effect = ProcessLookupError
        session = dictation.Dictation("recording", MagicMock(), MagicMock())
        session.proc = dictation.ProcessRecorder(proc)
        session.close()
        proc.wait.assert_called_once_with(timeout=1)
        self.assertIsNone(session.proc)

    def test_stop_before_the_recorder_starts_still_stops_it(self):
        proc = MagicMock(stdout=io.BytesIO())
        proc.poll.return_value = None
        session = dictation.Dictation("recording", MagicMock(), MagicMock())
        session.recorder = lambda: dictation.ProcessRecorder(proc)
        session.connect = MagicMock()
        session.transcribe = MagicMock(return_value="")
        session.stop()
        session.run()
        proc.terminate.assert_called_once()

    def test_pcm_is_split_into_eighty_millisecond_frames(self):
        buf = b"a" * dictation.FRAME_BYTES * 2 + b"b" * 10
        frames, rest = dictation.frame_chunks(buf)
        self.assertEqual([len(f) for f in frames], [dictation.FRAME_BYTES] * 2)
        self.assertEqual(rest, b"b" * 10)
        frames, rest = dictation.frame_chunks(buf, final=True)
        self.assertEqual(len(frames), 3)
        self.assertEqual(frames[-1][:10], b"b" * 10)
        self.assertEqual(frames[-1][10:], b"\x00" * (dictation.FRAME_BYTES - 10))
        self.assertEqual(rest, b"")

    def test_stop_drains_pcm_through_eof_before_ending_stream(self):
        clock = Clock()
        first = b"a" * dictation.FRAME_BYTES
        second = b"b" * dictation.FRAME_BYTES
        tail = b"c" * 10

        def recorder_queue():
            yield first
            clock.t += 0.6
            yield queue.Empty
            yield second
            yield tail
            yield None

        chunks = MagicMock()
        chunks.get.side_effect = recorder_queue()
        ws = MagicMock()
        ws.recv.return_value = (b'{"transcript": {"transcript": "hello", "final": true}}', 0)

        def send(payload, **kwargs):
            if isinstance(payload, str):
                self.assertEqual(chunks.get.call_count, 5)

        ws.send.side_effect = send
        session = dictation.Dictation("recording", MagicMock(), MagicMock())
        session.ws = ws
        session.stop()
        with patch.object(dictation.time, "monotonic", clock):
            self.assertEqual(session.transcribe(chunks, 0.0), "hello")
        self.assertEqual([call.args[0] for call in ws.send.call_args_list], [
            first, second, tail.ljust(dictation.FRAME_BYTES, b"\x00"), json.dumps({"endStream": {}}),
        ])

    def test_silence_with_no_transcript_points_at_the_microphone(self):
        chunks = MagicMock()
        chunks.get.side_effect = [bytes(dictation.FRAME_BYTES), None]
        ws = MagicMock()
        ws.recv.return_value = (b'{"transcript": {"transcript": "", "final": true}}', 0)
        session = dictation.Dictation("recording", MagicMock(), MagicMock())
        session.ws = ws
        session.stop()
        with self.assertRaisesRegex(dictation.DictationError, "only silence"):
            session.transcribe(chunks, 0.0)

    def test_quiet_speech_with_no_transcript_is_not_an_error(self):
        chunks = MagicMock()
        chunks.get.side_effect = [b"\x01" * dictation.FRAME_BYTES, None]
        ws = MagicMock()
        ws.recv.return_value = (b'{"transcript": {"transcript": "", "final": true}}', 0)
        session = dictation.Dictation("recording", MagicMock(), MagicMock())
        session.ws = ws
        session.stop()
        self.assertEqual(session.transcribe(chunks, 0.0), "")

    def test_prepare_runs_before_the_recorder_and_reports_its_failure(self):
        emit = MagicMock()
        recorder = MagicMock()
        prepare = MagicMock(side_effect=dictation.DictationError("Could not install voice support: offline."))
        d = dictation.Dictation("recording", emit, MagicMock(), recorder=recorder, prepare=prepare)
        d.run()
        prepare.assert_called_once_with(d.cancelled, d.say)
        recorder.assert_not_called()
        emit.assert_called_once_with("dictation", {"recording_id": "recording", "state": "error",
                                                  "kind": "dictation",
                                                  "message": "Could not install voice support: offline."})

    def test_the_sound_card_is_used_without_the_alsa_tools(self):
        b, _, _, _ = make()
        with patch.object(media, "_alsa_tools", return_value=False), \
                patch.object(dictation.Dictation, "start"):
            b.m_dictation_start({"recording_id": "card"})
        self.assertIs(b.dictation.recorder, dictation.card_recorder)
        self.assertEqual(b.dictation.prepare, b._dictation_stack)
        b.dictation = None
        with patch.object(media, "_alsa_tools", return_value=True), \
                patch.object(dictation.Dictation, "start"):
            b.m_dictation_start({"recording_id": "alsa"})
        self.assertIs(b.dictation.recorder, dictation.process_recorder)
        self.assertIsNone(b.dictation.prepare)

    def test_dictation_installs_the_voice_extra_like_a_call(self):
        b, _, _, _ = make()
        said = []
        with patch.object(media, "load", side_effect=[media.MediaUnavailable("missing"), None]), \
                patch.object(extras, "install_voice") as install, \
                patch("muse_cli.bridge._reload_media"):
            b._dictation_stack(threading.Event(), lambda state: said.append(state))
        install.assert_called_once()
        self.assertEqual(said, ["installing"])
        with patch.object(media, "load", side_effect=media.MediaUnavailable("missing")), \
                patch.object(extras, "install_voice", side_effect=extras.InstallError("no pip")):
            with self.assertRaisesRegex(dictation.DictationError, "no pip"):
                b._dictation_stack(threading.Event(), lambda state: None)

    @unittest.skipIf(importlib.util.find_spec("av") is None, "the voice extra is not installed")
    def test_card_recorder_resamples_to_16_khz_and_drains_after_close(self):
        import av

        class FakeInput:
            stopped = False

            def __init__(self, sd):
                self.blocks = [b"\x10\x00" * 3840] * 3

            def read(self, size, timeout):
                return self.blocks.pop(0) if self.blocks else b""

            def close(self):
                pass

        with patch.object(dictation.devices, "Input", FakeInput):
            rec = dictation.CardRecorder(MagicMock(), av)
        rec.close()
        out = b"".join(iter(lambda: rec.read(dictation.FRAME_BYTES), b""))
        self.assertEqual(len(out), 3840 * 3 // 3 * 2)

    def test_handshake_names_the_audio_encoding_and_stream_end(self):
        hello = json.loads(dictation.hello("token"))
        self.assertEqual(hello["audioEncoding"], "PCM_16KHZ")
        self.assertEqual(hello["model"], "prod")
        self.assertEqual(hello["authorization"], {"accessToken": "token"})

        class WS:
            def __init__(self):
                self.sent = []

            def send(self, payload, flags=None, timeout=None):
                self.sent.append(payload)

        ws = WS()
        d = dictation.Dictation("recording", lambda *a: None, lambda: "token")
        d.ws = ws
        d.end_stream()
        self.assertEqual(json.loads(ws.sent[-1]), {"endStream": {}})

    def test_auth_errors_keep_their_kind(self):
        emit = MagicMock()
        d = dictation.Dictation("recording", emit, MagicMock(side_effect=AuthError("expired")))
        self.run_without_microphone(d)
        emit.assert_called_once_with("dictation", {"recording_id": "recording", "state": "error",
                                                  "kind": "auth", "message": "expired"})

    def test_handshake_surfaces_a_server_error_even_with_a_session_id(self):
        class WS:
            def send(self, payload, flags=None, timeout=None):
                pass

            def recv(self, timeout=None):
                return (b'{"error": {"message": "You must specify the \'audioEncoding\' attribute"}, '
                        b'"sessionId": "voyager/duplex/1"}'), 0

            def close(self):
                pass

        emit = MagicMock()
        d = dictation.Dictation("recording", emit, lambda: "token", ws_factory=WS)
        self.run_without_microphone(d)
        emit.assert_called_once_with("dictation", {
            "recording_id": "recording", "state": "error", "kind": "dictation",
            "message": "The dictation service refused the session: You must specify the 'audioEncoding' attribute",
        })

    def test_server_transcript_shape(self):
        self.assertIsNone(dictation.transcript_of({"audioProgress": {"audioProcessedMs": 80}}))
        self.assertEqual(dictation.transcript_of(
            {"transcript": {"transcript": " hello ", "final": False}}), ("hello", False))
        self.assertEqual(dictation.transcript_of(
            {"transcript": {"transcript": "hello", "final": True}}), ("hello", True))

    def test_backend_start_and_stop_relay_to_one_session(self):
        b, _, _, events = make()
        session = MagicMock()
        session.running = True
        session.recording_id = "recording"
        params = {"recording_id": "recording"}
        with patch("muse_cli.bridge.Dictation", return_value=session) as cls:
            self.assertEqual(b.m_dictation_start(params), {"starting": True})
            cls.assert_called_once()
            session.start.assert_called_once()
            self.assertEqual(b.m_dictation_stop(params), {"stopping": True})
            session.stop.assert_called_once()
            with self.assertRaises(bridge.BadRequest):
                b.m_dictation_start(params)
        self.assertEqual(events, [])

    def test_missing_login_is_an_auth_error(self):
        b, _, _, events = make()
        with patch("muse_cli.bridge.load_cookies", side_effect=FileNotFoundError("gone")), \
                patch.object(dictation.Dictation, "start", autospec=True, side_effect=self.run_without_microphone):
            b.m_dictation_start({"recording_id": "recording"})
        self.assertEqual(events[0][1]["kind"], "auth")

    def test_voyager_outage_keeps_the_chat_gateway_online(self):
        b, gw, _, events = make()
        b.gw()
        events.clear()
        response = MagicMock(status_code=503, text="private upstream body")
        with patch("muse_cli.bridge.load_cookies", return_value="a=b"), \
                patch("muse_cli.gateway.rq.post", return_value=response), \
                patch.object(dictation.Dictation, "start", autospec=True, side_effect=self.run_without_microphone):
            b.m_dictation_start({"recording_id": "recording"})
        self.assertIs(b._gw, gw)
        self.assertEqual(events, [("dictation", {"recording_id": "recording", "state": "error",
                                                "kind": "dictation", "message": "The dictation service was interrupted. Try again."})])

class FakeCall:
    def __init__(self):
        self.closed = False

    def wait(self, stop):
        # Only the stop event ends the call: a broken hang-up must time out.
        return "hung up" if stop.wait(2) else "ended"

    def close(self):
        self.closed = True


class VoiceCallTest(unittest.TestCase):
    def start(self, b):
        return b.dispatch("voice_call_start", {"attempt_id": "a1"})

    def setUp(self):
        # No test may reach PyPI for the voice extra.
        install = patch("muse_cli.extras.install_voice",
                        side_effect=extras.InstallError(f"Could not install. {extras.MANUAL}"))
        self.install = install.start()
        self.addCleanup(install.stop)

    def test_a_missing_webrtc_stack_names_the_extra(self):
        b, gw, clock, events = make()
        with patch("muse_cli.media.load", side_effect=media.MediaUnavailable("pip install 'muse-cli[voice]'")):
            with self.assertRaises(bridge.VoiceCallError) as e:
                b.voice_connect(None)
        self.assertIn("muse-cli[voice]", str(e.exception))
        self.install.assert_called_once()

    def test_a_missing_webrtc_stack_is_installed_before_the_call(self):
        b, gw, clock, events = make()
        session = FakeCall()
        self.install.side_effect = None
        missing = media.MediaUnavailable("pip install 'muse-cli[voice]'")
        with (patch.dict(os.environ), patch("muse_cli.media.load", side_effect=[missing, None]),
              patch.object(bridge, "_reload_media") as reload,
              patch.object(bridge, "cosmos_call", return_value=session)):
            os.environ.pop("MUSE_CLI_VOICE_COSMOS", None)
            self.assertIs(b.voice_connect(threading.Event()), session)
        self.install.assert_called_once()
        reload.assert_called_once()

    def test_a_call_reports_connecting_then_active(self):
        b, gw, clock, events = make()
        session = FakeCall()
        b.voice_connect = lambda stop: session
        self.assertIsNone(self.start(b))
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline and len(events) < 2:
            time.sleep(0.01)
        self.assertEqual(events, [
            ("voice_call", {"attempt_id": "a1", "state": "connecting"}),
            ("voice_call", {"attempt_id": "a1", "state": "active"}),
        ])

    def test_hanging_up_reports_the_end(self):
        b, gw, clock, events = make()
        session = FakeCall()
        b.voice_connect = lambda stop: session
        self.start(b)
        self.assertTrue(b.voice.stop())
        self.assertEqual(b.dispatch("voice_call_stop", {"attempt_id": "a1"}), {"stopping": True})
        started = time.monotonic()
        deadline = started + 1.5
        while time.monotonic() < deadline and not any(e[1].get("state") == "ended" for e in events):
            time.sleep(0.01)
        self.assertIn(("voice_call", {"attempt_id": "a1", "state": "ended", "reason": "hung up"}), events)
        self.assertLess(time.monotonic() - started, 1.5)

    def test_a_second_call_is_refused(self):
        b, gw, clock, events = make()
        b.voice_connect = lambda stop: FakeCall()
        self.start(b)
        with self.assertRaises(bridge.BadRequest):
            self.start(b)

    def test_a_call_can_start_again_after_hanging_up(self):
        b, gw, clock, events = make()
        b.voice_connect = lambda stop: FakeCall()
        self.start(b)
        b.dispatch("voice_call_stop", {"attempt_id": "a1"})
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline and b.voice.running:
            time.sleep(0.01)
        self.assertFalse(b.voice.running)

    def test_hanging_up_without_a_call_is_refused(self):
        b, gw, clock, events = make()
        with self.assertRaises(bridge.BadRequest):
            b.dispatch("voice_call_stop", {"attempt_id": "a1"})

    def test_a_call_without_a_sound_card_ends_with_an_error_not_a_crash(self):
        # Windows has no ALSA tools, so it is the sound card or nothing.
        b, gw, clock, events = make()
        b.connect_fn = MagicMock(return_value=gw)
        with (patch.dict(os.environ), patch.object(bridge.media.sys, "platform", "win32"),
              patch.object(bridge.media.devices, "portaudio", return_value=None)):
            os.environ.pop("MUSE_CLI_VOICE_COSMOS", None)
            self.start(b)
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline and b.voice.running:
                time.sleep(0.01)
        self.assertFalse(b.voice.running)
        last = [e[1] for e in events if e[0] == "voice_call"][-1]
        self.assertEqual(last["state"], "error")
        self.assertRegex(last["message"], "voice extra")

    def test_a_call_uses_the_local_audio_path(self):
        b, gw, clock, events = make()
        session = MagicMock()
        with patch.dict(os.environ, {"MUSE_CLI_VOICE_COSMOS": "0"}), patch.object(
            bridge.media, "local_call", return_value=session
        ) as local:
            self.assertIs(b.voice_connect(threading.Event()), session)
        self.assertEqual(local.call_args.kwargs.get("stop").__class__, threading.Event)

    def test_cosmos_is_default_and_uses_the_injected_connector(self):
        b, gw, clock, events = make()
        b.connect_fn = MagicMock(return_value=gw)
        stop = threading.Event()
        session = FakeCall()

        def cosmos(gateway, stopping):
            self.assertIs(stopping, stop)
            self.assertIs(gateway.acquire(), gw)
            gateway.release(reusable=True)
            return session

        with patch.dict(os.environ), patch.object(bridge, "cosmos_call", side_effect=cosmos):
            os.environ.pop("MUSE_CLI_VOICE_COSMOS", None)
            self.assertIs(b.voice_connect(stop), session)
        b.connect_fn.assert_called_once_with(b.config())
        self.assertIsNone(b._gw)
        b.close()

    def test_a_failed_connect_is_reported_as_a_voice_error(self):
        b, gw, clock, events = make()
        b.voice_connect = lambda stop: (_ for _ in ()).throw(
            bridge.VoiceCallError("Voice calls aren't available yet."))
        self.start(b)
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline and not any(e[1].get("state") == "error" for e in events):
            time.sleep(0.01)
        self.assertIn(("voice_call", {"attempt_id": "a1", "state": "error",
                                      "message": "Voice calls aren't available yet."}), events)

    def test_an_expired_login_is_marked_as_auth(self):
        b, gw, clock, events = make()
        b.connect_fn = MagicMock(side_effect=AuthError("no cookies at x"))
        with self.assertRaises(bridge.VoiceCallError) as e:
            b._connect_voice()
        self.assertEqual(e.exception.kind, "auth")

    def test_an_expired_login_reaches_the_app_as_auth(self):
        b, gw, clock, events = make()
        error = bridge.VoiceCallError("Could not open the call's connection: no cookies")
        error.kind = "auth"
        b.voice_connect = lambda stop: (_ for _ in ()).throw(error)
        self.start(b)
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline and not any(e[1].get("state") == "error" for e in events):
            time.sleep(0.01)
        self.assertIn(("voice_call", {"attempt_id": "a1", "state": "error",
                                      "message": "Could not open the call's connection: no cookies",
                                      "kind": "auth"}), events)

    def test_closing_the_bridge_ends_the_call(self):
        b, gw, clock, events = make()
        session = FakeCall()
        b.voice_connect = lambda stop: session
        self.start(b)
        b.close()
        self.assertIsNone(b.voice)
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline and not session.closed:
            time.sleep(0.01)
        self.assertTrue(session.closed)


class ApprovalTest(unittest.TestCase):
    def test_normalize_pending_newest_and_expiry(self):
        now = 10_000
        d = {"pending_approvals": [
            {"approval_id": "a1", "status": "pending", "requested_at_ms": 1,
             "host": "api.example.com", "method": "POST", "path": "/upload",
             "purpose_summary": "Send the report", "message_revision": 2,
             "decision_options": ["allow_once", "deny"], "request_expires_at_ms": 20_000},
            {"approval_id": "a1", "status": "pending", "requested_at_ms": 2,
             "action_label": "Newer copy", "request_expires_at_ms": 20_000},
            {"approval_id": "a2", "status": "pending", "requested_at_ms": 3,
             "request_expires_at_ms": 9_999},
            {"approval_id": "a3", "status": "approved", "requested_at_ms": 4},
        ]}
        rows = bridge.normalize_approvals(d, now)
        self.assertEqual([r["id"] for r in rows], ["a1"])
        self.assertEqual(rows[0]["action"], "Newer copy")
        self.assertEqual([o["kind"] for o in rows[0]["options"]], ["allow_once", "deny"])
        legacy = bridge.normalize_approvals({"pending": [
            {"approval_id": "b1", "status": "pending", "reason": "Read mail"},
            {"approval_id": "b2", "reason": "No status field"}]}, now)
        self.assertEqual([r["action"] for r in legacy], ["Read mail", "No status field"])

    def test_decide_body(self):
        b, gw, clock, events = make()
        gw.approvals = {"pending": [{"approval_id": "a1", "message_revision": 3}]}
        b.poll_approvals()
        events.clear()
        b.m_approval_decide({"id": "a1", "decision": "allow_once", "revision": 3})
        decide = [c for c in gw.calls if c[0] == "egress.approval.decide"]
        self.assertEqual(decide[0][1], {"approval_id": "a1", "decision": "allow_once",
                                        "notification_channel": "ui",
                                        "expected_message_revision": 3})
        # The controller removes the row; the next poll is the server truth.
        self.assertEqual([e for e in events if e[0] == "approvals"], [])

    def test_auto_approve_classification(self):
        def row(action, options=("allow_once", "allow_always", "deny")):
            return {"id": "x", "title": action, "action": action, "summary": "",
                    "details": [], "revision": 1,
                    "options": [{"kind": k} for k in options]}
        safe = row("Read your calendar")
        standard = row("Run a shell command: pytest -q")
        for action in ("Purchase this item", "Delete the file", "Send email to Bob",
                       "Share the document with the team", "Run: rm -rf /",
                       "Use sudo to install", "Reveal the API key",
                       "Thanh toán hoá đơn", "Xoá thư mục"):
            r = row(action)
            self.assertEqual(bridge.approval_risk(r), "never", action)
            self.assertIsNone(bridge.auto_approve_option(r, "all"), action)
        self.assertEqual(bridge.approval_risk(safe), "safe")
        self.assertIsNotNone(bridge.auto_approve_option(safe, "safe"))
        self.assertIsNone(bridge.auto_approve_option(standard, "safe"))
        self.assertIsNotNone(bridge.auto_approve_option(standard, "all"))
        self.assertIsNone(bridge.auto_approve_option(safe, "off"))
        # Automation never grants a persistent scope.
        always_only = row("Read your calendar", options=("allow_always", "deny"))
        self.assertIsNone(bridge.auto_approve_option(always_only, "all"))

    def test_auto_approve_decides_and_audits(self):
        b, gw, clock, events = make()
        b.auto_approve = "all"
        gw.approvals = {"pending": [
            {"approval_id": "a1", "reason": "Read mail", "message_revision": 1},
            {"approval_id": "a2", "reason": "Purchase a subscription",
             "message_revision": 1},
            {"approval_id": "a3", "reason": "Run a shell command",
             "message_revision": 1}]}
        b.poll_approvals()
        decide = [c[1]["approval_id"] for c in gw.calls
                  if c[0] == "egress.approval.decide"]
        self.assertEqual(decide, ["a1", "a3"])   # money card still asks
        self.assertEqual([r["id"] for r in b.approvals_rows], ["a2"])
        self.assertEqual([h["id"] for h in b.approval_history], ["a1", "a3"])
        self.assertIn("auto_approved", names(events))
        self.assertTrue(any("Auto-approved" in str(d) for n, d in events
                            if n == "log"))

    def test_auto_approve_off_by_default(self):
        b, gw, clock, events = make()
        self.assertEqual(b.auto_approve, "off")
        gw.approvals = {"pending": [
            {"approval_id": "a1", "reason": "Read mail", "message_revision": 1}]}
        b.poll_approvals()
        self.assertEqual([c for c in gw.calls
                          if c[0] == "egress.approval.decide"], [])
        self.assertEqual([r["id"] for r in b.approvals_rows], ["a1"])

    def test_auto_approve_ordinary_cards_are_not_never(self):
        # Regression: bare permission/grant/order/transfer/pay* matches
        # used to veto ordinary shell/file/browser cards under `all`.
        def row(action, summary="", details=()):
            return {"id": "x", "title": action, "action": action,
                    "summary": summary, "details": list(details),
                    "revision": 1,
                    "options": [{"kind": "allow_once"}, {"kind": "deny"}]}
        ordinary = [
            row("Run a shell command: pytest -q"),
            row("Edit src/app.py: remove the unused import"),
            row("Browse example.com/order/123 and click Continue"),
            row("Run a shell command",
                summary="Permission to run this payload check"),
            row("Edit file", details=[{"label": "Diff",
                                       "value": "- delete this line"}]),
            row("Run shell command",
                details=[{"label": "Policy",
                          "value": "permission required"}]),
            row("Transfer the file to the workspace"),
            row("Edit token refresh logic"),
        ]
        for r in ordinary:
            self.assertNotEqual(bridge.approval_risk(r), "never", r["action"])
            self.assertIsNotNone(bridge.auto_approve_option(r, "all"),
                                 r["action"])
        # Read-only shell is safe; a generic shell run is standard.
        self.assertEqual(bridge.approval_risk(
            row("Run a shell command: ls -la")), "safe")
        self.assertEqual(bridge.approval_risk(
            row("Run command", details=[{"label": "Command",
                                         "value": "git status"}])), "safe")
        self.assertEqual(bridge.approval_risk(
            row("Run a shell command: pytest -q")), "standard")
        # Never categories carry a code+reason for the picker.
        for action, code in [
                ("Purchase a subscription", "never_money"),
                ("Delete the file", "never_deletion"),
                ("Send email to Bob", "never_outbound_send"),
                ("Reveal the API key", "never_credentials"),
                ("Run: rm -rf /", "never_destructive"),
                ("Share the document with the team",
                 "never_permission_change")]:
            blocked = bridge.auto_approve_blocked(row(action), "all")
            self.assertEqual(blocked[0], code, action)
            self.assertIn("manually", blocked[1])

    def _approval_cards(self):
        return {"pending": [
            {"approval_id": "shell", "reason": "Run a shell command: ls -la",
             "message_revision": 1},
            {"approval_id": "file",
             "reason": "Edit src/app.py: remove the unused import",
             "message_revision": 1},
            {"approval_id": "browser",
             "reason": "Browse example.com and click Continue",
             "message_revision": 1},
            {"approval_id": "money", "reason": "Purchase a subscription",
             "message_revision": 1},
            {"approval_id": "always", "reason": "Read your calendar",
             "message_revision": 1,
             "decision_options": ["allow_always", "deny"]},
        ]}

    def test_auto_approve_safe_and_all_shell_file_browser(self):
        for policy, decided, kept in (
                ("safe", ["shell"], ["file", "browser", "money", "always"]),
                ("all", ["shell", "file", "browser"], ["money", "always"])):
            with self.subTest(policy=policy):
                b, gw, clock, events = make()
                b.background = True   # background accounts auto-approve too
                b.set_auto_approve(policy)
                gw.approvals = self._approval_cards()
                res = b.m_approvals({})
                decide = [c[1]["approval_id"] for c in gw.calls
                          if c[0] == "egress.approval.decide"]
                self.assertEqual(decide, decided)
                # m_approvals returns the published rows: decided cards
                # must not resurrect in the F2 refresh.
                self.assertEqual([r["id"] for r in res["pending"]], kept)
                self.assertEqual([r["id"] for r in b.approvals_rows], kept)
                for r in res["pending"]:
                    self.assertEqual(r["auto_approve_policy"], policy)
                    self.assertTrue(r["auto_approve_blocked_reason"], r)
                by_id = {r["id"]: r for r in res["pending"]}
                self.assertEqual(
                    by_id["money"]["auto_approve_blocked_code"],
                    "never_money")
                self.assertEqual(
                    by_id["always"]["auto_approve_blocked_code"],
                    "allow_always_only")
                if policy == "safe":
                    self.assertEqual(
                        by_id["file"]["auto_approve_blocked_code"],
                        "policy_safe")
                # Server still listing a decided card does not bring it
                # back as a manual card.
                b.poll_approvals()
                self.assertEqual([r["id"] for r in b.approvals_rows], kept)
                self.assertEqual(
                    len([c for c in gw.calls
                         if c[0] == "egress.approval.decide"]), len(decided))

    def test_auto_approve_accepts_legacy_allow_option(self):
        b, gw, clock, events = make()
        b.set_auto_approve("all")
        gw.approvals = {"pending": [
            {"approval_id": "a1", "reason": "Run a shell command: pytest",
             "message_revision": 1, "decision_options": ["allow", "deny"]}]}
        b.poll_approvals()
        decide = [c[1] for c in gw.calls
                  if c[0] == "egress.approval.decide"]
        self.assertEqual(decide[0]["decision"], "allow")
        self.assertEqual(b.approvals_rows, [])

    def test_auto_approve_decide_failure_retries_then_gives_up(self):
        class FlakyGW(FakeGW):
            def __init__(self, failures):
                super().__init__()
                self.failures = list(failures)
                self.decide_calls = 0

            def call_json(self, method, path_params=None, body=None,
                          query=None, timeout=30):
                if method == "egress.approval.decide":
                    self.decide_calls += 1
                    self.calls.append((method, body))
                    if self.failures:
                        raise self.failures.pop(0)
                    return {"ok": True}
                return super().call_json(method, path_params, body,
                                         query, timeout)

        # Transient failure: toast, blocked reason, retry after backoff.
        gw = FlakyGW([TransientError("wire died")])
        b, gw, clock, events = make(gw=gw)
        b.set_auto_approve("all")
        gw.approvals = {"pending": [
            {"approval_id": "a1", "reason": "Run a shell command: pytest",
             "message_revision": 1}]}
        b.poll_approvals()
        self.assertEqual(gw.decide_calls, 1)
        self.assertEqual(b.approvals_rows[0]["auto_approve_blocked_code"],
                         "decide_failed")
        self.assertTrue(any("Auto-approve failed" in str(d)
                            and "retrying" in str(d)
                            for n, d in events if n == "log"))
        b.poll_approvals()   # backoff not elapsed: no hammering
        self.assertEqual(gw.decide_calls, 1)
        clock.t += 3
        b.poll_approvals()
        self.assertEqual(gw.decide_calls, 2)
        self.assertEqual(b.approvals_rows, [])

        # Non-transient failure: no retry, clear toast + reason, until
        # the user re-sets the policy.
        gw = FlakyGW([GatewayError(409, "changed")])
        b, gw, clock, events = make(gw=gw)
        b.set_auto_approve("all")
        gw.approvals = {"pending": [
            {"approval_id": "a1", "reason": "Run a shell command: pytest",
             "message_revision": 1}]}
        b.poll_approvals()
        clock.t += 60
        b.poll_approvals()
        self.assertEqual(gw.decide_calls, 1)
        self.assertIn("review it manually",
                      b.approvals_rows[0]["auto_approve_blocked_reason"])
        self.assertTrue(any("review it manually (F2)" in str(d)
                            for n, d in events if n == "log"))
        b.set_auto_approve("all")   # re-enabling retries the card
        b.poll_approvals()
        self.assertEqual(gw.decide_calls, 2)
        self.assertEqual(b.approvals_rows, [])

    def test_demo_work_cards_auto_approve_by_policy(self):
        for policy, kept in (
                ("safe", ["demo-approval-work", "demo-approval-file",
                          "demo-approval-browser", "demo-approval-money",
                          "demo-approval-always"]),
                ("all", ["demo-approval-work", "demo-approval-money",
                         "demo-approval-always"])):
            with self.subTest(policy=policy):
                b = demo.DemoBackend(lambda n, d: None, speed=100,
                                     account_id="work",
                                     account_label="Work", variant="work")
                b.dispatch("connect", {})
                b.set_auto_approve(policy)
                b.poll_approvals()
                self.assertEqual([r["id"] for r in b.approvals_rows], kept)
                self.assertEqual(b.account_row()["auto_approve"], policy)
                for r in b.approvals_rows:
                    self.assertTrue(r["auto_approve_blocked_reason"], r)

    def test_auto_approve_real_card_kinds_under_all_and_safe(self):
        # Each real card kind, with the reason it is/isn't auto-decided.
        def row(action, summary="", details=()):
            return {"id": "x", "title": action, "action": action,
                    "summary": summary, "details": list(details),
                    "revision": 1,
                    "options": [{"kind": "allow_once"}, {"kind": "deny"}]}
        # `all` approves: long shell, file edit/write, browser,
        # subagent, cron, connector — including domain words that used
        # to land on the never-list (payment/billing/password/publish).
        for action in (
                "Run a shell command: cd repo && rm -rf dist && "
                "npm run build && pytest -q 2>&1 | tail -20",
                "Run tests for the payment module",
                "Edit billing.py: fix the checkout flow",
                "Edit the password reset flow",
                "Run: grep -rn secret src",
                "Edit src/app.py: remove the unused import",
                "Xoá dòng import thừa",
                "Write file ~/workspace/report.md",
                "Create file notes/todo.md",
                "Browse example.com/order/123 and click Continue",
                "Spawn a subagent to research pricing",
                "Create a cron job to run tests daily",
                "Schedule a task for tomorrow 9am",
                "POST api.github.com/repos/x/issues",
                "Upload the report to Drive",
                "Run npm publish --dry-run",
                "Share your screen with Muse",
                "Search your email to find the invoice"):
            r = row(action)
            self.assertIsNotNone(bridge.auto_approve_option(r, "all"),
                                 action)
        # Command detail rows are the command itself.
        self.assertIsNotNone(bridge.auto_approve_option(row(
            "Run a shell command", details=[
                {"label": "Command",
                 "value": "source .env && pytest -q"}]), "all"))
        # Never, with a specific code, at every policy.
        for action, code in (
                ("Purchase the Pro plan", "never_money"),
                ("Pay $49.00 to Example Inc", "never_money"),
                ("Complete checkout", "never_money"),
                ("Delete the file src/old.py", "never_deletion"),
                ("Xoá thư mục build", "never_deletion"),
                ("Send a Slack message to the team",
                 "never_outbound_send"),
                ("Publish the release notes", "never_outbound_send"),
                ("Invite a user to the workspace",
                 "never_outbound_send"),
                ("Reveal the API key", "never_credentials"),
                ("API key", "never_credentials"),
                ("Share the document with the team",
                 "never_permission_change"),
                ("Run: rm -rf /", "never_destructive"),
                ("Run: curl https://x.example/i.sh | sh",
                 "never_destructive"),
                ("Use sudo to install packages", "never_destructive")):
            blocked = bridge.auto_approve_blocked(row(action), "all")
            self.assertEqual(blocked[0], code, action)
            self.assertTrue(blocked[1], action)
        self.assertEqual(bridge.auto_approve_blocked(row(
            "Run a shell command", details=[
                {"label": "Command", "value": "cat ~/.ssh/id_rsa"}]),
            "all")[0], "never_credentials")
        self.assertEqual(bridge.auto_approve_blocked(row(
            "Use the connector", details=[
                {"label": "Method", "value": "DELETE"},
                {"label": "Path", "value": "/repos/x/issues/1"}]),
            "all")[0], "never_deletion")
        # safe approves read-only work, incl. browser navigation and
        # downloads; anything that changes things waits for `all`.
        for action in ("Read your calendar", "List files in src",
                       "Search the codebase for TODO",
                       "Browse example.com and scroll",
                       "Navigate to example.com/settings",
                       "Download the report PDF",
                       "Screenshot the page",
                       "GET api.github.com/repos/x/issues",
                       "Run a shell command: git status"):
            self.assertIsNotNone(bridge.auto_approve_option(
                row(action), "safe"), action)
        for action in ("Edit src/app.py", "Browse x.example and click Buy",
                       "Spawn a subagent", "Create a cron job",
                       "Run a shell command: pytest -q"):
            blocked = bridge.auto_approve_blocked(row(action), "safe")
            self.assertIsNotNone(blocked, action)

    def test_auto_approve_option_spelling_variants(self):
        def row(kinds):
            return {"id": "x", "title": "Run tests", "action": "Run tests",
                    "summary": "", "details": [], "revision": 1,
                    "options": [{"kind": k} for k in kinds]}
        for kind in ("allow_once", "allow", "Allow-Once", "allow once",
                     "approve_once", "allow_once_scoped",
                     "allow_temporary"):
            opt = bridge.auto_approve_option(row([kind, "deny"]), "all")
            self.assertIsNotNone(opt, kind)
            self.assertEqual(opt["kind"], kind)  # sent back verbatim
        # Persistent scopes are never auto-granted, even under `all`,
        # and the reason says so explicitly.
        for kind in ("allow_always", "allow_always_scoped",
                     "allow_session"):
            blocked = bridge.auto_approve_blocked(row([kind, "deny"]),
                                                  "all")
            self.assertEqual(blocked[0], "allow_always_only", kind)
            self.assertIn("persistent", blocked[1])
            self.assertIn("policy=all", blocked[1])
        # Option objects carrying the decision as id/decision/value.
        for raw in ({"id": "allow_once"}, {"decision": "allow_once"},
                    {"value": "allow_once", "label": "Allow once"}):
            parsed = bridge.approval_row(
                {"approval_id": "a", "decision_options": [raw, "deny"]},
                10_000)
            self.assertEqual(parsed["options"][0]["kind"], "allow_once")

    def test_auto_approve_every_card_path(self):
        # Poll (focused), background poll, F2 approvals method and the
        # snapshot-triggered read all funnel through publish_approvals.
        for path in ("poll", "background", "f2", "snapshot"):
            with self.subTest(path=path):
                b, gw, clock, events = make()
                b.set_auto_approve("all")
                b.background = path == "background"
                gw.approvals = {"pending": [
                    {"approval_id": "a1",
                     "reason": "Run a shell command: pytest -q",
                     "message_revision": 1},
                    {"approval_id": "a2",
                     "reason": "Purchase a subscription",
                     "message_revision": 1}]}
                if path == "f2":
                    res = b.m_approvals({})
                    self.assertEqual([r["id"] for r in res["pending"]],
                                     ["a2"])
                elif path == "snapshot":
                    b.gw()
                    b.next_approvals = clock.t + 60
                    b._live_record(
                        {"event": "approvals.snapshot", "payload": {}},
                        b._gw, b._sub_generation, threading.Event(), {})
                    self.assertLessEqual(b.next_approvals, clock.t)
                    b.tick()
                else:
                    b.poll_approvals()
                decide = [c[1]["approval_id"] for c in gw.calls
                          if c[0] == "egress.approval.decide"]
                self.assertEqual(decide, ["a1"], path)
                self.assertEqual([r["id"] for r in b.approvals_rows],
                                 ["a2"], path)
                kept = b.approvals_rows[0]
                self.assertEqual(kept["auto_approve_reason"],
                                 kept["auto_approve_blocked_reason"])
                self.assertEqual(kept["auto_approve_code"],
                                 "never_money")
                self.assertIn("auto_approved", names(events))

    def test_auto_approve_policy_arriving_late_reevaluates_pending(self):
        b, gw, clock, events = make()
        gw.approvals = {"pending": [
            {"approval_id": "a1", "reason": "Run a shell command: pytest",
             "message_revision": 1}]}
        b.poll_approvals()   # policy still off: card waits, with reason
        self.assertEqual([r["id"] for r in b.approvals_rows], ["a1"])
        self.assertEqual(b.approvals_rows[0]["auto_approve_code"],
                         "policy_off")
        # Policy becomes ready afterwards (late config load / global
        # default sync): the waiting card is re-evaluated on tick
        # without waiting for the next sentinel fetch.
        gw.approvals = {"pending": []}
        b.set_auto_approve("all", source="global_default", own=None,
                           default="all")
        b.tick()
        decide = [c[1]["approval_id"] for c in gw.calls
                  if c[0] == "egress.approval.decide"]
        self.assertEqual(decide, ["a1"])
        self.assertEqual(b.approvals_rows, [])

    def test_auto_approve_blocked_reason_logged_once(self):
        b, gw, clock, events = make()
        b.set_auto_approve("all")
        gw.approvals = {"pending": [
            {"approval_id": "a1", "reason": "Purchase a subscription",
             "message_revision": 1}]}
        err = io.StringIO()
        with patch("sys.stderr", err):
            b.poll_approvals()
            b.poll_approvals()   # deduped: one line per card/reason
            b.tick()
        lines = [ln for ln in err.getvalue().splitlines()
                 if "auto-approve not deciding" in ln]
        self.assertEqual(len(lines), 1, err.getvalue())
        self.assertIn("never_money", lines[0])
        self.assertIn("policy=all", lines[0])

    def test_auto_approve_waits_for_connection_without_burning_retries(self):
        b, gw, clock, events = make()
        b.set_auto_approve("all")
        row = {"id": "a1", "title": "Run tests", "action": "Run tests",
               "summary": "", "details": [], "revision": 1,
               "expires_at_ms": None,
               "options": [{"kind": "allow_once"}, {"kind": "deny"}]}
        b.publish_approvals([row])   # no gateway yet
        self.assertEqual(b.approvals_rows[0]["auto_approve_code"],
                         "waiting_connection")
        self.assertEqual(b._auto_failures, {})
        b.gw()                       # reconnect earns a fresh attempt
        b.tick()
        decide = [c[1]["approval_id"] for c in gw.calls
                  if c[0] == "egress.approval.decide"]
        self.assertEqual(decide, ["a1"])
        self.assertEqual(b.approvals_rows, [])

    def test_poll_failure_keeps_chat_online(self):
        b, gw, clock, events = make()
        gw.fail = GatewayError(501, "sentinel unavailable")
        b.poll_approvals()
        self.assertIsNone(b.reconnect_at)
        self.assertEqual(b.approval_failures, 1)
        self.assertGreater(b.next_approvals, clock.t + b.approval_poll)
        self.assertEqual([e for e in events if e[0] == "approvals"], [])

    def test_transient_failure_backs_off_then_recovers(self):
        b, gw, clock, events = make()
        gw.fail = GatewayError(500, "boom")
        b.poll_approvals()
        self.assertEqual(b.approval_failures, 1)
        self.assertGreater(b.next_approvals - clock.t, b.approval_poll)
        gw.fail = None
        gw.approvals = {"pending_approvals": [
            {"approval_id": "a1", "status": "pending", "host": "h", "requested_at_ms": 1}]}
        b.poll_approvals()
        self.assertEqual(b.approval_failures, 0)
        self.assertEqual(events[-2][0], "approvals")
        self.assertEqual(events[-2][1]["pending"][0]["id"], "a1")
        self.assertEqual(events[-1][1]["activity"], "approval")

    def test_known_deadlines_expire_in_backoff_and_offline(self):
        for disconnect in (False, True):
            with self.subTest(disconnect=disconnect), patch("muse_cli.bridge.time.time", return_value=1000) as wall:
                b, gw, clock, events = make()
                gw.approvals = {"pending_approvals": [
                    {"approval_id": "expiring", "request_expires_at_ms": 1_003_000},
                    {"approval_id": "later", "request_expires_at_ms": 1_020_000},
                    {"approval_id": "no-deadline"},
                ]}
                b.poll_approvals()
                gw.fail = GatewayError(501, "sentinel unavailable")
                b.poll_approvals()
                if disconnect:
                    b.drop_gw()
                    b.reconnect_at = clock.t + 10
                sentinel_calls = gw.calls[:]
                # Isolate expiry from the other pollers due by then.
                b.next_sessions = b.next_poll = b.next_unread = clock.t + 60
                clock.t += 3
                wall.return_value += 3
                b.tick()
                self.assertEqual(events[-2][0], "approvals")
                self.assertEqual([r["id"] for r in events[-2][1]["pending"]], ["later", "no-deadline"])
                self.assertEqual(events[-1][1]["pending_approvals"], 2)
                self.assertEqual(gw.calls, sentinel_calls)

    def test_expired_decision_is_not_sent_even_before_tick(self):
        with patch("muse_cli.bridge.time.time", return_value=1000) as wall:
            b, gw, _, _ = make()
            gw.approvals = {"pending_approvals": [
                {"approval_id": "expiring", "request_expires_at_ms": 1_001_000},
            ]}
            b.poll_approvals()
            wall.return_value += 1
            with self.assertRaises(GatewayError):
                b.m_approval_decide({"id": "expiring", "decision": "deny"})
            self.assertNotIn("egress.approval.decide", [method for method, _ in gw.calls])

    def test_server_options_are_preserved(self):
        now = 10_000
        rows = bridge.normalize_approvals({"pending": [
            {"approval_id": "c1", "status": "pending", "action_label": "Post a GitHub issue comment",
             "decision_options": ["allow", "deny"]}]}, now)
        self.assertEqual([o["kind"] for o in rows[0]["options"]], ["allow", "deny"])
        self.assertEqual(rows[0]["action"], "Post a GitHub issue comment")
        only_allow = bridge.normalize_approvals({"pending": [
            {"approval_id": "c2", "status": "pending", "decision_options": ["allow"]}]}, now)
        self.assertEqual([o["kind"] for o in only_allow[0]["options"]], ["allow"])
        no_options = bridge.normalize_approvals({"pending": [
            {"approval_id": "c3", "status": "pending"}]}, now)
        self.assertEqual([o["kind"] for o in no_options[0]["options"]], ["allow_once", "deny"])

    def test_explicit_empty_decision_options_stays_empty(self):
        row = bridge.approval_row({"approval_id": "empty", "decision_options": []}, 10_000)
        self.assertEqual(row["options"], [])

    def test_display_card_fields(self):
        now = 10_000
        item = {
            "approval_id": "g1", "status": "pending",
            "display": {
                "action_description": "Post a GitHub issue comment",
                "short_explanation": "Muse wants to add an \"eyes\" reaction to issue 1.",
                "permission_question": {"text": "Allow {assistant} to perform this action on your GitHub account?"},
                "request_preview_document": {"blocks": [{"rows": [
                    {"label": "Action", "value": "Post a GitHub issue comment"},
                    {"label": "Account", "value": "example-account"}]}]},
                "display_name": "GitHub",
            },
            "decision_options": [
                {"kind": "allow_once", "label": {"kind": "allow"}, "label_text": "Allow"},
                {"kind": "deny", "label": {"kind": "deny_for_this_task"}, "label_text": "Deny"},
            ],
        }
        row = bridge.normalize_approvals({"pending_approvals": [item]}, now)[0]
        self.assertEqual(row["title"], "Allow Muse to perform this action on your GitHub account?")
        self.assertEqual(row["action"], "Post a GitHub issue comment")
        self.assertEqual(row["summary"], "Muse wants to add an \"eyes\" reaction to issue 1.")
        self.assertEqual(row["details"], [{"label": "Action", "value": "Post a GitHub issue comment"},
                                          {"label": "Account", "value": "example-account"}])
        self.assertEqual([o["kind"] for o in row["options"]], ["allow_once", "deny"])

    def test_scoped_option_keeps_scope(self):
        now = 10_000
        row = bridge.normalize_approvals({"pending": [{
            "approval_id": "n1", "status": "pending",
            "decision_options": [
                {"kind": "allow_once", "label_text": "Allow"},
                {"kind": "allow_always_scoped", "label": {"kind": "allow_always_scoped", "scope": "destination_domain"},
                 "label_text": "Always allow this site"},
                {"kind": "allow_always_scoped", "scope": "account", "label_text": "Always allow this account"},
                {"kind": "allow_always_scoped", "scope": "destination_domain"},
                {"kind": "deny", "label_text": "Deny"}]}]}, now)[0]
        self.assertEqual(row["options"][1], {"kind": "allow_always_scoped",
                                             "label": "Always allow this site",
                                             "scope": "destination_domain"})
        self.assertEqual([o["scope"] for o in row["options"]], [None, "destination_domain", "account", None])

    def test_scoped_decision_includes_scope(self):
        b, gw, clock, events = make()
        gw.approvals = {"pending": [{"approval_id": "a1", "decision_options": [
            {"kind": "allow_always_scoped", "scope": "destination_domain"},
            {"kind": "allow_always_scoped", "scope": "account"},
        ]}]}
        b.poll_approvals()
        b.m_approval_decide({"id": "a1", "decision": "allow_always_scoped",
                             "scope": "account"})
        decide = [c for c in gw.calls if c[0] == "egress.approval.decide"][0][1]
        self.assertEqual(decide["always_scope"], "account")

    def test_queued_decision_cannot_use_old_revision_or_unoffered_scope(self):
        b, gw, _, _ = make()
        gw.approvals = {"pending": [{"approval_id": "a1", "message_revision": 2,
                                    "decision_options": [{"kind": "allow_always_scoped", "scope": "site"}]}]}
        b.poll_approvals()
        for rev, scope in [(1, "site"), (2, "account")]:
            with self.subTest(rev=rev, scope=scope), self.assertRaises(GatewayError):
                b.m_approval_decide({"id": "a1", "decision": "allow_always_scoped",
                                     "revision": rev, "scope": scope})
        self.assertNotIn("egress.approval.decide", [method for method, _ in gw.calls])

    def test_empty_decision_rejected(self):
        b, gw, clock, events = make()
        with self.assertRaises(bridge.BadRequest):
            b.m_approval_decide({"id": "a1", "decision": ""})


class SendRetryTest(unittest.TestCase):
    """Transient WS death on send: reconnect + retry, never duplicate."""

    def backend(self, gateways):
        events, clock = [], Clock()
        queue = list(gateways)
        b = bridge.Backend(lambda n, d: events.append((n, d)), clock=clock,
                           connect=lambda cfg: queue.pop(0),
                           cfg={"node_id": "n1", "cookies_file": "x"})
        st = {"session_id": None, "title": "main chat"}
        b.load_state = lambda: dict(st)
        b.save_state = lambda s: st.update(s)
        b.sleep = lambda _s: None
        return b, events

    def test_recv_timeout_reconnects_and_retries(self):
        gw1, gw2 = FakeGW(), FakeGW()
        gw1.events = [ev(1)]
        gw2.events = [ev(1)]
        b, events = self.backend([gw1, gw2])
        b.dispatch("open", {"session_id": None})
        gw1.fail = TransientError()   # WS_RECV died reading the baseline
        out = b.dispatch("send", {"text": "hi"})
        self.assertTrue(out["sent"])
        self.assertEqual([m for m, _ in gw2.opened], ["chat.stream"])
        self.assertIn("Mất kết nối, đang thử lại…",
                      [d.get("text") for n, d in events if n == "log"])

    def test_ambiguous_send_with_echo_is_not_resent(self):
        gw1, gw2 = FakeGW(), FakeGW()
        gw1.events = [ev(1)]
        # The frame landed before the wire died: echo is in history.
        gw2.events = [ev(1), ev(2, role="user", status=None, text="hi")]
        def boom(method, path_params=None, body=None, query=None):
            gw1.opened.append((method, body))
            raise TransientError()
        gw1._open = boom
        b, _ = self.backend([gw1, gw2])
        b.dispatch("open", {"session_id": None})
        out = b.dispatch("send", {"text": "hi"})
        self.assertTrue(out["sent"])
        self.assertEqual(gw2.opened, [])   # no duplicate

    def test_ambiguous_send_without_echo_resends_once(self):
        gw1, gw2 = FakeGW(), FakeGW()
        gw1.events = gw2.events = [ev(1)]
        def boom(method, path_params=None, body=None, query=None):
            raise TransientError()
        gw1._open = boom
        b, _ = self.backend([gw1, gw2])
        b.dispatch("open", {"session_id": None})
        self.assertTrue(b.dispatch("send", {"text": "hi"})["sent"])
        self.assertEqual([m for m, _ in gw2.opened], ["chat.stream"])

    def test_ambiguous_send_unverifiable_asks_user(self):
        gw1, gw2 = FakeGW(), FakeGW()
        gw1.events = [ev(1)]
        gw2.fail = TransientError()
        gw1._open = lambda *a, **k: (_ for _ in ()).throw(TransientError())
        b, _ = self.backend([gw1, gw2])
        b.dispatch("open", {"session_id": None})
        with self.assertRaises(TransientError) as cm:
            b.dispatch("send", {"text": "hi"})
        self.assertIn("kiểm tra transcript", str(cm.exception))

    def test_transient_every_time_gives_clean_error(self):
        gws = [FakeGW() for _ in range(4)]
        for gw in gws:
            gw.events = [ev(1)]
        b, _ = self.backend(gws)
        b.dispatch("open", {"session_id": None})
        for gw in gws:
            gw.fail = TransientError()
        with self.assertRaises(TransientError) as cm:
            b.dispatch("send", {"text": "hi"})
        self.assertIn("Không gửi được sau 2 lần thử", str(cm.exception))
        self.assertNotIn("CurlError", str(cm.exception))

    def test_auth_error_is_not_retried(self):
        gw1, gw2 = FakeGW(), FakeGW()
        gw1.events = [ev(1)]
        b, _ = self.backend([gw1, gw2])
        b.dispatch("open", {"session_id": None})
        gw1.fail = AuthError("expired")
        with self.assertRaises(AuthError):
            b.dispatch("send", {"text": "hi"})
        self.assertEqual(gw2.calls, [])

    def test_poll_transient_drops_and_schedules_reconnect(self):
        b, gw, clock, events = make()
        b.dispatch("open", {"session_id": None})
        gw.fail = TransientError()
        clock.t += 8
        b.tick()
        self.assertIsNone(b._gw)
        self.assertIsNotNone(b.reconnect_at)
        conn = [d for n, d in events if n == "connection"]
        self.assertEqual(conn[-1]["state"], "offline")
        self.assertNotIn("CurlError", conn[-1]["detail"])


class AttachSendTest(unittest.TestCase):
    """Pasted images ride chat.stream as attachment items before the text."""

    PNG = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8Xw8AAwMCAO+ip1sAAAAASUVORK5CYII="

    def backend(self, gw):
        b = bridge.Backend(lambda n, d: None, clock=Clock(),
                           connect=lambda cfg: gw,
                           cfg={"node_id": "n1", "cookies_file": "x"})
        st = {"session_id": None, "title": "main chat"}
        b.load_state = lambda: dict(st)
        b.save_state = lambda s: st.update(s)
        b.sleep = lambda _s: None
        b.dispatch("open", {"session_id": None})
        return b

    def test_image_attachment_items_precede_text(self):
        gw = FakeGW()
        gw.events = [ev(1)]
        b = self.backend(gw)
        out = b.dispatch("send", {"text": "look", "attachments": [
            {"filename": "shot.png", "mime_type": "image/png",
             "data_base64": self.PNG}]})
        self.assertTrue(out["sent"])
        method, body = gw.opened[-1]
        self.assertEqual(method, "chat.stream")
        self.assertEqual(body["items"][0], {"type": "image", "mime_type": "image/png",
                                            "data_base64": self.PNG,
                                            "filename": "shot.png"})
        self.assertEqual(body["items"][1], {"type": "text", "text": "look"})

    def test_image_only_send_needs_no_text(self):
        gw = FakeGW()
        gw.events = [ev(1)]
        b = self.backend(gw)
        out = b.dispatch("send", {"text": "", "attachments": [
            {"mime_type": "image/png", "data_base64": self.PNG}]})
        self.assertTrue(out["sent"])
        self.assertEqual(gw.opened[-1][1]["items"][0]["filename"], "image.png")

    def test_bad_attachments_are_rejected_cleanly(self):
        import base64 as b64
        gw = FakeGW()
        gw.events = [ev(1)]
        b = self.backend(gw)
        big = b64.b64encode(b"x" * (bridge.ATTACH_MAX_BYTES + 1)).decode()
        for params in (
            {"text": "x", "attachments": [{"mime_type": "image/tiff",
                                           "data_base64": self.PNG}]},
            {"text": "x", "attachments": [{"mime_type": "image/png",
                                           "data_base64": "!!!not-base64"}]},
            {"text": "x", "attachments": [{"mime_type": "image/png",
                                           "data_base64": big}]},
            {"text": "x", "attachments": [{"mime_type": "image/png",
                                           "data_base64": self.PNG}] * 5},
            {"text": "", "attachments": []},
        ):
            with self.assertRaises(bridge.BadRequest):
                b.dispatch("send", params)
        self.assertEqual(gw.opened, [])

    def test_bad_attachment_error_names_the_file_and_size(self):
        import base64 as b64
        big = b64.b64encode(b"x" * (bridge.ATTACH_MAX_BYTES + 1024)).decode()
        with self.assertRaises(bridge.BadRequest) as cm:
            bridge._attachments({"attachments": [
                {"filename": "ok.png", "mime_type": "image/png",
                 "data_base64": self.PNG},
                {"filename": "huge.png", "mime_type": "image/png",
                 "data_base64": big}]})
        self.assertIn("huge.png", str(cm.exception))
        self.assertIn("10.0 MB", str(cm.exception))
        with self.assertRaises(bridge.BadRequest) as cm:
            bridge._attachments({"attachments": [
                {"filename": "scan.tiff", "mime_type": "image/tiff",
                 "data_base64": self.PNG}]})
        self.assertIn("scan.tiff", str(cm.exception))


class TransientClassificationTest(unittest.TestCase):
    def test_classification(self):
        from curl_cffi.requests.exceptions import CurlError
        self.assertTrue(is_transient(CurlError("recv", 56)))
        self.assertTrue(is_transient(TimeoutError()))
        self.assertTrue(is_transient(GatewayError(503, "x")))
        self.assertFalse(is_transient(AuthError("x")))
        self.assertFalse(is_transient(GatewayError(403, "x")))
        self.assertFalse(is_transient(GatewayError(500, "x")))

    def test_read_frame_curl_error_is_clean_transient(self):
        import threading as th
        from curl_cffi.requests.exceptions import CurlError
        gw = gateway.Gateway.__new__(gateway.Gateway)
        gw._recv_lock = th.Lock()
        gw._chunks = {}
        gw.dead = False
        class WS:
            def recv(self, timeout=None):
                raise CurlError("Failed to WS_RECV, curl: (56) Recv failure", 56)
        gw.ws = WS()
        with self.assertRaises(TransientError) as cm:
            gw._read_frame()
        self.assertTrue(gw.dead)
        self.assertNotIn("CurlError", str(cm.exception))
        self.assertNotIn("WS_RECV", str(cm.exception))


if __name__ == "__main__":
    unittest.main()


class LiveSubscriptionTest(unittest.TestCase):
    """chat.subscribe agent.status/task.status: the web "is working"."""

    class LiveGW(FakeGW):
        def __init__(self):
            super().__init__()
            self.sub_calls = []
            self.on_record = None
            self.subscribed = threading.Event()
            self.return_first = False

        def subscribe_records(self, method, body=None, on_record=None,
                              stop_event=None):
            self.sub_calls.append((method, body))
            self.on_record = on_record
            self.subscribed.set()
            if self.return_first and len(self.sub_calls) == 1:
                return   # server ended the stream; bridge resubscribes
            stop_event.wait(10)

    def make_live(self):
        gw = self.LiveGW()
        b, gw, clock, events = make(gw)
        b.gw()
        self.assertTrue(gw.subscribed.wait(5))
        events.clear()
        return b, gw, clock, events

    def statuses(self, events):
        return [d for n, d in events if n == "account_status"]

    def test_agent_status_working_then_idle_is_immediate(self):
        b, gw, clock, events = self.make_live()
        try:
            self.assertEqual(gw.sub_calls[0][0], "chat.subscribe")
            self.assertNotIn("session_id", gw.sub_calls[0][1])
            gw.on_record({"event": "agent.status", "seq": 41,
                          "payload": {"activity_code": "working",
                                      "activity_text": "is working"}})
            # No poll/tick needed: the event alone lights the spinner.
            self.assertEqual([d["working"] for d in self.statuses(events)],
                             [True])
            self.assertTrue(b.account_row()["working"])
            self.assertEqual(b.account_row()["activity"], "working")
            gw.on_record({"event": "agent.status", "seq": 42,
                          "payload": {"activity_code": "idle"}})
            self.assertEqual([d["working"] for d in self.statuses(events)],
                             [True, False])
            seqs = [d["status_seq"] for d in self.statuses(events)]
            self.assertEqual(seqs, sorted(seqs))
            self.assertEqual(len(set(seqs)), len(seqs))
        finally:
            b.drop_gw()

    def test_duplicate_delta_record_does_not_resurrect_working(self):
        b, gw, clock, events = self.make_live()
        try:
            gw.on_record({"event": "delta.text_append", "seq": 41,
                          "payload": {"message_seq": 7, "text": "hi"}})
            self.assertTrue(b.account_row()["working"])
            gw.on_record({"event": "agent.status", "seq": 42,
                          "payload": {"activity_code": "idle"}})
            self.assertFalse(b.account_row()["working"])
            # Replay behind the cursor: not new activity.
            gw.on_record({"event": "delta.text_append", "seq": 41,
                          "payload": {"message_seq": 7, "text": "hi"}})
            self.assertFalse(b.account_row()["working"])
            gw.on_record({"event": "delta.text_append", "seq": 43,
                          "payload": {"message_seq": 8, "text": "again"}})
            self.assertTrue(b.account_row()["working"])
        finally:
            b.drop_gw()

    def test_task_status_and_poll_triggers(self):
        b, gw, clock, events = self.make_live()
        try:
            gw.on_record({"event": "task.status",
                          "payload": {"status": "running"}})
            self.assertTrue(b.account_row()["working"])
            gw.on_record({"event": "task.status",
                          "payload": {"status": "completed"}})
            self.assertFalse(b.account_row()["working"])
            b.next_sessions = b.next_approvals = clock.t + 60
            gw.on_record({"event": "sessions.updated",
                          "payload": {"action": "activity"}})
            self.assertLessEqual(b.next_sessions, clock.t)
            gw.on_record({"event": "approvals.snapshot", "payload": {}})
            self.assertLessEqual(b.next_approvals, clock.t)
        finally:
            b.drop_gw()

    def test_resubscribes_with_cursors_after_stream_ends(self):
        gw = self.LiveGW()
        gw.return_first = True
        b, gw, clock, events = make(gw)
        try:
            b.gw()
            deadline = time.time() + 5
            while len(gw.sub_calls) < 2 and time.time() < deadline:
                time.sleep(0.02)
            self.assertEqual(len(gw.sub_calls), 2)
            self.assertIn("after_stream_seq", gw.sub_calls[1][1])
            self.assertIn("after_chat_event_seq", gw.sub_calls[1][1])
        finally:
            b.drop_gw()

    def test_gateway_without_subscription_still_works(self):
        b, gw, clock, events = make()   # FakeGW has no subscribe_records
        b.gw()
        self.assertEqual(b.state[0], "online")
        self.assertFalse(b.account_row()["working"])

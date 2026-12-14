import io
import json
import os
import time
import unittest
from unittest import mock

from muse_cli import bridge, mcp


def rpc(server, method, params=None, rid=1):
    return server.handle({"jsonrpc": "2.0", "id": rid, "method": method,
                          "params": params or {}})


def call(server, name, arguments=None, rid=2):
    reply = rpc(server, "tools/call",
                {"name": name, "arguments": arguments or {}}, rid)
    assert "result" in reply, reply
    return reply["result"]


class DemoMcpTest(unittest.TestCase):
    """The full stack over demo accounts: no network, no login."""

    def setUp(self):
        env = mock.patch.dict(os.environ, {"MUSE_CLI_DEMO_SPEED": "100"})
        env.start()
        self.addCleanup(env.stop)
        self.sup = bridge.make_backend(True, lambda name, data: None)
        self.addCleanup(self.sup.close)
        self.server = mcp.McpServer(self.sup, poll_seconds=0.05)

    def test_initialize_and_tools_list(self):
        reply = rpc(self.server, "initialize",
                    {"protocolVersion": "2025-06-18",
                     "capabilities": {},
                     "clientInfo": {"name": "test", "version": "1"}})
        result = reply["result"]
        self.assertEqual(result["protocolVersion"], "2025-06-18")
        self.assertEqual(result["serverInfo"]["name"], "muse-cli")
        self.assertIn("tools", result["capabilities"])
        # Unknown version: answer with our newest, client decides.
        reply = rpc(self.server, "initialize",
                    {"protocolVersion": "1999-01-01"})
        self.assertEqual(reply["result"]["protocolVersion"],
                         mcp.PROTOCOL_VERSIONS[0])
        self.assertIsNone(self.server.handle(
            {"jsonrpc": "2.0", "method": "notifications/initialized"}))
        self.assertEqual(rpc(self.server, "ping")["result"], {})

        tools = rpc(self.server, "tools/list")["result"]["tools"]
        names = [t["name"] for t in tools]
        self.assertEqual(names, [
            "muse_status", "muse_accounts", "muse_sync_chrome",
            "muse_chats", "muse_history", "muse_send", "muse_wait_reply",
            "muse_new_chat", "muse_approvals", "muse_approval_decide",
            "muse_usage", "muse_board", "muse_task_update"])
        for tool in tools:
            self.assertEqual(tool["inputSchema"]["type"], "object")
            self.assertFalse(tool["inputSchema"]["additionalProperties"])
            self.assertTrue(tool["description"])

    def test_status_accounts_and_label_resolution(self):
        result = call(self.server, "muse_status")
        self.assertFalse(result["isError"])
        structured = result["structuredContent"]
        self.assertEqual(structured["totals"]["accounts"], 4)
        self.assertIn("Personal", result["content"][0]["text"])

        # Label, case-insensitive, resolves like the id does.
        chats = call(self.server, "muse_chats", {"account": "work"})
        self.assertFalse(chats["isError"])
        titles = [c["title"] for c in chats["structuredContent"]["chats"]]
        self.assertIn("Main chat", titles)

        history = call(self.server, "muse_history",
                       {"account": "Personal", "limit": 5})
        messages = history["structuredContent"]["messages"]
        self.assertTrue(messages)
        self.assertIn("seq", messages[-1])

    def test_status_working_totals_and_summary(self):
        deadline = time.time() + 5
        while True:
            result = call(self.server, "muse_status")
            structured = result["structuredContent"]
            if structured["totals"]["idle"] == 1 \
                    and structured["totals"]["online"] == 3:
                break
            self.assertLess(time.time(), deadline, structured)
            time.sleep(0.02)
        totals = structured["totals"]
        self.assertEqual(
            {k: totals[k] for k in ("working", "thinking",
                                    "approval_accounts", "approvals",
                                    "idle")},
            {"working": 1, "thinking": 1, "approval_accounts": 1,
             "approvals": 6, "idle": 1})
        rows = {r["id"]: r for r in structured["accounts"]}
        self.assertEqual(rows["personal"]["activity"], "idle")
        self.assertEqual(rows["work"]["activity"], "approval")
        self.assertEqual(rows["work"]["pending_approvals"], 6)
        self.assertTrue(rows["research"]["working"])
        self.assertEqual(rows["research"]["activity_label"], "working")
        self.assertIsNotNone(rows["research"]["working_since"])
        self.assertIsNotNone(rows["research"]["last_activity_at"])
        text = result["content"][0]["text"]
        self.assertIn("1 working · 1 approval · 1 idle", text)
        self.assertIn("Personal (personal): online, idle", text)
        self.assertIn("Work (work): online, waiting approval", text)
        self.assertIn("Research (research): online, working 2m", text)

        accounts = call(self.server, "muse_accounts")
        self.assertEqual(accounts["structuredContent"]["totals"]["working"], 1)
        self.assertIn("working 2m", accounts["content"][0]["text"])
        self.assertIn("waiting approval", accounts["content"][0]["text"])

    def test_unknown_account_is_tool_error(self):
        result = call(self.server, "muse_chats", {"account": "nope"})
        self.assertTrue(result["isError"])
        self.assertIn("unknown account 'nope'",
                      result["content"][0]["text"])
        self.assertIn("personal", result["content"][0]["text"])

    def test_send_waits_for_reply(self):
        result = call(self.server, "muse_send", {
            "account": "Personal", "text": "hello there",
            "wait_reply_seconds": 30})
        self.assertFalse(result["isError"], result)
        structured = result["structuredContent"]
        self.assertTrue(structured["sent"])
        self.assertFalse(structured["timed_out"])
        self.assertEqual(structured["reply"]["role"], "assistant")
        self.assertTrue(structured["reply"]["text"])
        self.assertIn("replied", result["content"][0]["text"])

    def test_send_without_wait_then_wait_reply(self):
        sent = call(self.server, "muse_send", {
            "account": "research", "text": "plan my week"})
        structured = sent["structuredContent"]
        self.assertTrue(structured["sent"])
        waited = call(self.server, "muse_wait_reply", {
            "account": "Research", "timeout_seconds": 30,
            "after_seq": structured["after_seq"]})
        self.assertFalse(waited["structuredContent"]["timed_out"])
        self.assertTrue(waited["structuredContent"]["reply"]["text"])

    def test_new_chat_then_send_there(self):
        created = call(self.server, "muse_new_chat", {
            "account": "personal", "title": "MCP scratch"})
        chat = created["structuredContent"]["chat"]
        self.assertTrue(chat["session_id"])
        sent = call(self.server, "muse_send", {
            "account": "personal", "chat": chat["session_id"],
            "text": "hi from MCP", "wait_reply_seconds": 30})
        self.assertFalse(sent["structuredContent"]["timed_out"])

    def test_approvals_and_decide(self):
        result = call(self.server, "muse_approvals")
        pending = result["structuredContent"]["pending"]
        self.assertEqual(len(pending), 6)
        self.assertEqual(pending[0]["account_id"], "work")
        decided = call(self.server, "muse_approval_decide", {
            "account": "Work", "approval_id": pending[0]["id"],
            "decision": "deny"})
        self.assertFalse(decided["isError"], decided)
        self.assertEqual(decided["structuredContent"]["option"]["kind"],
                         "deny")
        again = call(self.server, "muse_approvals", {"account": "work"})
        self.assertEqual(len(again["structuredContent"]["pending"]), 5)
        self.assertNotIn(pending[0]["id"],
                         [r["id"] for r in
                          again["structuredContent"]["pending"]])

    def test_usage_all_accounts(self):
        result = call(self.server, "muse_usage")
        rows = result["structuredContent"]["usage"]
        self.assertEqual(len(rows), 4)
        by_id = {r["account_id"]: r for r in rows}
        self.assertEqual(by_id["personal"]["usage"]["percent_used"], 28)
        self.assertIsNone(by_id["work"]["usage"]["percent_used"])

    def test_usage_quota_unknown_is_not_unlimited(self):
        sup = mock.Mock()

        def dispatch(method, params=None):
            if method == "accounts":
                return {"accounts": [{"id": "re", "label": "RE game"}],
                        "active_account_id": "re"}
            return {"account_id": "re", "label": "RE game",
                    "usage": {"plan": "Muse Free", "percent_used": None,
                              "quota_known": False},
                    "error": "quota unknown in usage response",
                    "error_code": "quota_unknown", "error_status": 200,
                    "error_stage": "quota", "error_reason": "retry",
                    "diagnostics": {"has_hatch_sess": True}}

        sup.dispatch.side_effect = dispatch
        result = call(mcp.McpServer(sup), "muse_usage")
        row = result["structuredContent"]["usage"][0]
        self.assertEqual(row["error_code"], "quota_unknown")
        self.assertEqual(row["error_stage"], "quota")
        self.assertIn("quota unavailable", result["content"][0]["text"])
        self.assertNotIn("unlimited", result["content"][0]["text"])

    def test_sync_chrome_refuses_demo(self):
        result = call(self.server, "muse_sync_chrome", {"dry_run": True})
        self.assertTrue(result["isError"])
        self.assertIn("demo", result["content"][0]["text"])

    def test_no_secret_keys_anywhere(self):
        for name, args in (("muse_status", {}), ("muse_accounts", {}),
                           ("muse_usage", {}), ("muse_approvals", {})):
            blob = json.dumps(call(self.server, name, args))
            for secret in ("hatch_sess", "cookies_file", "access_token"):
                self.assertNotIn(secret, blob)


class StatusSummaryTest(unittest.TestCase):
    def server(self, rows):
        sup = mock.Mock()
        sup.dispatch.return_value = {"accounts": rows,
                                     "active_account_id": rows[0]["id"]}
        return mcp.McpServer(sup, wall=lambda: 1_800_000_000.0)

    def test_totals_and_activity_lines(self):
        now_ms = 1_800_000_000_000
        rows = [
            {"id": "a", "label": "A", "status": "signed_in",
             "connection": "online", "working": True, "thinking": True,
             "working_since": now_ms - 125_000, "activity": "tool",
             "activity_label": "running tool", "pending_approvals": 0,
             "approvals": 0, "unread": 1},
            {"id": "b", "label": "B", "status": "signed_in",
             "connection": "online", "working": True, "thinking": True,
             "working_since": now_ms - 65_000, "activity": "approval",
             "activity_label": "waiting approval", "pending_approvals": 2,
             "approvals": 2, "unread": 0},
            {"id": "c", "label": "C", "status": "signed_in",
             "connection": "online", "working": False, "thinking": False,
             "working_since": None, "activity": "idle",
             "activity_label": "idle", "pending_approvals": 0,
             "approvals": 0, "unread": 0},
            {"id": "d", "label": "D", "status": "signed_out",
             "connection": "auth_needed", "working": False,
             "thinking": False, "working_since": None, "activity": "auth",
             "activity_label": "sign-in needed", "pending_approvals": 0,
             "approvals": 0, "unread": 3},
        ]
        structured, summary = self.server(rows).call_tool("muse_status", {})
        self.assertEqual(structured["totals"]["working"], 2)
        self.assertEqual(structured["totals"]["thinking"], 2)
        self.assertEqual(structured["totals"]["approval_accounts"], 1)
        self.assertEqual(structured["totals"]["approvals"], 2)
        self.assertEqual(structured["totals"]["idle"], 1)
        self.assertIn("2 working · 1 approval · 1 idle", summary)
        self.assertIn("A (a): online, running tool 2m, unread 1", summary)
        self.assertIn("B (b): online, waiting approval 1m", summary)
        self.assertIn("C (c): online, idle", summary)
        self.assertIn("D (d): auth_needed, sign-in needed", summary)
        structured, summary = self.server(rows).call_tool("muse_accounts", {})
        self.assertEqual(structured["accounts"][0]["activity"], "tool")
        self.assertIn("A (a, signed_in): online, running tool 2m", summary)

    def test_legacy_rows_still_summarize(self):
        rows = [{"id": "old", "label": "Old", "status": "signed_in",
                 "connection": "online", "thinking": True, "approvals": 1,
                 "unread": 0}]
        structured, summary = self.server(rows).call_tool("muse_status", {})
        self.assertEqual(structured["totals"]["working"], 1)
        self.assertEqual(structured["totals"]["approval_accounts"], 1)
        self.assertIn("waiting approval", summary)


class ProtocolTest(unittest.TestCase):
    def setUp(self):
        self.server = mcp.McpServer(mock.Mock())

    def test_bad_requests(self):
        self.assertEqual(self.server.handle({"nope": 1})["error"]["code"],
                         -32600)
        self.assertEqual(rpc(self.server, "bogus/method")["error"]["code"],
                         -32601)
        reply = rpc(self.server, "tools/call", {"name": "bogus"})
        self.assertEqual(reply["error"]["code"], -32602)

    def test_stdio_round_trip(self):
        env = mock.patch.dict(os.environ, {"MUSE_CLI_DEMO_SPEED": "100"})
        env.start()
        self.addCleanup(env.stop)
        sup = bridge.make_backend(True, lambda name, data: None)
        self.addCleanup(sup.close)
        lines = "\n".join(json.dumps(m) for m in [
            {"jsonrpc": "2.0", "id": 1, "method": "initialize",
             "params": {"protocolVersion": "2025-03-26"}},
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/call",
             "params": {"name": "muse_accounts", "arguments": {}}},
            {"jsonrpc": "2.0", "id": 3, "method": "ping"},
        ]) + "\nnot json\n"
        out = io.StringIO()
        mcp.serve(mcp.McpServer(sup, poll_seconds=0.05),
                  io.StringIO(lines), out)
        replies = [json.loads(line) for line in out.getvalue().splitlines()]
        by_id = {r.get("id"): r for r in replies}
        self.assertEqual(by_id[1]["result"]["protocolVersion"],
                         "2025-03-26")
        self.assertFalse(by_id[2]["result"]["isError"])
        self.assertEqual(by_id[3]["result"], {})
        self.assertEqual(by_id[None]["error"]["code"], -32700)


if __name__ == "__main__":
    unittest.main()

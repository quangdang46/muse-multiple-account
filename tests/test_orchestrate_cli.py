"""Orchestrator CLI + MCP board tools.

The board/watchdog live in muse_cli.orchestrator (a parallel scope).
When that module exists these tests use the real Board against a temp
CONFIG_DIR; until then a contract-faithful fake board is injected into
sys.modules so the CLI/MCP layer is still fully exercised. Either way
no network and no real account is touched: `task add --new-chat` and
`run` go through patched seams.
"""
import contextlib
import io
import json
import os
import sys
import tempfile
import types
import unittest
from unittest import mock

from muse_cli import cli, mcp


class FakeBoardError(Exception):
    pass


class FakeBoard:
    """Contract subset of orchestrator.Board.

    Persists to <config_dir>/orchestrator.json when a config dir (or a
    path) is given, so separate Board(CONFIG_DIR) constructions in
    successive CLI commands share state like the real board; with
    neither it is purely in-memory (the demo seed).
    """

    def __init__(self, config_dir=None, path=None, clock=None):
        self.path = path or (os.path.join(config_dir, "orchestrator.json")
                             if config_dir else None)
        self.state = {"paused": False, "orchestrator_account": None,
                      "orchestrator_session_id": None, "goals": [],
                      "tasks": [], "inbox": []}
        if self.path and os.path.exists(self.path):
            with open(self.path) as fh:
                self.state.update(json.load(fh))

    def _save(self):
        if self.path:
            os.makedirs(os.path.dirname(self.path), exist_ok=True)
            with open(self.path, "w") as fh:
                json.dump(self.state, fh)

    def add_goal(self, title, objective, done_criteria="",
                 orchestrator_account=None, budget=None):
        goal = {"id": f"goal-{len(self.state['goals']) + 1}",
                "title": title, "objective": objective,
                "done_criteria": done_criteria, "status": "pursuing",
                "budget": {"max_nudges": None, "max_rounds": None,
                           "max_minutes": None, "quota_percent": None,
                           **(budget or {})},
                "usage": {"nudges": 0, "rounds": 0, "started_at": None},
                "orchestrator_account": orchestrator_account,
                "created_at": "t", "updated_at": "t",
                "closed_at": None, "close_reason": None}
        self.state["goals"].append(goal)
        self._save()
        return dict(goal)

    def get_goal(self, goal_id):
        for goal in self.state["goals"]:
            if goal["id"] == goal_id:
                return dict(goal)
        raise FakeBoardError(f"unknown goal '{goal_id}'")

    def list_goals(self, status=None):
        return [dict(g) for g in self.state["goals"]
                if status is None or g["status"] == status]

    def set_goal_status(self, goal_id, status, reason=None):
        self.get_goal(goal_id)
        for goal in self.state["goals"]:
            if goal["id"] == goal_id:
                goal["status"] = status
                goal["close_reason"] = reason
                self._save()
                return dict(goal)

    def add_task(self, goal_id, account_id, session_id, title):
        self.get_goal(goal_id)
        if not session_id:
            raise FakeBoardError("a task needs a session_id")
        task = {"id": f"task-{len(self.state['tasks']) + 1}",
                "goal_id": goal_id, "account_id": account_id,
                "session_id": session_id, "title": title,
                "status": "open", "evidence": None, "note": None,
                "nudge_count": 0, "last_nudge_at": None,
                "last_activity_at": None, "last_seen_seq": None,
                "created_at": "t", "updated_at": "t", "closed_at": None}
        self.state["tasks"].append(task)
        self._save()
        return dict(task)

    def get_task(self, task_id):
        for task in self.state["tasks"]:
            if task["id"] == task_id:
                return dict(task)
        raise FakeBoardError(f"unknown task '{task_id}'")

    def list_tasks(self, goal_id=None, open_only=False):
        return [dict(t) for t in self.state["tasks"]
                if (goal_id is None or t["goal_id"] == goal_id)
                and (not open_only
                     or t["status"] not in ("done", "failed"))]

    def update_task(self, task_id, **fields):
        self.get_task(task_id)
        for task in self.state["tasks"]:
            if task["id"] == task_id:
                task.update(fields)
                self._save()
                return dict(task)

    def close_task(self, task_id, evidence, status="done"):
        if not evidence or not str(evidence).strip():
            raise FakeBoardError("closing a task requires evidence")
        return self.update_task(task_id, status=status,
                                evidence=evidence, closed_at="t")

    def add_inbox(self, kind, text, goal_id=None, task_id=None,
                  account_id=None, approval_id=None):
        item = {"id": f"inbox-{len(self.state['inbox']) + 1}",
                "kind": kind, "text": text, "goal_id": goal_id,
                "task_id": task_id, "account_id": account_id,
                "approval_id": approval_id, "resolved": False}
        self.state["inbox"].append(item)
        self._save()
        return dict(item)

    def list_inbox(self, unresolved_only=True):
        return [dict(i) for i in self.state["inbox"]
                if not unresolved_only or not i["resolved"]]

    def resolve_inbox(self, item_id):
        for item in self.state["inbox"]:
            if item["id"] == item_id:
                item["resolved"] = True
        self._save()

    def set_paused(self, paused):
        self.state["paused"] = bool(paused)
        self._save()

    def set_orchestrator(self, account_id, session_id=None):
        self.state["orchestrator_account"] = account_id
        self.state["orchestrator_session_id"] = session_id
        self._save()

    def public(self):
        return {"paused": self.state["paused"],
                "orchestrator_account": self.state["orchestrator_account"],
                "orchestrator_session_id":
                    self.state["orchestrator_session_id"],
                "goals": self.list_goals(), "tasks": self.list_tasks(),
                "inbox": self.list_inbox()}

    def snapshot(self, events):
        return {**self.public(),
                "tasks": self.list_tasks(open_only=True),
                "events": events}


class FakeWatchdog:
    instances = []

    def __init__(self, supervisor, board, dry_run=False,
                 idle_seconds=1800, reply_timeout=300, clock=None,
                 sleep=None):
        self.supervisor = supervisor
        self.board = board
        self.dry_run = dry_run
        self.idle_seconds = idle_seconds
        FakeWatchdog.instances.append(self)

    def tick(self):
        return {"paused": False, "dry_run": self.dry_run, "events": [],
                "actions_executed": [], "actions_blocked": [],
                "errors": [], "decision_round": False}

    def run(self, interval=60, once=False):
        if once:
            return self.tick()


def _fake_orchestrator_module():
    module = types.ModuleType("muse_cli.orchestrator")
    module.Board = FakeBoard
    module.BoardError = FakeBoardError
    module.Watchdog = FakeWatchdog
    return module


def _real_orchestrator():
    try:
        from muse_cli import orchestrator
    except ImportError:
        return None
    return orchestrator if hasattr(orchestrator, "Board") else None


class OrchestrateCliTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        config = mock.patch.object(cli, "CONFIG_DIR", self.tmp.name)
        config.start()
        self.addCleanup(config.stop)
        # Registry with an orchestrator and two workers.
        accounts = [{"id": name, "label": name.title(),
                     "path": "." if name == "default"
                     else os.path.join("accounts", name)}
                    for name in ("default", "work", "research")]
        with open(os.path.join(self.tmp.name, "accounts.json"), "w") as fh:
            json.dump({"version": 1, "active_account": "default",
                       "accounts": accounts}, fh)
        if _real_orchestrator() is None:
            fake = mock.patch.dict(
                sys.modules,
                {"muse_cli.orchestrator": _fake_orchestrator_module()})
            fake.start()
            self.addCleanup(fake.stop)

    def run_cli(self, argv):
        """Parse + dispatch like main(), capturing stdout JSON."""
        args = cli.build_parser().parse_args(argv)
        stdout, stderr = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(stdout), \
                contextlib.redirect_stderr(stderr):
            args.fn(args)
        return json.loads(stdout.getvalue()), stderr.getvalue()

    def run_cli_error(self, argv):
        args = cli.build_parser().parse_args(argv)
        stdout, stderr = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(stdout), \
                contextlib.redirect_stderr(stderr):
            with self.assertRaises(SystemExit) as caught:
                args.fn(args)
        self.assertEqual(caught.exception.code, 2)
        return stderr.getvalue()

    def add_goal(self, *extra):
        goal, _ = self.run_cli(
            ["orchestrate", "goal", "add", "--title", "Ship it",
             "--objective", "Research and draft", *extra])
        return goal

    def test_help_lists_subcommands_and_examples(self):
        stdout = io.StringIO()
        with contextlib.redirect_stdout(stdout):
            with self.assertRaises(SystemExit) as caught:
                cli.build_parser().parse_args(["orchestrate", "--help"])
        self.assertEqual(caught.exception.code, 0)
        help_text = stdout.getvalue()
        for word in ("goal", "task", "status", "pause", "resume", "run",
                     "examples:", "muse orchestrate goal add",
                     "--new-chat", "kill switch"):
            self.assertIn(word, help_text)

    def test_parser_shapes(self):
        parser = cli.build_parser()
        args = parser.parse_args(
            ["orchestrate", "goal", "add", "--title", "T",
             "--objective", "O", "--criteria", "C",
             "--orchestrator", "default", "--max-nudges", "5",
             "--max-rounds", "3", "--max-minutes", "60", "--quota", "80"])
        self.assertEqual(args.fn, cli.cmd_orchestrate_goal_add)
        self.assertEqual((args.max_nudges, args.quota), (5, 80))
        args = parser.parse_args(
            ["orchestrate", "run", "--dry-run", "--once",
             "--interval", "15", "--idle-minutes", "10"])
        self.assertEqual(args.fn, cli.cmd_orchestrate_run)
        self.assertTrue(args.dry_run and args.once)
        self.assertEqual((args.interval, args.idle_minutes), (15, 10))
        # --session and --new-chat are mutually exclusive.
        with contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit):
                parser.parse_args(
                    ["orchestrate", "task", "add", "--goal", "g",
                     "--account", "work", "--title", "T",
                     "--session", "s", "--new-chat"])

    def test_goal_add_list_show_pause_resume(self):
        goal = self.add_goal("--criteria", "Doc linked",
                             "--orchestrator", "default",
                             "--max-nudges", "40", "--quota", "80")
        self.assertEqual(goal["status"], "pursuing")
        self.assertEqual(goal["orchestrator_account"], "default")
        self.assertEqual(goal["budget"]["max_nudges"], 40)
        self.assertEqual(goal["budget"]["quota_percent"], 80)

        listed, _ = self.run_cli(["orchestrate", "goal", "list"])
        self.assertEqual(len(listed["goals"]), 1)
        self.assertEqual(listed["goals"][0]["open_tasks"], 0)
        self.assertEqual(listed["goals"][0]["done_tasks"], 0)
        listed, _ = self.run_cli(
            ["orchestrate", "goal", "list", "--status", "paused"])
        self.assertEqual(listed["goals"], [])

        shown, _ = self.run_cli(["orchestrate", "goal", "show", goal["id"]])
        self.assertEqual(shown["goal"]["id"], goal["id"])
        self.assertEqual(shown["tasks"], [])

        paused, _ = self.run_cli(
            ["orchestrate", "goal", "pause", goal["id"]])
        self.assertEqual(paused["status"], "paused")
        resumed, _ = self.run_cli(
            ["orchestrate", "goal", "resume", goal["id"]])
        self.assertEqual(resumed["status"], "pursuing")

    def test_goal_add_unknown_orchestrator_is_clear_error(self):
        err = self.run_cli_error(
            ["orchestrate", "goal", "add", "--title", "T",
             "--objective", "O", "--orchestrator", "nope"])
        self.assertIn("unknown orchestrator account 'nope'", err)
        self.assertIn("work", err)  # known ids are listed

    def test_task_add_requires_session_or_new_chat(self):
        goal = self.add_goal()
        err = self.run_cli_error(
            ["orchestrate", "task", "add", "--goal", goal["id"],
             "--account", "work", "--title", "Draft"])
        self.assertIn("--session", err)
        self.assertIn("--new-chat", err)
        self.assertIn("main chat", err)

    def test_task_add_session_list_and_close(self):
        goal = self.add_goal("--orchestrator", "default")
        task, _ = self.run_cli(
            ["orchestrate", "task", "add", "--goal", goal["id"],
             "--account", "work", "--title", "Draft",
             "--session", "sess-1"])
        self.assertEqual(task["account_id"], "work")
        self.assertEqual(task["session_id"], "sess-1")
        self.assertEqual(task["status"], "open")

        listed, _ = self.run_cli(
            ["orchestrate", "task", "list", "--goal", goal["id"],
             "--open"])
        self.assertEqual([t["id"] for t in listed["tasks"]], [task["id"]])

        # Closing without evidence is refused at parse time...
        with contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit) as caught:
                cli.build_parser().parse_args(
                    ["orchestrate", "task", "close", task["id"]])
        self.assertEqual(caught.exception.code, 2)
        # ...and when the command is called directly with blank evidence.
        err = self.run_cli_error(
            ["orchestrate", "task", "close", task["id"],
             "--evidence", "  "])
        self.assertIn("evidence", err)

        closed, _ = self.run_cli(
            ["orchestrate", "task", "close", task["id"],
             "--evidence", "Draft linked, seq 42"])
        self.assertEqual(closed["status"], "done")
        self.assertEqual(closed["evidence"], "Draft linked, seq 42")

        listed, _ = self.run_cli(["orchestrate", "task", "list", "--open"])
        self.assertEqual(listed["tasks"], [])
        goals, _ = self.run_cli(["orchestrate", "goal", "list"])
        self.assertEqual(goals["goals"][0]["done_tasks"], 1)

    def test_task_add_new_chat_pins_created_session(self):
        goal = self.add_goal()
        with mock.patch.object(cli, "_orch_new_chat",
                               return_value="sess-new") as new_chat:
            task, _ = self.run_cli(
                ["orchestrate", "task", "add", "--goal", goal["id"],
                 "--account", "research", "--title", "Verify",
                 "--new-chat"])
        new_chat.assert_called_once_with("research", "Verify")
        self.assertEqual(task["session_id"], "sess-new")

    def test_task_add_unknown_account_and_goal(self):
        goal = self.add_goal()
        err = self.run_cli_error(
            ["orchestrate", "task", "add", "--goal", goal["id"],
             "--account", "ghost", "--title", "T", "--session", "s"])
        self.assertIn("unknown worker account 'ghost'", err)
        err = self.run_cli_error(
            ["orchestrate", "task", "add", "--goal", "goal-nope",
             "--account", "work", "--title", "T", "--session", "s"])
        self.assertIn("goal-nope", err)

    def test_status_pause_resume_without_connecting(self):
        goal = self.add_goal("--orchestrator", "default")
        self.run_cli(["orchestrate", "task", "add", "--goal", goal["id"],
                      "--account", "work", "--title", "Draft",
                      "--session", "sess-1"])
        status, _ = self.run_cli(["orchestrate", "status"])
        self.assertFalse(status["paused"])
        self.assertEqual(status["orchestrator_account"], "default")
        self.assertEqual(status["goals"]["pursuing"], 1)
        self.assertEqual(status["open_tasks"], 1)
        self.assertEqual(status["inbox_unresolved"], 0)

        paused, _ = self.run_cli(["orchestrate", "pause"])
        self.assertEqual(paused, {"paused": True})
        status, _ = self.run_cli(["orchestrate", "status"])
        self.assertTrue(status["paused"])
        resumed, _ = self.run_cli(["orchestrate", "resume"])
        self.assertEqual(resumed, {"paused": False})

    def test_run_once_dry_run_reports_and_warns(self):
        # The watchdog is the parallel scope; fake it (and the
        # supervisor) so this never connects to an account.
        FakeWatchdog.instances.clear()
        supervisor = mock.Mock()
        with mock.patch.dict(sys.modules, {
                "muse_cli.orchestrator": _fake_orchestrator_module()}), \
                mock.patch.object(cli, "_orch_supervisor",
                                  return_value=supervisor):
            report, stderr = self.run_cli(
                ["orchestrate", "run", "--dry-run", "--once",
                 "--idle-minutes", "10"])
        self.assertTrue(report["dry_run"])
        self.assertIn("must stay on", stderr)
        watchdog = FakeWatchdog.instances[-1]
        self.assertEqual(watchdog.idle_seconds, 600)
        supervisor.close.assert_called_once()


class OrchestrateMcpTest(unittest.TestCase):
    def setUp(self):
        self.board = FakeBoard()
        goal = self.board.add_goal("Ship it", "Research and draft",
                                   orchestrator_account="default")
        self.board.set_orchestrator("default")
        self.open_task = self.board.add_task(
            goal["id"], "work", "sess-1", "Draft")
        done = self.board.add_task(goal["id"], "research", "sess-2",
                                   "Collect numbers")
        self.board.close_task(done["id"], "Numbers in chat", status="done")
        self.done_task = done
        supervisor = mock.Mock()
        supervisor.demo = False
        self.server = mcp.McpServer(supervisor, board=self.board)

    def test_tools_registered(self):
        names = [t["name"] for t in mcp.TOOLS]
        self.assertEqual(len(names), 13)
        self.assertIn("muse_board", names)
        self.assertIn("muse_task_update", names)
        board_tool = next(t for t in mcp.TOOLS
                          if t["name"] == "muse_board")
        self.assertTrue(board_tool["annotations"]["readOnlyHint"])

    def test_board_returns_open_tasks_only_by_default(self):
        structured, summary = self.server.call_tool("muse_board", {})
        self.assertFalse(structured["paused"])
        self.assertEqual(structured["orchestrator_account"], "default")
        self.assertEqual([t["id"] for t in structured["tasks"]],
                         [self.open_task["id"]])
        self.assertIn("Draft", summary)
        self.assertNotIn("Collect numbers", summary)

        structured, _ = self.server.call_tool(
            "muse_board", {"include_done": True})
        self.assertEqual({t["id"] for t in structured["tasks"]},
                         {self.open_task["id"], self.done_task["id"]})

    def test_board_rejects_bad_args(self):
        with self.assertRaises(mcp.ToolError):
            self.server.call_tool("muse_board", {"include_done": "yes"})
        with self.assertRaises(mcp.ToolError):
            self.server.call_tool("muse_board", {"bogus": True})

    def test_task_update_close_requires_evidence(self):
        with self.assertRaises(mcp.ToolError) as caught:
            self.server.call_tool(
                "muse_task_update",
                {"task_id": self.open_task["id"], "status": "done"})
        self.assertIn("evidence", str(caught.exception))
        # The task is untouched by the refused close.
        self.assertEqual(
            self.board.get_task(self.open_task["id"])["status"], "open")

        structured, summary = self.server.call_tool(
            "muse_task_update",
            {"task_id": self.open_task["id"], "status": "done",
             "evidence": "Draft linked, seq 42"})
        self.assertEqual(structured["task"]["status"], "done")
        self.assertEqual(structured["task"]["evidence"],
                         "Draft linked, seq 42")
        self.assertIn("done", summary)

    def test_task_update_status_and_note(self):
        structured, _ = self.server.call_tool(
            "muse_task_update",
            {"task_id": self.open_task["id"], "status": "blocked",
             "note": "Waiting on data"})
        self.assertEqual(structured["task"]["status"], "blocked")
        self.assertEqual(structured["task"]["note"], "Waiting on data")
        with self.assertRaises(mcp.ToolError):
            self.server.call_tool(
                "muse_task_update",
                {"task_id": self.open_task["id"], "status": "nope"})
        with self.assertRaises(mcp.ToolError):
            self.server.call_tool(
                "muse_task_update", {"task_id": self.open_task["id"]})

    def test_demo_board_is_seeded_in_memory(self):
        supervisor = mock.Mock()
        supervisor.demo = True
        server = mcp.McpServer(supervisor)
        with mock.patch.dict(sys.modules, {
                "muse_cli.orchestrator": _fake_orchestrator_module()}):
            structured, _ = server.call_tool("muse_board", {})
            self.assertEqual(len(structured["goals"]), 1)
            # Open only: the seeded done task stays hidden.
            self.assertEqual(len(structured["tasks"]), 1)
            self.assertEqual(structured["tasks"][0]["status"], "open")
            again, _ = server.call_tool(
                "muse_board", {"include_done": True})
            self.assertEqual(len(again["tasks"]), 2)


if __name__ == "__main__":
    unittest.main()

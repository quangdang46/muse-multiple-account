import json
import os
import stat
import tempfile
import unittest

from muse_cli import bridge, demo
from muse_cli.orchestrator import (Board, BoardError, Watchdog,
                                   decision_prompt, parse_decision)


class Clock:
    def __init__(self, t=1_700_000_000.0):
        self.t = t

    def __call__(self):
        return self.t

    def advance(self, seconds):
        self.t += seconds


class FakeSupervisor:
    """In-memory supervisor: accounts, sessions, approvals, scripted brain."""

    def __init__(self, clock):
        self.clock = clock
        self.rows = {
            "brain": {"id": "brain", "working": False, "activity": "idle",
                      "pending_approvals": 0, "last_activity_at": None},
            "worker": {"id": "worker", "working": False,
                       "activity": "idle", "pending_approvals": 0,
                       "last_activity_at": None},
        }
        self.sessions = {}      # (account, session) -> [messages]
        self.approvals = {}     # account -> [rows]
        self.sent = []          # (account, session, text)
        self.decided = []
        self.calls = []
        self.brain_replies = []  # texts appended when brain is sent to
        self._seq = 0
        self._chat = 0

    def _append(self, account, session, role, text, final=True):
        self._seq += 1
        self.sessions.setdefault((account, session), []).append(
            {"seq": self._seq, "role": role, "text": text, "final": final,
             "at_ms": int(self.clock() * 1000)})
        return self._seq

    def dispatch(self, method, params):
        self.calls.append((method, dict(params)))
        if method == "accounts":
            return {"accounts": [dict(r) for r in self.rows.values()]}
        if method == "open":
            key = (params["account_id"], params["session_id"])
            return {"chat": {"session_id": params["session_id"]},
                    "messages": list(self.sessions.get(key, []))}
        if method == "send":
            account, session = params["account_id"], params["session_id"]
            self.sent.append((account, session, params["text"]))
            self._append(account, session, "user", params["text"])
            if account == "brain" and self.brain_replies:
                self._append(account, session, "assistant",
                             self.brain_replies.pop(0))
            return {"sent": True}
        if method == "new_chat":
            self._chat += 1
            sid = f"chat-{self._chat}"
            self.sessions[(params["account_id"], sid)] = []
            return {"chat": {"session_id": sid, "title": params.get("title")}}
        if method == "approvals":
            return {"pending": list(self.approvals.get(
                params["account_id"], []))}
        if method == "approval_decide":
            self.decided.append(dict(params))
            return {"ok": True}
        if method == "account_usage":
            return {"account_id": params["account_id"],
                    "usage": {"percent_used": 10}, "error": None}
        raise AssertionError(f"unexpected method {method}")


def make_board(clock=None):
    clock = clock or Clock()
    board = Board(path=None, clock=clock)
    board.set_orchestrator("brain")
    return board, clock


def idle_setup(budget=None, idle_seconds=60):
    """Goal + one idle worker task + watchdog ready to tick."""
    clock = Clock()
    board, _ = make_board(clock)
    goal = board.add_goal("Goal", "Do the thing", "Evidence posted",
                          budget=budget)
    task = board.add_task(goal["id"], "worker", "sess-1", "Do it")
    clock.advance(idle_seconds + 10)
    sup = FakeSupervisor(clock)
    dog = Watchdog(sup, board, idle_seconds=idle_seconds,
                   reply_timeout=10, clock=clock,
                   sleep=lambda s: clock.advance(s))
    return board, clock, sup, dog, goal, task


class BoardTest(unittest.TestCase):
    def test_crud_and_public(self):
        board, _ = make_board()
        goal = board.add_goal("G", "Objective", budget={"max_nudges": 5})
        self.assertEqual(goal["id"], "goal-1")
        self.assertEqual(goal["budget"]["max_nudges"], 5)
        self.assertEqual(goal["budget"]["max_rounds"], 50)
        self.assertEqual(goal["orchestrator_account"], "brain")
        task = board.add_task(goal["id"], "worker", "s1", "T")
        self.assertEqual(task["status"], "open")
        board.update_task(task["id"], note="hi", last_seen_seq=3)
        self.assertEqual(board.get_task(task["id"])["note"], "hi")
        with self.assertRaises(BoardError):
            board.update_task(task["id"], evidence="nope")
        with self.assertRaises(BoardError):
            board.add_task("goal-99", "worker", "s1", "T")
        with self.assertRaises(BoardError):
            board.add_goal("G", "O", budget={"max_nudges": 0})
        item = board.add_inbox("ask_user", "Which one?", goal_id=goal["id"])
        again = board.add_inbox("ask_user", "Which one?",
                                goal_id=goal["id"])
        self.assertEqual(item["id"], again["id"])  # deduped
        board.resolve_inbox(item["id"])
        self.assertEqual(board.list_inbox(), [])
        public = board.public()
        self.assertEqual(public["orchestrator_account"], "brain")
        self.assertEqual(len(public["goals"]), 1)

    def test_atomic_save_mode_and_corrupt_load(self):
        with tempfile.TemporaryDirectory() as tmp:
            config = os.path.join(tmp, "cfg")
            board = Board(config)
            goal = board.add_goal("G", "Objective")
            board.add_task(goal["id"], "worker", "s1", "T")
            path = os.path.join(config, "orchestrator.json")
            self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o600)
            self.assertEqual(stat.S_IMODE(os.stat(config).st_mode), 0o700)
            audit = os.path.join(config, "orchestrator-audit.jsonl")
            self.assertEqual(stat.S_IMODE(os.stat(audit).st_mode), 0o600)
            self.assertIn("goal_added", open(audit).read())
            reloaded = Board(config)
            self.assertEqual(reloaded.list_goals()[0]["id"], "goal-1")
            self.assertEqual(reloaded.list_tasks()[0]["id"], "task-1")
            with open(path, "w") as fh:
                fh.write("{not json")
            with self.assertRaises(BoardError):
                Board(config)

    def test_close_task_needs_evidence_and_achieves_goal(self):
        board, _ = make_board()
        goal = board.add_goal("G", "Objective")
        one = board.add_task(goal["id"], "worker", "s1", "One")
        two = board.add_task(goal["id"], "worker", "s2", "Two")
        with self.assertRaises(BoardError):
            board.close_task(one["id"], "  ")
        board.close_task(one["id"], "output posted")
        self.assertEqual(board.get_goal(goal["id"])["status"], "pursuing")
        board.close_task(two["id"], "tests green")
        goal = board.get_goal(goal["id"])
        self.assertEqual(goal["status"], "achieved")
        self.assertEqual(goal["close_reason"], "all tasks done")
        self.assertIsNotNone(goal["closed_at"])

    def test_snapshot_excludes_closed(self):
        board, _ = make_board()
        goal = board.add_goal("G", "Objective")
        open_task = board.add_task(goal["id"], "worker", "s1", "Open")
        done = board.add_task(goal["id"], "worker", "s2", "Done")
        board.close_task(done["id"], "evidence")
        other = board.add_goal("H", "Objective")
        board.add_task(other["id"], "worker", "s3", "Paused task")
        board.set_goal_status(other["id"], "paused")
        snap = board.snapshot([{"type": "worker_idle"}])
        self.assertEqual([g["id"] for g in snap["goals"]], [goal["id"]])
        self.assertEqual([t["id"] for t in snap["open_tasks"]],
                         [open_task["id"]])
        self.assertNotIn("Done", json.dumps(snap))
        prompt = decision_prompt(snap)
        self.assertIn("open_tasks", prompt)
        self.assertIn('{"actions"', prompt)


class ParseDecisionTest(unittest.TestCase):
    def test_fence_and_plain(self):
        actions = parse_decision(
            'Here you go:\n```json\n{"actions":[{"type":"noop"},'
            '{"type":"send_message","task_id":"task-1","text":"go"}]}\n```')
        self.assertEqual([a["type"] for a in actions],
                         ["noop", "send_message"])
        self.assertEqual(parse_decision('{"actions":[]}'), [])

    def test_bad_schema(self):
        for text in ("no json here", '{"actions": {}}',
                     '{"actions":[{"type":"explode"}]}',
                     '{"actions":[{"type":"send_message","task_id":"t"}]}',
                     '{"actions":[{"type":"close_task","task_id":"t",'
                     '"evidence":""}]}',
                     '{"actions":[{"type":"decide_approval",'
                     '"account_id":"a","approval_id":"1",'
                     '"decision":"maybe"}]}'):
            with self.assertRaises(BoardError, msg=text):
                parse_decision(text)


class WatchdogTest(unittest.TestCase):
    def test_idle_event_sends_to_exact_task_session(self):
        board, clock, sup, dog, goal, task = idle_setup()
        sup.brain_replies = [json.dumps({"actions": [
            {"type": "send_message", "task_id": task["id"],
             "text": "Please continue and post evidence."}]})]
        report = dog.tick()
        self.assertTrue(report["decision_round"])
        self.assertEqual([e["type"] for e in report["events"]],
                         ["worker_idle"])
        worker_sends = [s for s in sup.sent if s[0] == "worker"]
        self.assertEqual(worker_sends,
                         [("worker", "sess-1",
                           "Please continue and post evidence.")])
        task = board.get_task(task["id"])
        self.assertEqual(task["nudge_count"], 1)
        self.assertIsNotNone(task["last_nudge_at"])
        self.assertEqual(board.get_goal(goal["id"])["usage"],
                         {"nudges": 1, "rounds": 1,
                          "started_at": goal["usage"]["started_at"]})
        # The prompt the brain saw named only the open task.
        brain_prompt = [s[2] for s in sup.sent if s[0] == "brain"][0]
        self.assertIn(task["id"], brain_prompt)

    def test_no_event_no_orchestrator_call(self):
        clock = Clock()
        board, _ = make_board(clock)
        goal = board.add_goal("G", "Objective")
        board.add_task(goal["id"], "worker", "sess-1", "Fresh task")
        sup = FakeSupervisor(clock)
        sup.rows["worker"]["working"] = True
        dog = Watchdog(sup, board, idle_seconds=60, clock=clock,
                       sleep=lambda s: clock.advance(s))
        report = dog.tick()
        self.assertEqual(report["events"], [])
        self.assertFalse(report["decision_round"])
        self.assertEqual(sup.sent, [])

    def test_kill_switch_and_dry_run_send_nothing(self):
        board, clock, sup, dog, goal, task = idle_setup()
        board.set_paused(True)
        report = dog.tick()
        self.assertTrue(report["paused"])
        self.assertEqual(sup.calls, [])
        board.set_paused(False)
        dry = Watchdog(sup, board, dry_run=True, idle_seconds=60,
                       clock=clock, sleep=lambda s: clock.advance(s))
        report = dry.tick()
        self.assertTrue(report["dry_run"])
        self.assertEqual(report["snapshot"]["open_tasks"][0]["id"],
                         task["id"])
        self.assertEqual(sup.sent, [])

    def test_never_approval_blocked_to_inbox(self):
        board, clock, sup, dog, goal, task = idle_setup()
        sup.rows["worker"]["pending_approvals"] = 1
        sup.approvals["worker"] = [{
            "id": "ap-1", "title": "Delete the production database",
            "action": "delete", "summary": "", "details": [],
            "session_id": "sess-1", "revision": 2,
            "options": [{"kind": "allow_once"}, {"kind": "deny"}]}]
        sup.brain_replies = [json.dumps({"actions": [
            {"type": "decide_approval", "account_id": "worker",
             "approval_id": "ap-1", "decision": "approve"}]})]
        report = dog.tick()
        self.assertEqual(report["events"][0]["type"], "approval_waiting")
        self.assertEqual(report["events"][0]["approvals"][0]["risk"],
                         "never")
        self.assertEqual(sup.decided, [])
        self.assertEqual(len(report["actions_blocked"]), 1)
        inbox = board.list_inbox()
        self.assertEqual(inbox[0]["kind"], "approval")
        self.assertEqual(inbox[0]["approval_id"], "ap-1")
        self.assertEqual(board.get_task(task["id"])["status"],
                         "waiting_approval")

    def test_safe_approval_uses_allow_once(self):
        board, clock, sup, dog, goal, task = idle_setup()
        sup.rows["worker"]["pending_approvals"] = 1
        sup.approvals["worker"] = [{
            "id": "ap-2", "title": "Read the project files",
            "action": "read", "summary": "", "details": [],
            "session_id": "sess-1", "revision": 3,
            "options": [{"kind": "allow_always"}, {"kind": "allow_once"},
                        {"kind": "deny"}]}]
        sup.brain_replies = [json.dumps({"actions": [
            {"type": "decide_approval", "account_id": "worker",
             "approval_id": "ap-2", "decision": "approve"}]})]
        dog.tick()
        self.assertEqual(sup.decided, [{
            "account_id": "worker", "id": "ap-2",
            "decision": "allow_once", "revision": 3}])

    def test_nudge_budget_exhausted_pauses_goal(self):
        board, clock, sup, dog, goal, task = idle_setup(
            budget={"max_nudges": 1})
        sup.brain_replies = [json.dumps({"actions": [
            {"type": "send_message", "task_id": task["id"], "text": "one"},
            {"type": "send_message", "task_id": task["id"],
             "text": "two"}]})]
        report = dog.tick()
        self.assertEqual(len([s for s in sup.sent if s[0] == "worker"]), 1)
        self.assertEqual(len(report["actions_blocked"]), 1)
        self.assertEqual(board.get_goal(goal["id"])["status"],
                         "budget_limited")
        self.assertEqual(board.list_inbox()[0]["kind"], "budget")

    def test_bad_json_twice_asks_user(self):
        board, clock, sup, dog, goal, task = idle_setup()
        sup.brain_replies = ["sure, on it!", "still not json"]
        report = dog.tick()
        self.assertEqual([s for s in sup.sent if s[0] == "worker"], [])
        self.assertEqual(len([s for s in sup.sent if s[0] == "brain"]), 2)
        self.assertTrue(report["errors"])
        self.assertEqual(board.list_inbox()[0]["kind"], "ask_user")

    def test_worker_reply_event_excerpt(self):
        clock = Clock()
        board, _ = make_board(clock)
        goal = board.add_goal("G", "Objective")
        task = board.add_task(goal["id"], "worker", "sess-1", "Do it")
        sup = FakeSupervisor(clock)
        sup.rows["worker"]["working"] = True
        sup._append("worker", "sess-1", "assistant",
                    "Done: " + "x" * 600)
        sup.brain_replies = ['{"actions":[{"type":"noop"}]}']
        dog = Watchdog(sup, board, idle_seconds=60, clock=clock,
                       sleep=lambda s: clock.advance(s))
        report = dog.tick()
        self.assertEqual(report["events"][0]["type"], "worker_reply")
        self.assertEqual(len(report["events"][0]["excerpt"]), 500)
        self.assertEqual(board.get_task(task["id"])["last_seen_seq"], 1)

    def test_duplicate_send_blocked(self):
        board, clock, sup, dog, goal, task = idle_setup()
        action = {"type": "send_message", "task_id": task["id"],
                  "text": "same reminder"}
        sup.brain_replies = [json.dumps({"actions": [action]})]
        dog.tick()
        clock.advance(3600)  # idle again, well within the 24h dedupe
        sup.brain_replies = [json.dumps({"actions": [action]})]
        report = dog.tick()
        self.assertEqual(len([s for s in sup.sent if s[0] == "worker"]), 1)
        self.assertIn("duplicate",
                      report["actions_blocked"][0]["reason"])

    def test_create_and_close_task_actions(self):
        board, clock, sup, dog, goal, task = idle_setup()
        sup.brain_replies = [json.dumps({"actions": [
            {"type": "create_task", "goal_id": goal["id"],
             "account_id": "worker", "title": "Second task",
             "initial_message": "Start here"},
            {"type": "close_task", "task_id": task["id"],
             "evidence": "worker posted the result"}]})]
        report = dog.tick()
        self.assertEqual(len(report["actions_executed"]), 2)
        tasks = board.list_tasks(goal_id=goal["id"])
        self.assertEqual([t["status"] for t in tasks], ["done", "working"])
        self.assertIn(("worker", "chat-2", "Start here"), sup.sent)


class BridgeOrchestrateTest(unittest.TestCase):
    def test_demo_board_seed_and_actions(self):
        sup = bridge.Supervisor(lambda name, data: None, demo=True)
        try:
            result = sup.dispatch("orchestrate_board", {})
            board = result["board"]
            self.assertEqual(len(board["goals"]), 2)
            self.assertTrue(all(g["status"] == "pursuing"
                                for g in board["goals"]))
            statuses = {t["status"] for t in board["tasks"]}
            self.assertTrue({"working", "done", "waiting_approval",
                             "open"} <= statuses)
            done = next(t for t in board["tasks"]
                        if t["status"] == "done")
            self.assertTrue(done["evidence"])
            self.assertEqual({i["kind"] for i in board["inbox"]},
                             {"approval", "idle", "ask_user"})
            self.assertEqual({a["id"] for a in result["accounts"]},
                             {"personal", "work", "research"})

            goal_id = board["goals"][0]["id"]
            out = sup.dispatch("orchestrate_action", {
                "action": "pause_goal", "goal_id": goal_id})
            self.assertEqual(out["board"]["goals"][0]["status"], "paused")
            out = sup.dispatch("orchestrate_action", {
                "action": "resume_goal", "goal_id": goal_id})
            self.assertEqual(out["board"]["goals"][0]["status"],
                             "pursuing")
            inbox_id = out["board"]["inbox"][0]["id"]
            out = sup.dispatch("orchestrate_action", {
                "action": "resolve_inbox", "inbox_id": inbox_id})
            self.assertNotIn(inbox_id,
                             [i["id"] for i in out["board"]["inbox"]])
            open_task = next(t for t in out["board"]["tasks"]
                             if t["status"] == "open")
            out = sup.dispatch("orchestrate_action", {
                "action": "nudge_task", "task_id": open_task["id"]})
            nudged = next(t for t in out["board"]["tasks"]
                          if t["id"] == open_task["id"])
            self.assertEqual(nudged["nudge_count"],
                             open_task["nudge_count"] + 1)
            with self.assertRaises(bridge.BadRequest):
                sup.dispatch("orchestrate_action", {
                    "action": "close_task", "task_id": open_task["id"]})
            out = sup.dispatch("orchestrate_action", {
                "action": "close_task", "task_id": open_task["id"],
                "evidence": "guesthouse shortlist confirmed"})
            closed = next(t for t in out["board"]["tasks"]
                          if t["id"] == open_task["id"])
            self.assertEqual(closed["status"], "done")
            out = sup.dispatch("orchestrate_action",
                               {"action": "pause_all"})
            self.assertTrue(out["board"]["paused"])
        finally:
            sup.close()

    def test_demo_board_function(self):
        board = demo.demo_board()
        self.assertEqual(board.orchestrator_account, "personal")
        snap = board.snapshot([])
        self.assertEqual(len(snap["open_tasks"]), 3)


if __name__ == "__main__":
    unittest.main()

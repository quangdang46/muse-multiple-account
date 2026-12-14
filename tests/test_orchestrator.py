import json
import os
import stat
import tempfile
import unittest

from muse_cli import bridge, demo
from muse_cli.orchestrator import (Board, BoardError, Watchdog,
                                   decision_prompt, parse_decision,
                                   parse_decision_envelope, parse_proposal,
                                   parse_tags, proposal_hash)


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
            "brain": {"id": "brain", "label": "Brain", "working": False,
                      "activity": "idle", "pending_approvals": 0,
                      "last_activity_at": None},
            "worker": {"id": "worker", "label": "Worker",
                       "working": False, "activity": "idle",
                       "pending_approvals": 0, "last_activity_at": None},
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
            messages = list(self.sessions.get(key, []))
            limit = params.get("limit")
            if limit:
                messages = messages[-limit:]
            return {"chat": {"session_id": params["session_id"]},
                    "messages": messages}
        if method == "sessions":
            return {"sessions": [
                {"session_id": sid, "title": f"Chat {sid}"}
                for (account, sid) in self.sessions
                if account == params["account_id"]]}
        if method == "send":
            account, session = params["account_id"], params["session_id"]
            self.sent.append((account, session, params["text"]))
            baseline = self._seq
            self._append(account, session, "user", params["text"])
            if account == "brain" and self.brain_replies:
                self._append(account, session, "assistant",
                             self.brain_replies.pop(0))
            return {"sent": True, "baseline": baseline}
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


def dec(actions, goal_id="goal-1", summary="goal state"):
    return json.dumps({"goal_id": goal_id, "summary": summary,
                       "actions": actions})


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
        self.assertIn('"goal_id"', prompt)
        self.assertIn('"summary"', prompt)


class ParseDecisionTest(unittest.TestCase):
    def test_fence_and_plain(self):
        actions = parse_decision(
            'Here you go:\n```json\n{"goal_id":"goal-1",'
            '"summary":"s","actions":[{"type":"noop"},'
            '{"type":"send_message","task_id":"task-1","text":"go"}]}\n```',
            expected_goal_id="goal-1")
        self.assertEqual([a["type"] for a in actions],
                         ["noop", "send_message"])
        self.assertEqual(parse_decision(dec([])), [])
        envelope = parse_decision_envelope(dec([], summary="compressed"))
        self.assertEqual(envelope["summary"], "compressed")
        with self.assertRaises(BoardError):  # wrong goal is blocked
            parse_decision(dec([], goal_id="goal-2"),
                           expected_goal_id="goal-1")
        with self.assertRaises(BoardError):  # goal_id/summary mandatory
            parse_decision('{"actions":[]}')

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
        sup.brain_replies = [dec([
            {"type": "send_message", "task_id": task["id"],
             "text": "Please continue and post evidence."}])]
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
        sup.brain_replies = [dec([
            {"type": "decide_approval", "account_id": "worker",
             "approval_id": "ap-1", "decision": "approve"}])]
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
        sup.brain_replies = [dec([
            {"type": "decide_approval", "account_id": "worker",
             "approval_id": "ap-2", "decision": "approve"}])]
        dog.tick()
        self.assertEqual(sup.decided, [{
            "account_id": "worker", "id": "ap-2",
            "decision": "allow_once", "revision": 3}])

    def test_auto_decided_approval_raises_no_event(self):
        # Pending count is stale; dispatching `approvals` auto-decided
        # the card, so nothing is waiting and no needs-you is raised.
        board, clock, sup, dog, goal, task = idle_setup()
        sup.rows["worker"]["pending_approvals"] = 1
        sup.approvals["worker"] = []   # auto-approve already decided it
        report = dog.tick()
        self.assertEqual(
            [e for e in report["events"]
             if e["type"] == "approval_waiting"], [])
        self.assertEqual(board.list_inbox(), [])

    def test_approval_waiting_carries_blocked_reason(self):
        board, clock, sup, dog, goal, task = idle_setup()
        sup.rows["worker"]["pending_approvals"] = 1
        sup.approvals["worker"] = [{
            "id": "ap-3", "title": "Purchase a subscription",
            "action": "Purchase a subscription", "summary": "",
            "details": [], "session_id": "sess-1", "revision": 1,
            "auto_approve_policy": "all",
            "auto_approve_blocked_code": "never_money",
            "auto_approve_blocked_reason": "money always asks",
            "options": [{"kind": "allow_once"}, {"kind": "deny"}]}]
        sup.brain_replies = [dec([{"type": "noop"}])]
        report = dog.tick()
        event = report["events"][0]
        self.assertEqual(event["type"], "approval_waiting")
        self.assertEqual(
            event["approvals"][0]["auto_approve_blocked_code"],
            "never_money")
        self.assertEqual(
            event["approvals"][0]["auto_approve_blocked_reason"],
            "money always asks")

    def test_decide_approval_option_variants(self):
        board, clock, sup, dog, goal, task = idle_setup()
        sup.rows["worker"]["pending_approvals"] = 1
        sup.approvals["worker"] = [{
            "id": "ap-4", "title": "Run the tests", "action": "run",
            "summary": "", "details": [], "session_id": "sess-1",
            "revision": 5,
            "options": [{"kind": "allow_always_scoped", "scope": "site"},
                        {"kind": "Allow-Once"}, {"kind": "reject"}]}]
        sup.brain_replies = [dec([
            {"type": "decide_approval", "account_id": "worker",
             "approval_id": "ap-4", "decision": "approve"}])]
        dog.tick()
        self.assertEqual(sup.decided, [{
            "account_id": "worker", "id": "ap-4",
            "decision": "Allow-Once", "revision": 5}])

    def test_nudge_budget_exhausted_pauses_goal(self):
        board, clock, sup, dog, goal, task = idle_setup(
            budget={"max_nudges": 1})
        sup.brain_replies = [dec([
            {"type": "send_message", "task_id": task["id"], "text": "one"},
            {"type": "send_message", "task_id": task["id"],
             "text": "two"}])]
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
        sup.brain_replies = [dec([{"type": "noop"}])]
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
        sup.brain_replies = [dec([action])]
        dog.tick()
        clock.advance(3600)  # idle again, well within the 24h dedupe
        sup.brain_replies = [dec([action])]
        report = dog.tick()
        self.assertEqual(len([s for s in sup.sent if s[0] == "worker"]), 1)
        self.assertIn("duplicate",
                      report["actions_blocked"][0]["reason"])

    def test_create_and_close_task_actions(self):
        board, clock, sup, dog, goal, task = idle_setup()
        sup.brain_replies = [dec([
            {"type": "create_task", "goal_id": goal["id"],
             "account_id": "worker", "title": "Second task",
             "initial_message": "Start here"},
            {"type": "close_task", "task_id": task["id"],
             "evidence": "worker posted the result"}])]
        report = dog.tick()
        self.assertEqual(len(report["actions_executed"]), 2)
        tasks = board.list_tasks(goal_id=goal["id"])
        self.assertEqual([t["status"] for t in tasks], ["done", "working"])
        self.assertIn(("worker", "chat-2", "Start here"), sup.sent)


def make_bridge(board, fake):
    """A Supervisor whose account calls land on the FakeSupervisor."""
    import threading
    sup = object.__new__(bridge.Supervisor)
    sup.demo = True            # board comes from _demo_board, in memory
    sup._demo_board = board
    sup._lock = threading.RLock()
    sup.runtimes = {account_id: object() for account_id in fake.rows}
    sup.active_id = "brain"
    sup.account_rows = lambda: [dict(r) for r in fake.rows.values()]
    real_dispatch = bridge.Supervisor.dispatch.__get__(sup)

    def dispatch(method, params):
        if method.startswith("orchestrate_"):
            return real_dispatch(method, params)
        return fake.dispatch(method, params)

    sup.dispatch = dispatch
    return sup


PROPOSAL = {"goal": {"title": "Ship it", "objective": "Ship the thing",
                     "done_criteria": "Evidence posted"},
            "tasks": [{"account_id": "worker", "title": "Do the work",
                       "initial_message": "Please start"}]}


def proposal_text(proposal=PROPOSAL, prose="Here is a proposal."):
    return (prose + "\n\n```orchestrator-proposal "
            + json.dumps(proposal) + " ```")


class ProposalTest(unittest.TestCase):
    def test_parse_and_hash(self):
        clean, proposal = parse_proposal(proposal_text())
        self.assertEqual(clean, "Here is a proposal.")
        self.assertEqual(proposal["goal"]["title"], "Ship it")
        self.assertEqual(proposal["tasks"][0]["initial_message"],
                         "Please start")
        # Hash ignores a hash field and key order.
        self.assertEqual(proposal_hash(proposal),
                         proposal_hash({"hash": "x", **proposal}))
        clean, proposal = parse_proposal(
            "```orchestrator-proposal {not json} ```")
        self.assertEqual((clean, proposal), ("", None))
        too_many = {"goal": PROPOSAL["goal"],
                    "tasks": [PROPOSAL["tasks"][0]] * 11}
        self.assertEqual(parse_proposal(proposal_text(too_many))[1], None)
        self.assertEqual(parse_proposal("plain reply"),
                         ("plain reply", None))

    def test_recent_audit_and_budget(self):
        with tempfile.TemporaryDirectory() as tmp:
            board = Board(tmp)
            goal = board.add_goal("G", "Objective")
            board.update_goal_budget(goal["id"], {"max_nudges": 3,
                                                  "quota_percent": 80})
            goal = board.get_goal(goal["id"])
            self.assertEqual(goal["budget"]["max_nudges"], 3)
            self.assertEqual(goal["budget"]["max_rounds"], 50)
            self.assertEqual(goal["budget"]["quota_percent"], 80)
            with self.assertRaises(BoardError):
                board.update_goal_budget(goal["id"], {"max_nudges": 0})
            with self.assertRaises(BoardError):
                board.update_goal_budget(goal["id"], {})
            rows = Board(tmp).recent_audit(limit=2)
            self.assertEqual([r["event"] for r in rows],
                             ["goal_added", "goal_budget"])
        board, _ = make_board()
        board.add_goal("G", "Objective")
        self.assertEqual(board.recent_audit(limit=1)[0]["event"],
                         "goal_added")
        self.assertEqual(board.recent_audit(limit=0), [])


class OrchestratorChatTest(unittest.TestCase):
    def setup_board(self, session="orch-1"):
        clock = Clock()
        board, _ = make_board(clock)
        if session:
            board.set_orchestrator("brain", session)
        goal = board.add_goal("Goal", "Do the thing")
        task = board.add_task(goal["id"], "worker", "sess-1", "Open task")
        fake = FakeSupervisor(clock)
        return board, fake, make_bridge(board, fake), goal, task

    def test_chat_filters_decisions_and_wrapper(self):
        board, fake, sup, goal, task = self.setup_board()
        fake._append("brain", "orch-1", "user",
                     "You are the orchestrator. Snapshot: {}")
        fake._append("brain", "orch-1", "assistant",
                     '{"actions": [{"type": "noop"}]}')
        fake._append("brain", "orch-1", "user",
                     "Your previous reply was not a valid decision (x).")
        fake._append("brain", "orch-1", "assistant",
                     '{"actions": []}')
        fake._append("brain", "orch-1", "user",
                     "[Board context — pursuing goals and open tasks "
                     "only]\n{}\n[User]\nHow is it going?\n[Reply "
                     "conversationally as the orchestrator.]")
        fake._append("brain", "orch-1", "assistant", proposal_text())
        board.audit("action_executed", action={
            "type": "send_message", "task_id": task["id"], "text": "go"})
        board.audit("decision_round", account_id="brain", events=[])
        result = sup.dispatch("orchestrate_chat", {})
        chat = result["chat"]
        self.assertEqual(chat["account_id"], "brain")
        self.assertEqual(chat["session_id"], "orch-1")
        self.assertEqual([(m["role"], m["text"]) for m in chat["messages"]],
                         [("user", "How is it going?"),
                          ("assistant", "Here is a proposal.")])
        self.assertEqual(chat["proposal"]["goal"]["title"], "Ship it")
        self.assertEqual(chat["proposal"]["hash"],
                         proposal_hash(PROPOSAL))
        activity = [line["text"] for line in chat["activity"]]
        self.assertIn("Added goal Goal", activity)
        self.assertIn("Sent to worker Worker (Open task)", activity)
        self.assertEqual({a["id"] for a in result["accounts"]},
                         {"brain", "worker"})

    def test_chat_without_orchestrator_or_session(self):
        clock = Clock()
        board = Board(path=None, clock=clock)
        fake = FakeSupervisor(clock)
        sup = make_bridge(board, fake)
        chat = sup.dispatch("orchestrate_chat", {})["chat"]
        self.assertIsNone(chat["account_id"])
        self.assertIsNone(chat["session_id"])
        self.assertEqual(chat["messages"], [])
        self.assertIsNone(chat["proposal"])
        with self.assertRaises(bridge.BadRequest):
            sup.dispatch("orchestrate_chat_send", {"text": "hi"})
        board.set_orchestrator("brain")
        chat = sup.dispatch("orchestrate_chat", {})["chat"]
        self.assertEqual(chat["account_id"], "brain")
        self.assertIsNone(chat["session_id"])  # viewing creates nothing
        self.assertEqual(fake.calls, [])

    def test_chat_send_creates_session_and_wraps_snapshot(self):
        board, fake, sup, goal, task = self.setup_board(session=None)
        done = board.add_task(goal["id"], "worker", "sess-2", "Done task")
        board.close_task(done["id"], "evidence")
        result = sup.dispatch("orchestrate_chat_send",
                              {"text": "Status please"})
        self.assertTrue(result["ok"])
        self.assertEqual(result["account_id"], "brain")
        self.assertEqual(board.orchestrator_session_id,
                         result["session_id"])
        self.assertEqual(result["baseline"], 0)
        sent = [s for s in fake.sent if s[0] == "brain"]
        self.assertEqual(len(sent), 1)
        wrapper = sent[0][2]
        self.assertIn("[Board context — only the tagged/selected goal's "
                      "packet", wrapper)
        self.assertIn("Open task", wrapper)
        self.assertNotIn("Done task", wrapper)
        self.assertIn('"id":"worker"', wrapper)
        self.assertIn("\n[User]\nStatus please\n[Reply conversationally",
                      wrapper)
        self.assertIn("orchestrator-proposal", wrapper)
        self.assertIn("chat_sent",
                      [r["event"] for r in board.recent_audit()])
        # Second send reuses the session and reports the new baseline.
        result = sup.dispatch("orchestrate_chat_send", {"text": "Again"})
        self.assertEqual(result["session_id"],
                         board.orchestrator_session_id)
        self.assertGreater(result["baseline"], 0)
        with self.assertRaises(bridge.BadRequest):
            sup.dispatch("orchestrate_chat_send", {"text": "  "})

    def test_proposal_confirm_and_dismiss(self):
        board, fake, sup, goal, task = self.setup_board()
        fake._append("brain", "orch-1", "assistant", proposal_text())
        proposal = sup.dispatch("orchestrate_chat", {})["chat"]["proposal"]
        out = sup.dispatch("orchestrate_action", {
            "action": "create_goal_proposal", "proposal": proposal})
        self.assertTrue(out["ok"])
        new_goal = board.get_goal(out["goal_id"])
        self.assertEqual(new_goal["title"], "Ship it")
        self.assertEqual(new_goal["orchestrator_account"], "brain")
        tasks = board.list_tasks(goal_id=out["goal_id"])
        self.assertEqual(len(tasks), 1)
        self.assertEqual(tasks[0]["account_id"], "worker")
        self.assertTrue(tasks[0]["session_id"].startswith("chat-"))
        self.assertIn(("worker", tasks[0]["session_id"], "Please start"),
                      fake.sent)
        # Confirmed proposal no longer shows as a card.
        chat = sup.dispatch("orchestrate_chat", {})["chat"]
        self.assertIsNone(chat["proposal"])
        self.assertIn("Confirmed proposal — created goal Ship it",
                      [line["text"] for line in chat["activity"]])
        # A dismissed proposal is retired the same way.
        other = {"goal": {"title": "Other", "objective": "Else"},
                 "tasks": []}
        fake._append("brain", "orch-1", "assistant",
                     proposal_text(other, "Another idea."))
        proposal = sup.dispatch("orchestrate_chat", {})["chat"]["proposal"]
        self.assertEqual(proposal["goal"]["title"], "Other")
        sup.dispatch("orchestrate_action", {
            "action": "dismiss_proposal", "hash": proposal["hash"]})
        self.assertIsNone(
            sup.dispatch("orchestrate_chat", {})["chat"]["proposal"])
        # Unknown worker account in a proposal fails before creating.
        bad = {"goal": {"title": "Bad", "objective": "Nope"},
               "tasks": [{"account_id": "ghost", "title": "T"}]}
        with self.assertRaises(bridge.BadRequest):
            sup.dispatch("orchestrate_action", {
                "action": "create_goal_proposal", "proposal": bad})
        self.assertNotIn("Bad",
                         [g["title"] for g in board.list_goals()])

    def test_set_orchestrator_resets_session(self):
        board, fake, sup, goal, task = self.setup_board()
        sup.dispatch("orchestrate_action", {
            "action": "set_orchestrator", "account_id": "brain"})
        self.assertEqual(board.orchestrator_session_id, "orch-1")
        out = sup.dispatch("orchestrate_action", {
            "action": "set_orchestrator", "account_id": "worker"})
        self.assertEqual(out["board"]["orchestrator_account"], "worker")
        self.assertIsNone(board.orchestrator_session_id)
        with self.assertRaises(bridge.BadRequest):
            sup.dispatch("orchestrate_action", {
                "action": "set_orchestrator", "account_id": "ghost"})

    def test_detail_goal_task_worker(self):
        board, fake, sup, goal, task = self.setup_board()
        fake._append("worker", "sess-1", "user", "start")
        fake._append("worker", "sess-1", "assistant", "Working on it")
        fake._append("worker", "sess-1", "assistant", "draft…",
                     final=False)
        board.audit("task_nudged", task_id=task["id"])

        detail = sup.dispatch("orchestrate_detail", {
            "kind": "goal", "id": goal["id"]})["detail"]
        self.assertEqual(detail["goal"]["id"], goal["id"])
        self.assertEqual([t["id"] for t in detail["tasks"]], [task["id"]])
        self.assertIn("Nudged Open task",
                      [line["text"] for line in detail["audit"]])
        self.assertEqual(detail["sessions"], [])
        self.assertIsNone(detail["latest_reply"])

        detail = sup.dispatch("orchestrate_detail", {
            "kind": "task", "id": task["id"]})["detail"]
        self.assertEqual(detail["task"]["id"], task["id"])
        self.assertEqual(detail["goal"]["id"], goal["id"])
        self.assertEqual(detail["latest_reply"]["text"], "Working on it")
        self.assertIn({"session_id": "sess-1", "title": "Chat sess-1"},
                      detail["sessions"])
        self.assertIn("Created task Open task for worker Worker",
                      [line["text"] for line in detail["audit"]])

        detail = sup.dispatch("orchestrate_detail", {
            "kind": "worker", "id": "worker"})["detail"]
        self.assertEqual(detail["account"]["label"], "Worker")
        self.assertEqual([t["id"] for t in detail["tasks"]], [task["id"]])
        self.assertTrue(detail["sessions"])
        with self.assertRaises(bridge.BadRequest):
            sup.dispatch("orchestrate_detail",
                         {"kind": "goal", "id": "goal-99"})
        with self.assertRaises(bridge.BadRequest):
            sup.dispatch("orchestrate_detail",
                         {"kind": "worker", "id": "ghost"})

    def test_add_task_budget_close_and_add_goal_actions(self):
        board, fake, sup, goal, task = self.setup_board()
        out = sup.dispatch("orchestrate_action", {
            "action": "add_task", "goal_id": goal["id"],
            "account_id": "worker", "title": "Second",
            "session_id": "sess-9", "initial_message": "Go"})
        added = board.get_task(out["task_id"])
        self.assertEqual(added["session_id"], "sess-9")
        self.assertIn(("worker", "sess-9", "Go"), fake.sent)
        out = sup.dispatch("orchestrate_action", {
            "action": "add_task", "goal_id": goal["id"],
            "account_id": "worker", "title": "Third"})
        self.assertTrue(board.get_task(out["task_id"])["session_id"]
                        .startswith("chat-"))
        sup.dispatch("orchestrate_action", {
            "action": "update_goal_budget", "goal_id": goal["id"],
            "budget": {"max_nudges": 5, "max_rounds": 9,
                       "max_minutes": 60, "quota_percent": 70}})
        budget = board.get_goal(goal["id"])["budget"]
        self.assertEqual(budget, {"max_nudges": 5, "max_rounds": 9,
                                  "max_minutes": 60,
                                  "quota_percent": 70})
        out = sup.dispatch("orchestrate_action", {
            "action": "add_goal", "title": "Manual",
            "objective": "By hand", "done_criteria": "Proof"})
        self.assertEqual(board.get_goal(out["goal_id"])
                         ["orchestrator_account"], "brain")
        sup.dispatch("orchestrate_action", {
            "action": "close_goal", "goal_id": out["goal_id"],
            "status": "unmet", "reason": "dropped"})
        closed = board.get_goal(out["goal_id"])
        self.assertEqual((closed["status"], closed["close_reason"]),
                         ("unmet", "dropped"))
        with self.assertRaises(bridge.BadRequest):
            sup.dispatch("orchestrate_action", {
                "action": "close_goal", "goal_id": goal["id"],
                "status": "paused"})


class BridgeOrchestrateTest(unittest.TestCase):
    def test_demo_board_seed_and_actions(self):
        sup = bridge.Supervisor(lambda name, data: None, demo=True)
        try:
            result = sup.dispatch("orchestrate_board", {})
            board = result["board"]
            self.assertEqual(len(board["goals"]), 3)
            self.assertEqual(
                {g["status"] for g in board["goals"]},
                {"pursuing", "drafting"})
            self.assertTrue(all(g.get("alias") for g in board["goals"]))
            self.assertTrue(all(i.get("code") for i in board["inbox"]))
            statuses = {t["status"] for t in board["tasks"]}
            self.assertTrue({"working", "done", "waiting_approval",
                             "open"} <= statuses)
            done = next(t for t in board["tasks"]
                        if t["status"] == "done")
            self.assertTrue(done["evidence"])
            self.assertEqual({i["kind"] for i in board["inbox"]},
                             {"approval", "idle", "ask_user"})
            self.assertEqual({a["id"] for a in result["accounts"]},
                             {"personal", "work", "research", "trading"})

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

    def test_demo_orchestrator_chat(self):
        import unittest.mock as mock
        with mock.patch.dict(os.environ, {"MUSE_CLI_DEMO_SPEED": "50"}):
            sup = bridge.Supervisor(lambda name, data: None, demo=True)
            try:
                result = sup.dispatch("orchestrate_chat", {})
                chat = result["chat"]
                self.assertEqual(chat["account_id"], "personal")
                self.assertEqual(chat["session_id"], "demo-orchestrator")
                texts = [m["text"] for m in chat["messages"]]
                self.assertEqual(len(texts), 2)  # decision pair filtered
                self.assertIn("book swap", texts[0])
                self.assertNotIn("[Board context", texts[0])
                self.assertNotIn("orchestrator-proposal", texts[1])
                proposal = chat["proposal"]
                self.assertIsNotNone(proposal)
                self.assertEqual(
                    [t["account_id"] for t in proposal["tasks"]],
                    ["work", "research"])
                self.assertTrue(chat["activity"])
                detail = sup.dispatch("orchestrate_detail", {
                    "kind": "worker", "id": "work"})["detail"]
                self.assertTrue(detail["tasks"])
                self.assertTrue(detail["sessions"])
                # Sending in demo goes through the normal dispatch path
                # and the fake orchestrator answers with a proposal.
                sent = sup.dispatch("orchestrate_chat_send", {
                    "text": "Please propose a goal for the poster"})
                self.assertTrue(sent["ok"])
                self.assertEqual(sent["session_id"], "demo-orchestrator")
            finally:
                sup.close()

    def test_demo_board_function(self):
        board = demo.demo_board()
        self.assertEqual(board.orchestrator_account, "personal")
        snap = board.snapshot([])
        self.assertEqual(len(snap["open_tasks"]), 3)


class ScopeBTest(unittest.TestCase):
    def two_goals(self):
        clock = Clock()
        board, _ = make_board(clock)
        alpha = board.add_goal("Alpha report", "Alpha objective detail",
                               "Alpha evidence")
        beta = board.add_goal("Beta secret plan", "Beta objective detail",
                              "Beta evidence")
        task_a = board.add_task(alpha["id"], "worker", "sess-a",
                                "Alpha task detail")
        task_b = board.add_task(beta["id"], "worker", "sess-b",
                                "Beta task detail")
        return clock, board, alpha, beta, task_a, task_b

    def test_alias_unique_stable_rename_and_reserved(self):
        with tempfile.TemporaryDirectory() as tmp:
            board = Board(tmp)
            one = board.add_goal("Ship Q3 report", "Objective one")
            two = board.add_goal("Ship Q3 report", "Objective two")
            self.assertEqual(one["alias"], "sqr")
            self.assertEqual(two["alias"], "sqr2")  # unique
            self.assertEqual(board.ensure_account_alias(
                "personal", "Personal Main"), "pm")
            self.assertEqual(board.ensure_account_alias(
                "personal", "Renamed Label"), "pm")  # stable
            reloaded = Board(tmp)
            self.assertEqual(reloaded.get_goal(one["id"])["alias"], "sqr")
            self.assertEqual(reloaded.account_alias("personal"), "pm")
            self.assertEqual(reloaded.resolve_tag("@sqr")["kind"], "goal")
            self.assertEqual(reloaded.resolve_tag("@pm")["kind"],
                             "account")
            out = reloaded.set_alias("goal", one["id"], "@ship")
            self.assertEqual(out["tag"], "@ship")
            with self.assertRaises(BoardError):  # duplicate
                reloaded.set_alias("goal", two["id"], "ship")
            with self.assertRaises(BoardError):  # reserved for needs-you
                reloaded.set_alias("goal", two["id"], "n1")
            self.assertEqual(parse_tags("hi @ship and @pm @ship"),
                             ["ship", "pm"])
            self.assertEqual(reloaded.list_goals()[0]["tag"], "@ship")

    def test_snapshot_isolation_and_tag_filtering(self):
        clock, board, alpha, beta, task_a, task_b = self.two_goals()
        accounts = [{"id": "brain", "label": "Brain", "working": False},
                    {"id": "worker", "label": "Worker", "working": True}]
        snap = board.build_snapshot(
            [{"type": "worker_idle", "goal_id": alpha["id"],
              "task_id": task_a["id"]}], accounts=accounts)
        blob = json.dumps(snap)
        self.assertEqual(snap["goal_id"], alpha["id"])
        self.assertIn("Alpha objective detail", blob)
        self.assertNotIn("Beta secret plan", blob)
        self.assertNotIn("Beta objective detail", blob)
        self.assertNotIn("Beta task detail", blob)
        self.assertEqual(snap["other_goals"], [{
            "alias": beta["alias"], "tag": f"@{beta['alias']}",
            "status": "pursuing", "task_counts": {"open": 1}}])
        self.assertEqual(snap["context_packet"]["summary"], "")
        worker = next(a for a in snap["accounts"] if a["id"] == "worker")
        self.assertTrue(worker["contention"])  # holds Beta task too
        # @task focuses its goal and filters tasks; @account filters both.
        by_task = board.build_snapshot(tags=[f"@{task_b['alias']}"])
        self.assertEqual(by_task["goal_id"], beta["id"])
        self.assertEqual([t["id"] for t in by_task["open_tasks"]],
                         [task_b["id"]])
        by_account = board.build_snapshot(tags=["@wor"])
        self.assertEqual({t["account_id"] for t in by_account["open_tasks"]},
                         {"worker"})

    def test_wrong_goal_decision_and_cross_goal_action_blocked(self):
        board, clock, sup, dog, goal, task = idle_setup()
        sup.brain_replies = [dec([{"type": "noop"}], goal_id="goal-99"),
                             dec([{"type": "noop"}], goal_id="goal-99")]
        report = dog.tick()
        self.assertEqual(report["actions_executed"], [])
        self.assertTrue(report["errors"])
        self.assertEqual(board.list_inbox()[0]["code"], "n1")

        board, clock, sup, dog, goal, task = idle_setup()
        other = board.add_goal("Other goal", "Other objective")
        other_task = board.add_task(other["id"], "worker", "sess-2",
                                    "Other task")
        sup.brain_replies = [dec(
            [{"type": "send_message", "task_id": other_task["id"],
              "text": "cross goal"}],
            summary="Alpha compressed state")]
        report = dog.tick()
        self.assertEqual([s for s in sup.sent if s[0] == "worker"], [])
        self.assertIn("outside", report["actions_blocked"][0]["reason"])
        packet = board.get_context_packet(goal["id"])
        self.assertEqual(packet["summary"], "Alpha compressed state")
        self.assertEqual(packet["decisions"][-1]["actions"],
                         ["send_message"])
        audit = [r for r in board.recent_audit()
                 if r["event"] == "action_blocked"]
        self.assertEqual(audit[-1]["goal_id"], goal["id"])

    def test_per_goal_session_and_selected_chat_context(self):
        clock, board, alpha, beta, task_a, task_b = self.two_goals()
        created = []
        info = board.ensure_orchestrator_session(
            alpha["id"],
            create_fn=lambda acct, goal: created.append(acct) or "sess-a1")
        self.assertEqual(info["session_id"], "sess-a1")
        again = board.ensure_orchestrator_session(
            alpha["id"], create_fn=lambda acct, goal: "sess-other")
        self.assertEqual(again["session_id"], "sess-a1")  # stable
        board.set_orchestrator_session(beta["id"], "sess-b1", "brain")
        self.assertNotEqual(
            board.get_orchestrator_session(alpha["id"])["session_id"],
            board.get_orchestrator_session(beta["id"])["session_id"])
        board.select_goal(beta["id"])
        context = board.build_chat_context("status please")
        self.assertEqual(context["goal_id"], beta["id"])
        self.assertEqual(context["orchestrator"]["session_id"], "sess-b1")
        tagged = board.build_chat_context(f"@{alpha['alias']} status")
        self.assertEqual(tagged["goal_id"], alpha["id"])
        self.assertNotIn("Beta objective detail", json.dumps(tagged))

    def test_needs_you_codes_and_routing(self):
        clock, board, alpha, beta, task_a, task_b = self.two_goals()
        item = board.add_inbox("ask_user", "Which deadline wins? " * 20,
                               goal_id=alpha["id"], task_id=task_a["id"])
        self.assertEqual(item["code"], "n1")
        self.assertEqual(item["tag"], "@n1")
        listed = board.list_needs_you()
        self.assertNotIn("text", listed[0])  # summary only
        self.assertLessEqual(len(listed[0]["summary"]), 140)
        self.assertIn("Which deadline", board.get_needs_you("@n1")["text"])
        out = board.resolve_needs_you("@n1", reply="Friday wins")
        self.assertEqual(out["route"], {
            "type": "worker_message", "account_id": "worker",
            "session_id": "sess-a", "task_id": task_a["id"],
            "goal_id": alpha["id"], "text": "Friday wins"})
        approval = board.add_inbox(
            "approval", "Approval needs you", goal_id=beta["id"],
            task_id=task_b["id"], account_id="worker", approval_id="ap-9")
        self.assertEqual(approval["code"], "n2")  # stable, never reused
        out = board.resolve_needs_you("n2", decision="deny")
        self.assertEqual(out["route"]["type"], "approval_decision")
        self.assertEqual(out["route"]["approval_id"], "ap-9")
        self.assertEqual(out["route"]["decision"], "deny")
        self.assertEqual(board.list_needs_you(), [])

    def test_drafting_spec_flow_and_fast_mode(self):
        clock = Clock()
        board, _ = make_board(clock)
        draft = board.create_goal_from_ask("improve the thing")
        self.assertEqual(draft["status"], "drafting")
        self.assertTrue(draft["spec"]["open_questions"])
        self.assertEqual(
            draft["spec"]["assumptions"][0]["source"], "ai_proposed")
        questions = draft["question_sets"][0]["questions"]
        self.assertLessEqual(len(questions), 4)
        for question in questions:
            self.assertTrue(2 <= len(question["options"]) <= 4)
            self.assertTrue(question["allow_free_text"])
            self.assertTrue(question["recommendation"])
        with self.assertRaises(BoardError):  # no pursuing before approval
            board.set_goal_status(draft["id"], "pursuing")
        # Watchdog never nudges a drafting goal, even with an idle task.
        task = board.add_task(draft["id"], "worker", "sess-d", "Draft task")
        clock.advance(3600)
        sup = FakeSupervisor(clock)
        dog = Watchdog(sup, board, idle_seconds=60, clock=clock,
                       sleep=lambda s: clock.advance(s))
        report = dog.tick()
        self.assertEqual(report["events"], [])
        self.assertEqual(sup.sent, [])
        board.answer_questions(draft["id"], {
            q["id"]: "confirmed" for q in questions})
        spec = board.get_goal(draft["id"])["spec"]
        self.assertTrue(any(a["source"] == "user"
                            for a in spec["assumptions"]))
        out = board.approve_goal_spec(draft["id"], tasks=[
            {"account_id": "worker", "session_id": "sess-e",
             "title": "Do approved work", "criteria": ["evidence posted"]},
            {"account_id": "worker", "title": "Planned follow-up"}])
        self.assertEqual(out["goal"]["status"], "pursuing")
        self.assertEqual(len(out["planned_tasks"]), 1)
        created = out["tasks"][0]
        self.assertEqual(created["acceptance_criteria"],
                         ["evidence posted"])
        brief = board.format_task_brief(created["id"], "Start")
        self.assertIn("evidence posted", brief)
        self.assertIn("Acceptance criteria", brief)
        packet = board.get_context_packet(draft["id"])
        self.assertEqual(packet["spec"]["status"], "approved")

        fast = board.create_goal_from_ask("do it now", fast=True)
        self.assertEqual(fast["status"], "pursuing")
        self.assertEqual(fast["question_sets"], [])
        self.assertTrue(any(a["source"] == "fast_mode"
                            for a in fast["spec"]["assumptions"]))

    def test_contention_warnings_and_per_goal_budget(self):
        clock, board, alpha, beta, task_a, task_b = self.two_goals()
        warnings = board.worker_contention("worker", alpha["id"])
        self.assertEqual(warnings[0]["other_goal_id"], beta["id"])
        proposal = board.annotate_proposal({
            "goal": {"title": "New", "objective": "New objective"},
            "tasks": [{"account_id": "worker", "title": "More work"}]})
        self.assertTrue(proposal["warnings"])
        self.assertTrue(proposal["tasks"][0]["warnings"])
        board.update_goal_budget(alpha["id"], {"max_nudges": 3,
                                               "quota_percent": 70})
        status = board.goal_budget_status(alpha["id"])
        self.assertEqual(status["remaining"]["nudges"], 3)
        self.assertEqual(status["quota_percent"], 70)
        self.assertEqual(
            board.goal_budget_status(beta["id"])["budget"]["max_nudges"],
            20)  # budgets are per goal, never shared


if __name__ == "__main__":
    unittest.main()

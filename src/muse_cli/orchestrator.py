"""Orchestrator board and watchdog: one Muse account decides, code enforces.

The board file is the single source of truth for goals and worker tasks.
The snapshot sent to the orchestrator account contains only pursuing goals
and open tasks, so a finished task can never be re-asked about from a stale
transcript. The watchdog is the bus between accounts: it watches worker
accounts, wakes the orchestrator only when something happened, and executes
its JSON decision through policy checks in code (budget, dedupe, the
approval never-list, evidence-required closes, a global kill switch).
"""
import copy
import hashlib
import json
import os
import re
import tempfile
import time

GOAL_STATUSES = ("pursuing", "paused", "achieved", "unmet", "budget_limited")
TASK_STATUSES = ("open", "working", "waiting_approval", "blocked",
                 "done", "failed")
OPEN_TASK_STATUSES = TASK_STATUSES[:4]
ACTION_TYPES = ("send_message", "decide_approval", "close_task",
                "create_task", "ask_user", "noop")
DEFAULT_BUDGET = {"max_nudges": 20, "max_rounds": 50,
                  "max_minutes": None, "quota_percent": None}
SENT_DEDUPE_MS = 24 * 60 * 60 * 1000
EXCERPT_CHARS = 500


class BoardError(Exception):
    pass


def _empty_data():
    return {"version": 1, "paused": False, "orchestrator_account": None,
            "orchestrator_session_id": None,
            "counters": {"goal": 0, "task": 0, "inbox": 0},
            "goals": [], "tasks": [], "inbox": [], "sent_log": []}


def _need_text(value, field):
    if not isinstance(value, str) or not value.strip():
        raise BoardError(f"'{field}' must be a non-empty string")
    return value.strip()


def _opt_text(value, field):
    if value is None:
        return None
    return _need_text(value, field)


def _validate_budget(budget, base, allow_empty=False):
    if not isinstance(budget, dict) or (not budget and not allow_empty):
        raise BoardError("'budget' must be a non-empty object")
    merged = dict(base)
    for key, value in budget.items():
        if key not in DEFAULT_BUDGET:
            raise BoardError(f"unknown budget field '{key}'")
        if value is not None and (
                isinstance(value, bool)
                or not isinstance(value, (int, float))
                or value <= 0):
            raise BoardError(
                f"budget '{key}' must be a positive number or null")
        merged[key] = value
    return merged


class Board:
    """Goals/tasks/inbox persisted as one JSON file (or in memory).

    Board(config_dir) and Board(path=...) are file-backed; Board() with
    neither is in-memory (demo seed, tests). Every mutator saves.
    """

    def __init__(self, config_dir=None, path=None, clock=None):
        self.config_dir = config_dir
        self.clock = clock or time.time
        if path is None and config_dir is not None:
            path = os.path.join(config_dir, "orchestrator.json")
        self.path = path
        if path is None:
            self.audit_path = None
        elif config_dir is not None:
            self.audit_path = os.path.join(
                config_dir, "orchestrator-audit.jsonl")
        else:
            self.audit_path = os.path.join(
                os.path.dirname(os.path.abspath(path)),
                "orchestrator-audit.jsonl")
        self.audit_log = []
        self.data = _empty_data()
        self.load()

    # -- persistence -----------------------------------------------------

    def now_ms(self):
        return int(self.clock() * 1000)

    @property
    def paused(self):
        return bool(self.data.get("paused"))

    @property
    def orchestrator_account(self):
        return self.data.get("orchestrator_account")

    @property
    def orchestrator_session_id(self):
        return self.data.get("orchestrator_session_id")

    def load(self):
        if self.path is None or not os.path.exists(self.path):
            if self.path is not None:
                self.data = _empty_data()
            return self.data
        try:
            with open(self.path, encoding="utf-8") as fh:
                raw = json.load(fh)
        except (OSError, ValueError) as e:
            raise BoardError(f"cannot read board {self.path}: {e}") from None
        if not isinstance(raw, dict):
            raise BoardError(f"board {self.path} is not a JSON object")
        data = _empty_data()
        data.update(raw)
        for key in ("goals", "tasks", "inbox", "sent_log"):
            if not isinstance(data.get(key), list):
                raise BoardError(f"board field '{key}' must be a list")
        if not isinstance(data.get("counters"), dict):
            raise BoardError("board field 'counters' must be an object")
        for key in ("goal", "task", "inbox"):
            if not isinstance(data["counters"].get(key), int):
                data["counters"][key] = 0
        self.data = data
        return self.data

    def save(self):
        if self.path is None:
            return
        directory = os.path.dirname(os.path.abspath(self.path))
        if not os.path.isdir(directory):
            os.makedirs(directory, mode=0o700, exist_ok=True)
            try:
                os.chmod(directory, 0o700)
            except OSError:
                pass
        fd, tmp = tempfile.mkstemp(dir=directory, prefix=".orchestrator-",
                                   suffix=".tmp")
        try:
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(self.data, fh, ensure_ascii=False, indent=2)
                fh.write("\n")
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, self.path)
            os.chmod(self.path, 0o600)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise

    def audit(self, event, **fields):
        row = {"ts_ms": self.now_ms(), "event": event, **fields}
        if self.audit_path is None:
            self.audit_log.append(row)
            return row
        directory = os.path.dirname(os.path.abspath(self.audit_path))
        if not os.path.isdir(directory):
            os.makedirs(directory, mode=0o700, exist_ok=True)
            try:
                os.chmod(directory, 0o700)
            except OSError:
                pass
        fd = os.open(self.audit_path, os.O_WRONLY | os.O_CREAT | os.O_APPEND,
                     0o600)
        try:
            os.fchmod(fd, 0o600)
            os.write(fd, (json.dumps(row, ensure_ascii=False) + "\n")
                     .encode("utf-8"))
        finally:
            os.close(fd)
        return row

    def recent_audit(self, limit=30):
        """Newest `limit` audit rows, chronological (oldest first).

        File-backed boards read the jsonl log (corrupt lines skipped);
        in-memory boards (demo, tests) use the audit_log list.
        """
        if not isinstance(limit, int) or isinstance(limit, bool) \
                or limit <= 0:
            return []
        if self.audit_path is None:
            return copy.deepcopy(self.audit_log[-limit:])
        rows = []
        try:
            with open(self.audit_path, encoding="utf-8") as fh:
                for line in fh:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        row = json.loads(line)
                    except ValueError:
                        continue
                    if isinstance(row, dict):
                        rows.append(row)
        except OSError:
            return []
        return rows[-limit:]

    def _next_id(self, kind):
        self.data["counters"][kind] += 1
        return f"{kind}-{self.data['counters'][kind]}"

    # -- goals -----------------------------------------------------------

    def add_goal(self, title, objective, done_criteria="",
                 orchestrator_account=None, budget=None):
        title = _need_text(title, "title")
        objective = _need_text(objective, "objective")
        if not isinstance(done_criteria, str):
            raise BoardError("'done_criteria' must be a string")
        merged = dict(DEFAULT_BUDGET)
        if budget is not None:
            merged = _validate_budget(budget, merged, allow_empty=True)
        now = self.now_ms()
        goal = {"id": self._next_id("goal"), "title": title,
                "objective": objective, "done_criteria": done_criteria,
                "status": "pursuing", "budget": merged,
                "usage": {"nudges": 0, "rounds": 0, "started_at": now},
                "orchestrator_account": (
                    _opt_text(orchestrator_account, "orchestrator_account")
                    or self.orchestrator_account),
                "created_at": now, "updated_at": now,
                "closed_at": None, "close_reason": None}
        self.data["goals"].append(goal)
        self.save()
        self.audit("goal_added", goal_id=goal["id"], title=title)
        return copy.deepcopy(goal)

    def _goal(self, goal_id):
        for goal in self.data["goals"]:
            if goal.get("id") == goal_id:
                return goal
        raise BoardError(f"unknown goal '{goal_id}'")

    def get_goal(self, goal_id):
        return copy.deepcopy(self._goal(goal_id))

    def list_goals(self, status=None):
        if status is not None and status not in GOAL_STATUSES:
            raise BoardError(f"unknown goal status '{status}'")
        return [copy.deepcopy(g) for g in self.data["goals"]
                if status is None or g.get("status") == status]

    def set_goal_status(self, goal_id, status, reason=None):
        if status not in GOAL_STATUSES:
            raise BoardError(f"unknown goal status '{status}'")
        goal = self._goal(goal_id)
        now = self.now_ms()
        goal["status"] = status
        goal["updated_at"] = now
        if status in ("achieved", "unmet"):
            goal["closed_at"] = now
            goal["close_reason"] = reason
        else:
            goal["closed_at"] = None
            goal["close_reason"] = reason if status == "budget_limited" \
                else None
        self.save()
        self.audit("goal_status", goal_id=goal_id, status=status,
                   reason=reason)
        return copy.deepcopy(goal)

    def update_goal_budget(self, goal_id, budget):
        goal = self._goal(goal_id)
        goal["budget"] = _validate_budget(
            budget, {**DEFAULT_BUDGET, **(goal.get("budget") or {})})
        goal["updated_at"] = self.now_ms()
        self.save()
        self.audit("goal_budget", goal_id=goal_id,
                   budget=copy.deepcopy(goal["budget"]))
        return copy.deepcopy(goal)

    # -- tasks -----------------------------------------------------------

    def add_task(self, goal_id, account_id, session_id, title):
        self._goal(goal_id)
        now = self.now_ms()
        task = {"id": self._next_id("task"), "goal_id": goal_id,
                "account_id": _need_text(account_id, "account_id"),
                "session_id": _need_text(session_id, "session_id"),
                "title": _need_text(title, "title"), "status": "open",
                "evidence": None, "note": None, "nudge_count": 0,
                "last_nudge_at": None, "last_activity_at": None,
                "last_seen_seq": 0, "created_at": now, "updated_at": now,
                "closed_at": None}
        self.data["tasks"].append(task)
        self.save()
        self.audit("task_added", task_id=task["id"], goal_id=goal_id,
                   account_id=task["account_id"],
                   session_id=task["session_id"], title=task["title"])
        return copy.deepcopy(task)

    def _task(self, task_id):
        for task in self.data["tasks"]:
            if task.get("id") == task_id:
                return task
        raise BoardError(f"unknown task '{task_id}'")

    def get_task(self, task_id):
        return copy.deepcopy(self._task(task_id))

    def list_tasks(self, goal_id=None, open_only=False):
        return [copy.deepcopy(t) for t in self.data["tasks"]
                if (goal_id is None or t.get("goal_id") == goal_id)
                and (not open_only
                     or t.get("status") in OPEN_TASK_STATUSES)]

    def update_task(self, task_id, **fields):
        allowed = ("status", "note", "last_activity_at", "last_seen_seq",
                   "session_id")
        for key in fields:
            if key not in allowed:
                raise BoardError(f"task field '{key}' is not updatable")
        if "status" in fields and fields["status"] not in TASK_STATUSES:
            raise BoardError(f"unknown task status '{fields['status']}'")
        if "note" in fields and fields["note"] is not None \
                and not isinstance(fields["note"], str):
            raise BoardError("'note' must be a string or null")
        if "last_activity_at" in fields \
                and fields["last_activity_at"] is not None \
                and (isinstance(fields["last_activity_at"], bool)
                     or not isinstance(fields["last_activity_at"],
                                       (int, float))):
            raise BoardError("'last_activity_at' must be epoch ms or null")
        if "last_seen_seq" in fields and (
                isinstance(fields["last_seen_seq"], bool)
                or not isinstance(fields["last_seen_seq"], int)
                or fields["last_seen_seq"] < 0):
            raise BoardError("'last_seen_seq' must be a non-negative int")
        if "session_id" in fields:
            fields["session_id"] = _need_text(fields["session_id"],
                                              "session_id")
        task = self._task(task_id)
        task.update(fields)
        task["updated_at"] = self.now_ms()
        self.save()
        return copy.deepcopy(task)

    def close_task(self, task_id, evidence, status="done"):
        if status not in ("done", "failed"):
            raise BoardError("close status must be 'done' or 'failed'")
        evidence = _need_text(evidence, "evidence")
        task = self._task(task_id)
        if task.get("status") not in OPEN_TASK_STATUSES:
            raise BoardError(f"task '{task_id}' is already closed")
        now = self.now_ms()
        task.update(status=status, evidence=evidence, closed_at=now,
                    updated_at=now)
        goal = self._goal(task["goal_id"])
        siblings = [t for t in self.data["tasks"]
                    if t.get("goal_id") == goal["id"]]
        achieved = bool(siblings) and all(
            t.get("status") == "done" for t in siblings) \
            and goal.get("status") == "pursuing"
        if achieved:
            goal.update(status="achieved", closed_at=now,
                        close_reason="all tasks done", updated_at=now)
        self.save()
        self.audit("task_closed", task_id=task_id, status=status,
                   evidence=evidence)
        if achieved:
            self.audit("goal_status", goal_id=goal["id"],
                       status="achieved", reason="all tasks done")
        return copy.deepcopy(task)

    # -- inbox -----------------------------------------------------------

    def add_inbox(self, kind, text, goal_id=None, task_id=None,
                  account_id=None, approval_id=None):
        kind = _need_text(kind, "kind")
        text = _need_text(text, "text")
        for item in self.data["inbox"]:
            if item.get("resolved_at") is None \
                    and item.get("kind") == kind \
                    and item.get("task_id") == task_id \
                    and item.get("approval_id") == approval_id \
                    and item.get("text") == text:
                return copy.deepcopy(item)
        item = {"id": self._next_id("inbox"), "kind": kind, "text": text,
                "goal_id": goal_id, "task_id": task_id,
                "account_id": account_id, "approval_id": approval_id,
                "created_at": self.now_ms(), "resolved_at": None}
        self.data["inbox"].append(item)
        self.save()
        self.audit("inbox_added", inbox_id=item["id"], kind=kind,
                   goal_id=goal_id, task_id=task_id,
                   approval_id=approval_id)
        return copy.deepcopy(item)

    def list_inbox(self, unresolved_only=True):
        return [copy.deepcopy(i) for i in self.data["inbox"]
                if not unresolved_only or i.get("resolved_at") is None]

    def resolve_inbox(self, inbox_id):
        for item in self.data["inbox"]:
            if item.get("id") == inbox_id:
                if item.get("resolved_at") is None:
                    item["resolved_at"] = self.now_ms()
                    self.save()
                    self.audit("inbox_resolved", inbox_id=inbox_id)
                return copy.deepcopy(item)
        raise BoardError(f"unknown inbox item '{inbox_id}'")

    # -- switches --------------------------------------------------------

    def set_paused(self, paused):
        if not isinstance(paused, bool):
            raise BoardError("'paused' must be a boolean")
        self.data["paused"] = paused
        self.save()
        self.audit("paused" if paused else "resumed")
        return paused

    def set_orchestrator(self, account_id, session_id=None):
        account_id = _opt_text(account_id, "account_id")
        session_id = _opt_text(session_id, "session_id")
        if session_id is None and account_id != self.orchestrator_account:
            # A session belongs to one account; never reuse it elsewhere.
            session_id = None
        elif session_id is None:
            session_id = self.orchestrator_session_id
        self.data["orchestrator_account"] = account_id
        self.data["orchestrator_session_id"] = session_id
        self.save()
        self.audit("orchestrator_set", account_id=account_id,
                   session_id=session_id)

    # -- views -----------------------------------------------------------

    def public(self):
        return {"paused": self.paused,
                "orchestrator_account": self.orchestrator_account,
                "orchestrator_session_id": self.orchestrator_session_id,
                "goals": copy.deepcopy(self.data["goals"]),
                "tasks": copy.deepcopy(self.data["tasks"]),
                "inbox": self.list_inbox(unresolved_only=True)}

    def snapshot(self, events):
        """Only pursuing goals and their open tasks reach the orchestrator."""
        goals = [g for g in self.data["goals"]
                 if g.get("status") == "pursuing"]
        pursuing = {g["id"] for g in goals}
        return {
            "goals": [{k: copy.deepcopy(g.get(k)) for k in (
                "id", "title", "objective", "done_criteria", "budget",
                "usage")} for g in goals],
            "open_tasks": [{k: copy.deepcopy(t.get(k)) for k in (
                "id", "goal_id", "account_id", "session_id", "title",
                "status", "nudge_count", "last_activity_at")}
                for t in self.data["tasks"]
                if t.get("status") in OPEN_TASK_STATUSES
                and t.get("goal_id") in pursuing],
            "events": copy.deepcopy(events or []),
        }

    # -- watchdog bookkeeping --------------------------------------------

    @staticmethod
    def sent_hash(task_id, text):
        return hashlib.sha256(
            f"{task_id}\0{text}".encode("utf-8")).hexdigest()

    def sent_recently(self, digest):
        now = self.now_ms()
        return any(row.get("hash") == digest
                   and now - (row.get("sent_at") or 0) < SENT_DEDUPE_MS
                   for row in self.data["sent_log"])

    def record_sent(self, digest, task_id):
        now = self.now_ms()
        self.data["sent_log"] = [
            row for row in self.data["sent_log"]
            if now - (row.get("sent_at") or 0) < SENT_DEDUPE_MS]
        self.data["sent_log"].append(
            {"hash": digest, "task_id": task_id, "sent_at": now})
        self.save()

    def record_nudge(self, task_id, count_budget=True):
        task = self._task(task_id)
        now = self.now_ms()
        task["nudge_count"] = (task.get("nudge_count") or 0) + 1
        task["last_nudge_at"] = now
        task["last_activity_at"] = now
        task["updated_at"] = now
        if count_budget:
            goal = self._goal(task["goal_id"])
            goal["usage"]["nudges"] = (goal["usage"].get("nudges") or 0) + 1
            goal["updated_at"] = now
        self.save()
        return copy.deepcopy(task)

    def record_round(self, goal_id):
        goal = self._goal(goal_id)
        goal["usage"]["rounds"] = (goal["usage"].get("rounds") or 0) + 1
        goal["updated_at"] = self.now_ms()
        self.save()
        return copy.deepcopy(goal)


# --- decision parsing ------------------------------------------------------

def _action_text(action, field, required=True):
    value = action.get(field)
    if value is None and not required:
        return None
    if not isinstance(value, str) or not value.strip():
        raise BoardError(
            f"action '{action.get('type')}' needs a non-empty '{field}'")
    return value


def parse_decision(text):
    """Extract and validate the orchestrator's {"actions": [...]} reply."""
    if not isinstance(text, str) or not text.strip():
        raise BoardError("decision is empty")
    body = text
    fence = re.search(r"```(?:json)?\s*(.*?)```", text, re.S | re.I)
    if fence:
        body = fence.group(1)
    start = body.find("{")
    if start < 0:
        raise BoardError("decision contains no JSON object")
    try:
        obj, _end = json.JSONDecoder().raw_decode(body[start:])
    except ValueError as e:
        raise BoardError(f"decision is not valid JSON: {e}") from None
    if not isinstance(obj, dict) or not isinstance(obj.get("actions"), list):
        raise BoardError('decision must be an object with an "actions" list')
    actions = []
    for raw in obj["actions"]:
        if not isinstance(raw, dict) or raw.get("type") not in ACTION_TYPES:
            raise BoardError(
                f"unknown action type '{(raw or {}).get('type')}'"
                if isinstance(raw, dict) else "action must be an object")
        kind = raw["type"]
        action = {"type": kind}
        if kind == "send_message":
            action["task_id"] = _action_text(raw, "task_id")
            action["text"] = _action_text(raw, "text")
        elif kind == "decide_approval":
            action["account_id"] = _action_text(raw, "account_id")
            action["approval_id"] = _action_text(raw, "approval_id")
            if raw.get("decision") not in ("approve", "deny"):
                raise BoardError(
                    "decide_approval 'decision' must be approve or deny")
            action["decision"] = raw["decision"]
        elif kind == "close_task":
            action["task_id"] = _action_text(raw, "task_id")
            action["evidence"] = _action_text(raw, "evidence")
            if raw.get("status") is not None:
                if raw["status"] not in ("done", "failed"):
                    raise BoardError(
                        "close_task 'status' must be done or failed")
                action["status"] = raw["status"]
        elif kind == "create_task":
            action["goal_id"] = _action_text(raw, "goal_id")
            action["account_id"] = _action_text(raw, "account_id")
            action["title"] = _action_text(raw, "title")
            for field in ("session_id", "initial_message"):
                value = _action_text(raw, field, required=False)
                if value is not None:
                    action[field] = value
        elif kind == "ask_user":
            action["text"] = _action_text(raw, "text")
            for field in ("goal_id", "task_id"):
                value = _action_text(raw, field, required=False)
                if value is not None:
                    action[field] = value
        actions.append(action)
    return actions


def decision_prompt(snapshot):
    return (
        "You are the orchestrator. Worker accounts do the work; local code "
        "enforces policy and executes your decision. The board snapshot "
        "below is the only source of truth: it lists pursuing goals, open "
        "tasks, and what just happened. Finished tasks are not listed and "
        "must never be asked about again.\n\n"
        "Snapshot:\n"
        + json.dumps(snapshot, ensure_ascii=False, indent=2)
        + "\n\nReply with ONLY one JSON object, no prose, no code fence:\n"
        '{"actions": [...]}\n'
        "Allowed actions:\n"
        '- {"type":"send_message","task_id":"task-N","text":"..."}\n'
        '- {"type":"decide_approval","account_id":"...","approval_id":"...",'
        '"decision":"approve"|"deny"}\n'
        '- {"type":"close_task","task_id":"task-N","evidence":"..."} '
        '(optional "status":"done"|"failed")\n'
        '- {"type":"create_task","goal_id":"goal-N","account_id":"...",'
        '"title":"...","session_id":"optional",'
        '"initial_message":"optional"}\n'
        '- {"type":"ask_user","text":"...","goal_id":"optional",'
        '"task_id":"optional"}\n'
        '- {"type":"noop"}\n'
        "Rules:\n"
        "- Only message tasks listed in open_tasks, by their exact task_id.\n"
        "- Close a task only with concrete evidence from an event or reply.\n"
        "- Approvals involving money, deletion, sending messages, or "
        "credentials are blocked by code and handed to the user; do not "
        "try to approve them.\n"
        "- Never invent account ids or session ids; use only ids in the "
        "snapshot (create_task may omit session_id to start a new chat).\n"
        "- If a worker is idle, nudge it with the goal, done criteria, and "
        "what evidence to report. If nothing is needed, return noop.\n"
    )


# --- goal proposals (orchestrator chat) ------------------------------------
#
# In chat the orchestrator may end a reply with one fenced block:
#   ```orchestrator-proposal {"goal": {...}, "tasks": [...]} ```
# Nothing is created until the user confirms in the UI; the proposal is
# identified by the sha256 of its canonical JSON so confirm/dismiss audit
# events can retire exactly that proposal.

PROPOSAL_MAX_TASKS = 10
_PROPOSAL_RE = re.compile(r"```orchestrator-proposal\s*(.*?)```", re.S)


def validate_proposal(proposal):
    """Normalize a proposal dict or raise BoardError."""
    if not isinstance(proposal, dict):
        raise BoardError("'proposal' must be an object")
    goal = proposal.get("goal")
    if not isinstance(goal, dict):
        raise BoardError("proposal 'goal' must be an object")
    done_criteria = goal.get("done_criteria") or ""
    if not isinstance(done_criteria, str):
        raise BoardError("proposal 'done_criteria' must be a string")
    tasks = proposal.get("tasks")
    if tasks is None:
        tasks = []
    if not isinstance(tasks, list) or len(tasks) > PROPOSAL_MAX_TASKS:
        raise BoardError(
            f"proposal 'tasks' must be a list of at most "
            f"{PROPOSAL_MAX_TASKS} tasks")
    normalized_tasks = []
    for task in tasks:
        if not isinstance(task, dict):
            raise BoardError("proposal tasks must be objects")
        initial = task.get("initial_message") or ""
        if not isinstance(initial, str):
            raise BoardError(
                "proposal task 'initial_message' must be a string")
        normalized_tasks.append({
            "account_id": _need_text(task.get("account_id"), "account_id"),
            "title": _need_text(task.get("title"), "title"),
            "initial_message": initial.strip()})
    return {
        "goal": {"title": _need_text(goal.get("title"), "title"),
                 "objective": _need_text(goal.get("objective"),
                                         "objective"),
                 "done_criteria": done_criteria.strip()},
        "tasks": normalized_tasks}


def proposal_hash(proposal):
    """sha256 of the canonical {goal, tasks} JSON (hash field ignored)."""
    normalized = validate_proposal(proposal)
    canonical = json.dumps(normalized, sort_keys=True,
                           ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def parse_proposal(text):
    """(clean_text, proposal|None): strip proposal fences from a reply.

    The last valid block wins; invalid blocks are still stripped so raw
    JSON never shows in the transcript, they just yield no proposal.
    """
    if not isinstance(text, str):
        return "", None
    proposal = None
    for match in _PROPOSAL_RE.finditer(text):
        try:
            candidate = validate_proposal(json.loads(match.group(1)))
        except (ValueError, BoardError):
            continue
        proposal = candidate
    clean = _PROPOSAL_RE.sub("", text)
    clean = re.sub(r"\n{3,}", "\n\n", clean).strip()
    return clean, proposal


# --- audit activity lines --------------------------------------------------
#
# One short English line per meaningful audit row, for the chat activity
# feed and the detail panels. Noisy rows (decision rounds, chat sends,
# inbox resolutions) map to None and are dropped by the caller.

def _short(text, limit=160):
    text = " ".join(str(text or "").split())
    return text if len(text) <= limit else text[:limit - 1].rstrip() + "…"


def activity_text(board, row, account_labels=None):
    """Map one audit row to a display line, or None to skip it."""
    if not isinstance(row, dict):
        return None
    labels = account_labels or {}
    goals = {g.get("id"): g for g in board.data.get("goals") or []}
    tasks = {t.get("id"): t for t in board.data.get("tasks") or []}
    inbox = {i.get("id"): i for i in board.data.get("inbox") or []}

    def account_name(account_id):
        return labels.get(account_id) or account_id or "worker"

    def task_title(task_id, fallback=None):
        task = tasks.get(task_id) or {}
        return task.get("title") or fallback or task_id or "task"

    def goal_title(goal_id, fallback=None):
        goal = goals.get(goal_id) or {}
        return goal.get("title") or fallback or goal_id or "goal"

    event = row.get("event")
    action = row.get("action") if isinstance(row.get("action"), dict) \
        else {}
    if event == "action_executed":
        kind = action.get("type")
        if kind == "send_message":
            task = tasks.get(action.get("task_id")) or {}
            return (f"Sent to worker {account_name(task.get('account_id'))} "
                    f"({task_title(action.get('task_id'))})")
        if kind == "close_task":
            return (f"Closed task {task_title(action.get('task_id'))} "
                    f"— evidence: {_short(action.get('evidence'))}")
        if kind == "create_task":
            return (f"Created task {action.get('title') or 'task'} for "
                    f"worker {account_name(action.get('account_id'))}")
        if kind == "ask_user":
            return f"Asked you: {_short(action.get('text'))}"
        if kind == "decide_approval":
            verb = "Approved" if action.get("decision") == "approve" \
                else "Denied"
            return (f"{verb} an approval on "
                    f"{account_name(action.get('account_id'))}")
        return None  # noop and anything unknown: noise
    if event == "action_blocked":
        return f"Blocked: {_short(row.get('reason') or 'action blocked')}"
    if event == "action_error":
        return f"Error: {_short(row.get('error'))}"
    if event == "task_closed":
        return (f"Closed task {task_title(row.get('task_id'))} "
                f"— evidence: {_short(row.get('evidence'))}")
    if event == "task_added":
        return (f"Created task {row.get('title') or 'task'} for worker "
                f"{account_name(row.get('account_id'))}")
    if event == "task_nudged":
        return f"Nudged {task_title(row.get('task_id'))}"
    if event == "goal_added":
        return f"Added goal {row.get('title') or goal_title(row.get('goal_id'))}"
    if event == "goal_status":
        line = (f"Goal {goal_title(row.get('goal_id'))} is now "
                f"{row.get('status')}")
        if row.get("reason"):
            line += f" — {_short(row['reason'])}"
        return line
    if event == "goal_budget":
        return f"Updated budget for goal {goal_title(row.get('goal_id'))}"
    if event == "inbox_added":
        kind = row.get("kind")
        item = inbox.get(row.get("inbox_id")) or {}
        text = _short(item.get("text"))
        if kind == "ask_user":
            return f"Asked you: {text}" if text else "Asked you a question"
        if kind == "budget":
            return f"Budget limit: {text}" if text else "Budget limit hit"
        if kind == "approval":
            return (f"Approval needs you: {text}" if text
                    else "Approval needs your decision")
        return None
    if event == "proposal_confirmed":
        return (f"Confirmed proposal — created goal "
                f"{goal_title(row.get('goal_id'))}")
    if event == "proposal_dismissed":
        return "Dismissed a goal proposal"
    if event == "orchestrator_set" and row.get("account_id"):
        return f"Orchestrator set to {account_name(row['account_id'])}"
    if event == "paused":
        return "Watchdog paused"
    if event == "resumed":
        return "Watchdog resumed"
    return None


# --- watchdog --------------------------------------------------------------

def _messages(result):
    if isinstance(result, dict):
        rows = result.get("messages")
        return rows if isinstance(rows, list) else []
    return result if isinstance(result, list) else []


def _max_seq(messages):
    return max([m.get("seq") or 0 for m in messages
                if isinstance(m, dict)] or [0])


def _final_assistant(messages, after_seq):
    best = None
    for m in messages:
        if not isinstance(m, dict) or m.get("role") != "assistant":
            continue
        if not m.get("final", True):
            continue
        if (m.get("seq") or 0) <= after_seq:
            continue
        if best is None or (m.get("seq") or 0) > (best.get("seq") or 0):
            best = m
    return best


def _approval_risk(row):
    # Imported lazily: bridge imports this module for its board methods.
    from .bridge import approval_risk
    return approval_risk(row)


class Watchdog:
    """Wakes the orchestrator on worker events; executes via policy."""

    def __init__(self, supervisor, board, dry_run=False, idle_seconds=1800,
                 reply_timeout=300, clock=None, sleep=None):
        self.supervisor = supervisor
        self.board = board
        self.dry_run = dry_run
        self.idle_seconds = idle_seconds
        self.reply_timeout = reply_timeout
        self.clock = clock or time.time
        self.sleep = sleep or time.sleep
        # Event dedupe within this process: an approval or idle task that
        # already woke the orchestrator does not re-wake it every tick.
        self._event_seen = {}

    def _now_ms(self):
        return int(self.clock() * 1000)

    def _dispatch(self, method, params):
        return self.supervisor.dispatch(method, params)

    def _seen_recently(self, key):
        at = self._event_seen.get(key)
        return at is not None and self.clock() - at <= self.idle_seconds

    def _mark_seen(self, key):
        self._event_seen[key] = self.clock()

    # -- budget ----------------------------------------------------------

    def _budget_reason(self, goal, usage_cache):
        budget, usage = goal.get("budget") or {}, goal.get("usage") or {}
        if budget.get("max_minutes") is not None:
            started = usage.get("started_at") or goal.get("created_at") or 0
            if self._now_ms() - started > budget["max_minutes"] * 60_000:
                return f"max_minutes {budget['max_minutes']} exceeded"
        if budget.get("max_rounds") is not None \
                and (usage.get("rounds") or 0) >= budget["max_rounds"]:
            return f"max_rounds {budget['max_rounds']} reached"
        if budget.get("max_nudges") is not None \
                and (usage.get("nudges") or 0) >= budget["max_nudges"]:
            return f"max_nudges {budget['max_nudges']} reached"
        quota = budget.get("quota_percent")
        if quota is not None:
            account = goal.get("orchestrator_account") \
                or self.board.orchestrator_account
            if account:
                if account not in usage_cache:
                    try:
                        result = self._dispatch(
                            "account_usage", {"account_id": account})
                    except Exception:
                        result = {}
                    usage_row = (result or {}).get("usage") \
                        if isinstance(result, dict) else None
                    if not isinstance(usage_row, dict):
                        usage_row = result if isinstance(result, dict) else {}
                    usage_cache[account] = usage_row.get("percent_used")
                percent = usage_cache[account]
                if isinstance(percent, (int, float)) \
                        and not isinstance(percent, bool) \
                        and percent >= quota:
                    return f"quota_percent {quota} reached ({percent}% used)"
        return None

    def _limit_goal(self, goal, reason, events=None):
        self.board.set_goal_status(goal["id"], "budget_limited",
                                   reason=reason)
        self.board.add_inbox(
            "budget",
            f"Goal '{goal.get('title')}' paused: budget limit ({reason}).",
            goal_id=goal["id"])
        self.board.audit("budget_limited", goal_id=goal["id"],
                         reason=reason)
        if events is not None:
            events.append({"type": "budget", "goal_id": goal["id"],
                           "reason": reason})

    # -- event collection --------------------------------------------------

    def _collect(self, report):
        result = self._dispatch("accounts", {})
        rows = {}
        for row in (result or {}).get("accounts") or []:
            if isinstance(row, dict) and row.get("id"):
                rows[row["id"]] = row
        events = []
        usage_cache = {}
        approvals_cache = {}
        pursuing = []
        for goal in self.board.list_goals(status="pursuing"):
            reason = self._budget_reason(goal, usage_cache)
            if reason:
                self._limit_goal(goal, reason, events)
            else:
                pursuing.append(goal)
        pursuing_ids = {g["id"] for g in pursuing}
        now_ms = self._now_ms()
        for task in self.board.list_tasks(open_only=True):
            if task.get("goal_id") not in pursuing_ids:
                continue
            row = rows.get(task.get("account_id")) or {}
            pending = row.get("pending_approvals")
            if not isinstance(pending, int) or isinstance(pending, bool):
                pending = row.get("approvals") \
                    if isinstance(row.get("approvals"), int) else 0
            activity = row.get("activity")
            offline = not row or activity in ("offline", "auth") \
                or row.get("connection") in ("offline", "auth_needed") \
                or row.get("status") == "signed_out"
            if pending > 0:
                status = "waiting_approval"
            elif row.get("working"):
                status = "working"
            elif offline:
                status = "blocked"
            else:
                status = "open"
            fields = {"status": status}
            last_activity = row.get("last_activity_at")
            if isinstance(last_activity, (int, float)) \
                    and not isinstance(last_activity, bool) \
                    and last_activity > 0:
                fields["last_activity_at"] = int(last_activity)
            task = self.board.update_task(task["id"], **fields)

            replied = False
            if pending > 0:
                account = task["account_id"]
                if account not in approvals_cache:
                    try:
                        got = self._dispatch("approvals",
                                             {"account_id": account})
                        approvals_cache[account] = \
                            (got or {}).get("pending") or []
                    except Exception as e:
                        approvals_cache[account] = []
                        report["errors"].append(
                            f"approvals for {account}: {e}")
                reduced = []
                for approval in approvals_cache[account]:
                    if not isinstance(approval, dict):
                        continue
                    reduced.append({
                        "id": approval.get("id")
                        or approval.get("approval_id"),
                        "title": approval.get("title"),
                        "risk": _approval_risk(approval)})
                fresh = [a for a in reduced
                         if not self._seen_recently(
                             ("approval", task["id"], a["id"]))]
                if fresh or not reduced:
                    if not reduced:
                        self._mark_seen(("approval", task["id"], None))
                    for approval in fresh:
                        self._mark_seen(
                            ("approval", task["id"], approval["id"]))
                    events.append({
                        "type": "approval_waiting", "task_id": task["id"],
                        "goal_id": task["goal_id"],
                        "account_id": task["account_id"],
                        "approvals": fresh or reduced})

            reply = None
            try:
                if offline:
                    raise BoardError("account offline")
                opened = self._dispatch("open", {
                    "account_id": task["account_id"],
                    "session_id": task["session_id"],
                    "title": task["title"], "limit": 20})
                reply = _final_assistant(_messages(opened),
                                         task.get("last_seen_seq") or 0)
            except BoardError:
                pass  # offline: status already says blocked
            except Exception as e:
                report["errors"].append(
                    f"open task {task['id']} session: {e}")
            if reply is not None:
                replied = True
                excerpt = (reply.get("text") or "")[:EXCERPT_CHARS]
                fields = {"last_seen_seq": reply.get("seq") or 0}
                if isinstance(reply.get("at_ms"), (int, float)):
                    fields["last_activity_at"] = int(reply["at_ms"])
                self.board.update_task(task["id"], **fields)
                events.append({
                    "type": "worker_reply", "task_id": task["id"],
                    "goal_id": task["goal_id"],
                    "account_id": task["account_id"],
                    "seq": reply.get("seq"), "excerpt": excerpt,
                    "text": excerpt})

            if not replied and not row.get("working") and pending == 0 \
                    and not offline:
                reference = max(task.get("last_activity_at") or 0,
                                task.get("created_at") or 0,
                                task.get("last_nudge_at") or 0)
                cooldown_ok = not task.get("last_nudge_at") or \
                    now_ms - task["last_nudge_at"] \
                    > self.idle_seconds * 1000
                if now_ms - reference > self.idle_seconds * 1000 \
                        and cooldown_ok \
                        and not self._seen_recently(("idle", task["id"])):
                    self._mark_seen(("idle", task["id"]))
                    events.append({
                        "type": "worker_idle", "task_id": task["id"],
                        "goal_id": task["goal_id"],
                        "account_id": task["account_id"],
                        "idle_seconds": int((now_ms - reference) / 1000)})
        return rows, pursuing, events

    # -- orchestrator round ------------------------------------------------

    def _open_messages(self, account_id, session_id, title=None):
        result = self._dispatch("open", {
            "account_id": account_id, "session_id": session_id,
            "title": title, "limit": 20})
        return _messages(result)

    def _ask_orchestrator(self, account, prompt):
        """Send one prompt to the orchestrator session; return reply text."""
        session_id = self.board.orchestrator_session_id
        if not session_id:
            created = self._dispatch("new_chat", {
                "account_id": account, "title": "Orchestrator"})
            chat = (created or {}).get("chat") or {}
            session_id = chat.get("session_id") or created.get("session_id")
            if not session_id:
                raise BoardError("new_chat returned no session id")
            self.board.set_orchestrator(account, session_id)
        baseline = _max_seq(self._open_messages(account, session_id,
                                                "Orchestrator"))
        self._dispatch("send", {"account_id": account,
                                "session_id": session_id, "text": prompt})
        deadline = self.clock() + self.reply_timeout
        while True:
            reply = _final_assistant(
                self._open_messages(account, session_id, "Orchestrator"),
                baseline)
            if reply is not None and (reply.get("text") or "").strip():
                return reply["text"]
            remaining = deadline - self.clock()
            if remaining <= 0:
                raise TimeoutError(
                    f"orchestrator did not reply within "
                    f"{self.reply_timeout}s")
            self.sleep(min(2, remaining))

    # -- action execution ----------------------------------------------------

    def _send_to_task(self, task, text, count_budget):
        """Open the task's exact session and send; sent_log first."""
        digest = Board.sent_hash(task["id"], text)
        self.board.record_sent(digest, task["id"])
        baseline = _max_seq(self._open_messages(
            task["account_id"], task["session_id"], task["title"]))
        self._dispatch("send", {"account_id": task["account_id"],
                                "session_id": task["session_id"],
                                "text": text})
        if (task.get("last_seen_seq") or 0) < baseline:
            self.board.update_task(task["id"], last_seen_seq=baseline)
        if count_budget:
            self.board.record_nudge(task["id"])
        else:
            self.board.update_task(task["id"],
                                   last_activity_at=self._now_ms())
        self.board.update_task(task["id"], status="working")

    def _execute(self, action, rows, report):
        kind = action["type"]
        board = self.board

        def blocked(reason):
            entry = {**action, "reason": reason}
            report["actions_blocked"].append(entry)
            board.audit("action_blocked", action=action, reason=reason)

        def executed(**extra):
            entry = {**action, **extra}
            report["actions_executed"].append(entry)
            board.audit("action_executed", action=action, **extra)

        try:
            if kind == "noop":
                executed()
            elif kind == "ask_user":
                for field, getter in (("goal_id", board.get_goal),
                                      ("task_id", board.get_task)):
                    if action.get(field):
                        getter(action[field])
                item = board.add_inbox("ask_user", action["text"],
                                       goal_id=action.get("goal_id"),
                                       task_id=action.get("task_id"))
                executed(inbox_id=item["id"])
            elif kind == "send_message":
                task = board.get_task(action["task_id"])
                goal = board.get_goal(task["goal_id"])
                if task["status"] not in OPEN_TASK_STATUSES:
                    return blocked(f"task {task['id']} is closed")
                if goal["status"] != "pursuing":
                    return blocked(f"goal {goal['id']} is {goal['status']}")
                digest = Board.sent_hash(task["id"], action["text"])
                if board.sent_recently(digest):
                    return blocked("duplicate message within 24h")
                max_nudges = (goal.get("budget") or {}).get("max_nudges")
                if max_nudges is not None and \
                        (goal["usage"].get("nudges") or 0) >= max_nudges:
                    self._limit_goal(
                        goal, f"max_nudges {max_nudges} reached")
                    return blocked("nudge budget exhausted")
                self._send_to_task(task, action["text"], count_budget=True)
                executed()
            elif kind == "decide_approval":
                account = action["account_id"]
                got = self._dispatch("approvals", {"account_id": account})
                approval = next(
                    (a for a in (got or {}).get("pending") or []
                     if isinstance(a, dict) and (
                         a.get("id") or a.get("approval_id"))
                     == action["approval_id"]), None)
                if approval is None:
                    return blocked("approval is no longer pending")
                if _approval_risk(approval) == "never":
                    task = next(
                        (t for t in board.list_tasks(open_only=True)
                         if t["account_id"] == account and (
                             not approval.get("session_id")
                             or t["session_id"]
                             == approval.get("session_id"))), None)
                    item = board.add_inbox(
                        "approval",
                        "Approval needs your decision: "
                        f"{approval.get('title') or action['approval_id']}",
                        goal_id=task["goal_id"] if task else None,
                        task_id=task["id"] if task else None,
                        account_id=account,
                        approval_id=action["approval_id"])
                    return blocked(
                        f"never-list approval handed to user "
                        f"({item['id']})")
                options = approval.get("options") or []
                if action["decision"] == "approve":
                    option = next((o for o in options
                                   if o.get("kind") == "allow_once"), None)
                    if option is None:
                        return blocked(
                            "no allow_once option; refusing allow_always")
                else:
                    option = next((o for o in options if o.get("kind")
                                   in ("deny", "reject")), None)
                    if option is None:
                        return blocked("no deny/reject option offered")
                params = {"account_id": account,
                          "id": action["approval_id"],
                          "decision": option["kind"],
                          "revision": approval.get("revision")}
                if option.get("scope"):
                    params["scope"] = option["scope"]
                self._dispatch("approval_decide", params)
                executed(decision_kind=option["kind"])
            elif kind == "close_task":
                board.close_task(action["task_id"], action["evidence"],
                                 status=action.get("status") or "done")
                executed()
            elif kind == "create_task":
                goal = board.get_goal(action["goal_id"])
                if goal["status"] != "pursuing":
                    return blocked(f"goal {goal['id']} is {goal['status']}")
                if rows and action["account_id"] not in rows:
                    return blocked(
                        f"unknown account '{action['account_id']}'")
                session_id = action.get("session_id")
                if not session_id:
                    created = self._dispatch("new_chat", {
                        "account_id": action["account_id"],
                        "title": action["title"]})
                    chat = (created or {}).get("chat") or {}
                    session_id = chat.get("session_id") \
                        or created.get("session_id")
                    if not session_id:
                        return blocked("new_chat returned no session id")
                task = board.add_task(goal["id"], action["account_id"],
                                      session_id, action["title"])
                if action.get("initial_message"):
                    try:
                        self._send_to_task(task,
                                           action["initial_message"],
                                           count_budget=False)
                    except Exception as e:
                        report["errors"].append(
                            f"initial message for {task['id']}: {e}")
                        board.audit("action_error", action=action,
                                    task_id=task["id"], error=str(e))
                executed(task_id=task["id"], session_id=session_id)
        except BoardError as e:
            blocked(str(e))
        except Exception as e:
            report["errors"].append(f"{kind}: {e}")
            board.audit("action_error", action=action, error=str(e))
            report["actions_blocked"].append(
                {**action, "reason": f"error: {e}"})

    # -- tick / run ----------------------------------------------------------

    def tick(self):
        report = {"paused": False, "dry_run": self.dry_run, "events": [],
                  "actions_executed": [], "actions_blocked": [],
                  "errors": [], "decision_round": False}
        if self.board.path is not None:
            self.board.load()
        if self.board.paused:
            report["paused"] = True
            return report
        try:
            rows, pursuing, events = self._collect(report)
        except Exception as e:
            report["errors"].append(f"collect: {e}")
            return report
        report["events"] = events
        if not events:
            return report
        snapshot = self.board.snapshot(events)
        if self.dry_run:
            report["snapshot"] = snapshot
            return report
        account = next((g.get("orchestrator_account") for g in pursuing
                        if g.get("orchestrator_account")), None) \
            or self.board.orchestrator_account \
            or next((g.get("orchestrator_account")
                     for g in self.board.list_goals()
                     if g.get("orchestrator_account")), None)
        if not account:
            self.board.add_inbox(
                "ask_user",
                "Orchestrator events are waiting but no orchestrator "
                "account is configured.")
            report["errors"].append("no orchestrator account configured")
            self.board.audit("decision_skipped",
                             reason="no orchestrator account")
            return report
        report["decision_round"] = True
        self.board.audit("decision_round", account_id=account,
                         events=[e.get("type") for e in events])
        try:
            reply = self._ask_orchestrator(account,
                                           decision_prompt(snapshot))
            try:
                actions = parse_decision(reply)
            except BoardError as first_error:
                self.board.audit("decision_parse_failed",
                                 error=str(first_error))
                reply = self._ask_orchestrator(
                    account,
                    "Your previous reply was not a valid decision "
                    f"({first_error}). Reply again with ONLY one JSON "
                    'object: {"actions": [...]} using the allowed '
                    "action types and required fields.")
                actions = parse_decision(reply)
        except (BoardError, TimeoutError) as e:
            self.board.add_inbox(
                "ask_user",
                f"Orchestrator decision failed: {e}. "
                "Events are waiting on the board.")
            report["errors"].append(str(e))
            self.board.audit("decision_failed", error=str(e))
            self._count_rounds(snapshot)
            return report
        except Exception as e:
            report["errors"].append(f"orchestrator: {e}")
            self.board.audit("decision_failed", error=str(e))
            return report
        for action in actions:
            self._execute(action, rows, report)
        self._count_rounds(snapshot)
        return report

    def _count_rounds(self, snapshot):
        for goal_row in snapshot.get("goals") or []:
            try:
                goal = self.board.record_round(goal_row["id"])
            except BoardError:
                continue
            max_rounds = (goal.get("budget") or {}).get("max_rounds")
            if goal.get("status") == "pursuing" \
                    and max_rounds is not None \
                    and (goal["usage"].get("rounds") or 0) >= max_rounds:
                self._limit_goal(goal, f"max_rounds {max_rounds} reached")

    def run(self, interval=60, once=False):
        while True:
            report = self.tick()
            if once:
                return report
            self.sleep(interval)

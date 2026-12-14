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
import unicodedata

GOAL_STATUSES = ("drafting", "pursuing", "paused", "achieved", "unmet",
                 "budget_limited")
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
    return {"version": 2, "paused": False, "orchestrator_account": None,
            "orchestrator_session_id": None, "selected_goal_id": None,
            "account_aliases": {},
            "counters": {"goal": 0, "task": 0, "inbox": 0, "needs": 0},
            "goals": [], "tasks": [], "inbox": [], "sent_log": []}


# --- aliases / tags ---------------------------------------------------------
#
# Every account, goal and task gets a very short stable alias on the board
# (``@sqr`` for "Ship Q3 report"). Aliases are unique across all three kinds
# so an @tag is never ambiguous, and ``@n1``/``@n2``… is reserved for
# Needs-You inbox codes. Users may rename an alias; the board validates
# uniqueness and persists it, so it survives restarts and label changes.

_ALIAS_RE = re.compile(r"^[a-z][a-z0-9_-]{0,15}$")
_NEEDS_RE = re.compile(r"^n[0-9]+$")
_TAG_RE = re.compile(r"@([A-Za-z][A-Za-z0-9_-]*)")
_RESERVED_ALIASES = {"all", "me", "orchestrator", "needs", "inbox"}


def _alias_words(label):
    text = unicodedata.normalize("NFKD", str(label or ""))
    text = "".join(c for c in text if not unicodedata.combining(c))
    return re.findall(r"[a-z0-9]+", text.lower())


def alias_base(label, fallback="x"):
    """Very short alias stem from a label/title (uniqueness added later)."""
    words = _alias_words(label)
    if not words:
        return fallback
    if len(words) == 1:
        return words[0][:3]
    return "".join(w[0] for w in words[:4])


def validate_alias(alias):
    if not isinstance(alias, str):
        raise BoardError("'alias' must be a string")
    alias = alias.strip().lstrip("@").lower()
    if not _ALIAS_RE.match(alias):
        raise BoardError(
            "'alias' must be 1-16 chars: a letter, then letters/digits/-/_")
    if _NEEDS_RE.match(alias) or alias in _RESERVED_ALIASES:
        raise BoardError(f"alias '@{alias}' is reserved")
    return alias


def parse_tags(text):
    """@tags mentioned in free text, lower-cased, de-duplicated, in order."""
    if not isinstance(text, str):
        return []
    seen, out = set(), []
    for match in _TAG_RE.finditer(text):
        tag = match.group(1).lower()
        if tag not in seen:
            seen.add(tag)
            out.append(tag)
    return out


def _text_list(value, field):
    if value is None:
        return []
    if isinstance(value, str):
        return [value.strip()] if value.strip() else []
    if not isinstance(value, list):
        raise BoardError(f"'{field}' must be a list of strings")
    out = []
    for item in value:
        out.append(_need_text(item, field))
    return out


def _assumptions(value):
    """Assumptions keep provenance: user-confirmed vs AI-proposed."""
    if value is None:
        return []
    if not isinstance(value, list):
        raise BoardError("'assumptions' must be a list")
    out = []
    for item in value:
        if isinstance(item, str):
            out.append({"text": _need_text(item, "assumption"),
                        "source": "ai_proposed"})
        elif isinstance(item, dict):
            source = item.get("source") or "ai_proposed"
            if source not in ("user", "ai_proposed", "fast_mode"):
                raise BoardError(
                    "assumption 'source' must be user, ai_proposed or "
                    "fast_mode")
            out.append({"text": _need_text(item.get("text"), "assumption"),
                        "source": source})
        else:
            raise BoardError("assumptions must be strings or objects")
    return out


def normalize_spec(spec=None, objective="", done_criteria=""):
    """Goal spec/contract stored on the board (drafting flow)."""
    if spec is None:
        spec = {}
    if not isinstance(spec, dict):
        raise BoardError("'spec' must be an object")
    criteria = spec.get("acceptance_criteria")
    if criteria is None:
        criteria = done_criteria
    status = spec.get("status") or "draft"
    if status not in ("draft", "ready", "approved"):
        raise BoardError("spec 'status' must be draft, ready or approved")
    return {
        "objective": (spec.get("objective") or objective or "").strip()
        if isinstance(spec.get("objective") or objective or "", str)
        else _need_text(spec.get("objective"), "objective"),
        "scope_in": _text_list(spec.get("scope_in"), "scope_in"),
        "scope_out": _text_list(spec.get("scope_out"), "scope_out"),
        "acceptance_criteria": _text_list(criteria, "acceptance_criteria"),
        "constraints": _text_list(spec.get("constraints"), "constraints"),
        "assumptions": _assumptions(spec.get("assumptions")),
        "open_questions": _text_list(spec.get("open_questions"),
                                     "open_questions"),
        "status": status,
        "approved_at": spec.get("approved_at"),
        "fast": bool(spec.get("fast")),
    }


def validate_question_set(questions):
    """Structured clarifying questions: <=4, 2-4 options + free text."""
    if not isinstance(questions, list) or not questions \
            or len(questions) > 4:
        raise BoardError("'questions' must be a list of 1-4 questions")
    out = []
    for index, raw in enumerate(questions, 1):
        if not isinstance(raw, dict):
            raise BoardError("each question must be an object")
        options_raw = raw.get("options")
        if not isinstance(options_raw, list) \
                or not 2 <= len(options_raw) <= 4:
            raise BoardError("each question needs 2-4 options")
        options = []
        for opt_index, opt in enumerate(options_raw):
            if isinstance(opt, str):
                options.append({"id": chr(ord("a") + opt_index),
                                "label": _need_text(opt, "option")})
            elif isinstance(opt, dict):
                options.append({
                    "id": str(opt.get("id")
                              or chr(ord("a") + opt_index)),
                    "label": _need_text(opt.get("label"), "option"),
                    **({"description": opt["description"]}
                       if isinstance(opt.get("description"), str)
                       and opt["description"].strip() else {})})
            else:
                raise BoardError("question options must be strings/objects")
        recommendation = raw.get("recommendation")
        if recommendation is not None and not isinstance(recommendation,
                                                         str):
            raise BoardError("'recommendation' must be a string")
        out.append({
            "id": str(raw.get("id") or f"q{index}"),
            "question": _need_text(raw.get("question"), "question"),
            "options": options,
            "allow_free_text": raw.get("allow_free_text", True) is not False,
            "recommendation": (recommendation or "").strip() or None,
            "answer": raw.get("answer"),
        })
    return out


_VAGUE_MARKERS = ("maybe", "something", "somehow", "improve", "optimize",
                  "optimise", "better", "stuff", "thing", "etc",
                  "tối ưu", "cải thiện", "làm cái", "gì đó", "cho tốt")


def ask_needs_spec(prompt, spec=None):
    """Short/vague asks go through drafting; detailed ones may not."""
    text = (prompt or "").strip()
    if spec and (spec.get("acceptance_criteria")
                 or spec.get("scope_in")):
        return False
    words = text.split()
    if len(words) < 8 or len(text) < 60:
        return True
    lowered = text.lower()
    return any(marker in lowered for marker in _VAGUE_MARKERS)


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
        self._ensure_all()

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
        for key in ("goal", "task", "inbox", "needs"):
            if not isinstance(data["counters"].get(key), int):
                data["counters"][key] = 0
        if not isinstance(data.get("account_aliases"), dict):
            data["account_aliases"] = {}
        self.data = data
        if self._ensure_all():
            self.save()
        return self.data

    # -- migration / derived board state -----------------------------------

    def _taken_aliases(self, exclude=None):
        taken = set()
        for account_id, row in (self.data.get("account_aliases")
                                or {}).items():
            alias = row.get("alias") if isinstance(row, dict) else row
            if alias and exclude != ("account", account_id):
                taken.add(alias)
        for kind, rows in (("goal", self.data["goals"]),
                           ("task", self.data["tasks"])):
            for row in rows:
                if row.get("alias") and exclude != (kind, row.get("id")):
                    taken.add(row["alias"])
        return taken

    def _unique_alias(self, label, fallback, exclude=None):
        base = alias_base(label, fallback)
        if _NEEDS_RE.match(base) or base in _RESERVED_ALIASES:
            base = base + "x"
        taken = self._taken_aliases(exclude=exclude)
        if base not in taken:
            return base
        n = 2
        while f"{base}{n}" in taken:
            n += 1
        return f"{base}{n}"

    def _ensure_all(self):
        """Backfill alias/spec/context/needs codes; True if changed."""
        changed = False
        for goal in self.data["goals"]:
            if not goal.get("alias"):
                goal["alias"] = self._unique_alias(
                    goal.get("title"), "g", exclude=("goal", goal.get("id")))
                changed = True
            if "orchestrator_session_id" not in goal:
                goal["orchestrator_session_id"] = None
                changed = True
            if not isinstance(goal.get("spec"), dict):
                goal["spec"] = normalize_spec(
                    None, goal.get("objective") or "",
                    goal.get("done_criteria") or "")
                if goal.get("status") != "drafting":
                    goal["spec"]["status"] = "approved"
                changed = True
            if not isinstance(goal.get("question_sets"), list):
                goal["question_sets"] = []
                changed = True
            if not isinstance(goal.get("context"), dict):
                goal["context"] = {"summary": "", "decisions": []}
                changed = True
            before = json.dumps(goal["context"], sort_keys=True,
                                default=str)
            self._refresh_context(goal)
            if json.dumps(goal["context"], sort_keys=True,
                          default=str) != before:
                changed = True
        for task in self.data["tasks"]:
            if not task.get("alias"):
                task["alias"] = self._unique_alias(
                    task.get("title"), "t", exclude=("task", task.get("id")))
                changed = True
        for item in self.data["inbox"]:
            if not item.get("code"):
                self.data["counters"]["needs"] += 1
                item["code"] = f"n{self.data['counters']['needs']}"
                changed = True
            else:
                match = _NEEDS_RE.match(str(item["code"]))
                if match and int(item["code"][1:]) > \
                        self.data["counters"]["needs"]:
                    self.data["counters"]["needs"] = int(item["code"][1:])
                    changed = True
        return changed

    def _refresh_context(self, goal):
        """Re-derive the goal's context packet from board state.

        The packet is the only goal detail a snapshot carries: objective,
        spec/criteria, task states, recent decisions, evidence, open
        questions and the compressed summary from decision JSON.
        """
        context = goal.setdefault("context", {"summary": "",
                                              "decisions": []})
        spec = goal.get("spec") or {}
        tasks = [t for t in self.data["tasks"]
                 if t.get("goal_id") == goal.get("id")]
        open_questions = list(spec.get("open_questions") or [])
        for item in self.data["inbox"]:
            if item.get("goal_id") == goal.get("id") \
                    and item.get("resolved_at") is None \
                    and item.get("kind") == "ask_user":
                open_questions.append(item.get("text"))
        context.update({
            "goal_id": goal.get("id"), "alias": goal.get("alias"),
            "title": goal.get("title"), "status": goal.get("status"),
            "objective": goal.get("objective"),
            "done_criteria": goal.get("done_criteria"),
            "spec": copy.deepcopy(spec),
            "budget": copy.deepcopy(goal.get("budget")),
            "usage": copy.deepcopy(goal.get("usage")),
            "task_states": [{
                "id": t.get("id"), "alias": t.get("alias"),
                "title": t.get("title"), "status": t.get("status"),
                "account_id": t.get("account_id"),
                "nudge_count": t.get("nudge_count") or 0}
                for t in tasks],
            "evidence": [{"task_id": t.get("id"),
                          "task_alias": t.get("alias"),
                          "status": t.get("status"),
                          "evidence": t.get("evidence")}
                         for t in tasks if t.get("evidence")],
            "open_questions": open_questions,
            "summary": context.get("summary") or "",
            "decisions": (context.get("decisions") or [])[-10:],
            "updated_at": goal.get("updated_at"),
        })
        return context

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
                 orchestrator_account=None, budget=None, status="pursuing",
                 spec=None, questions=None, alias=None, fast=False):
        title = _need_text(title, "title")
        objective = _need_text(objective, "objective")
        if not isinstance(done_criteria, str):
            raise BoardError("'done_criteria' must be a string")
        if status not in GOAL_STATUSES:
            raise BoardError(f"unknown goal status '{status}'")
        merged = dict(DEFAULT_BUDGET)
        if budget is not None:
            merged = _validate_budget(budget, merged, allow_empty=True)
        goal_spec = normalize_spec(spec, objective, done_criteria)
        if fast:
            goal_spec["fast"] = True
            goal_spec["status"] = "approved"
            if not any(a["source"] == "fast_mode"
                       for a in goal_spec["assumptions"]):
                goal_spec["assumptions"].append({
                    "text": "Fast mode: clarifying questions skipped; "
                            "scope/criteria taken from the ask as-is.",
                    "source": "fast_mode"})
            status = "pursuing"
        elif status == "pursuing" and spec is None:
            # Direct/programmatic creation is already an approved ask.
            goal_spec["status"] = "approved"
        question_sets = []
        if questions:
            question_sets.append({
                "id": "qs-1", "created_at": self.now_ms(),
                "questions": validate_question_set(questions)})
        if alias and validate_alias(alias) in self._taken_aliases():
            raise BoardError(f"alias '@{validate_alias(alias)}' is "
                             "already used")
        now = self.now_ms()
        goal = {"id": self._next_id("goal"), "title": title,
                "alias": (validate_alias(alias) if alias else
                          self._unique_alias(title, "g")),
                "objective": objective, "done_criteria": done_criteria,
                "status": status, "budget": merged,
                "usage": {"nudges": 0, "rounds": 0, "started_at": now},
                "orchestrator_account": (
                    _opt_text(orchestrator_account, "orchestrator_account")
                    or self.orchestrator_account),
                "orchestrator_session_id": None,
                "spec": goal_spec, "question_sets": question_sets,
                "context": {"summary": "", "decisions": []},
                "created_at": now, "updated_at": now,
                "closed_at": None, "close_reason": None}
        self.data["goals"].append(goal)
        self._refresh_context(goal)
        self.save()
        self.audit("goal_added", goal_id=goal["id"], alias=goal["alias"],
                   title=title, status=status)
        return copy.deepcopy(goal)

    def create_goal_from_ask(self, prompt, title=None, fast=False,
                             orchestrator_account=None, budget=None,
                             spec=None, questions=None, alias=None):
        """Ask -> goal. Short/vague asks draft a spec + questions first.

        ``fast=True`` (``/goal --fast``) skips questions, records the
        assumption on the spec, and starts pursuing immediately. A
        drafting goal is never nudged by the watchdog; it only starts
        pursuing via :meth:`approve_goal_spec`.
        """
        prompt = _need_text(prompt, "prompt")
        title = (title or " ".join(prompt.split()[:6])).strip()
        drafting = not fast and (questions is not None
                                 or ask_needs_spec(prompt, spec))
        goal_spec = normalize_spec(spec, prompt, "")
        if drafting:
            if not goal_spec["open_questions"]:
                goal_spec["open_questions"] = [
                    "What is in scope, and what is explicitly out?",
                    "What evidence proves this is done?"]
            if questions is None:
                questions = [
                    {"question": "What should the outcome include?",
                     "options": ["Only the ask as written",
                                 "Ask plus obvious follow-through",
                                 "Research first, then decide"],
                     "recommendation": "a"},
                    {"question": "What proves it is done?",
                     "options": ["Evidence linked in chat",
                                 "Tests/checks passing",
                                 "A document or artifact delivered"],
                     "recommendation": "a"},
                    {"question": "Anything explicitly out of scope?",
                     "options": ["Nothing out of scope",
                                 "No external sends/purchases",
                                 "No changes outside the named area"],
                     "recommendation": "b"}]
            if not goal_spec["assumptions"]:
                goal_spec["assumptions"] = [{
                    "text": "Scope and done criteria are not confirmed "
                            "yet; see open questions.",
                    "source": "ai_proposed"}]
        if not drafting and not fast:
            goal_spec["status"] = "approved"
        return self.add_goal(
            title, prompt, done_criteria="; ".join(
                goal_spec["acceptance_criteria"]),
            orchestrator_account=orchestrator_account, budget=budget,
            status="drafting" if drafting else "pursuing",
            spec=goal_spec, questions=questions if drafting else None,
            alias=alias, fast=fast)

    def _goal(self, goal_id):
        # Accept id, alias or @alias everywhere a goal is referenced.
        wanted = str(goal_id or "").strip().lstrip("@")
        for goal in self.data["goals"]:
            if goal.get("id") == wanted or goal.get("alias") == wanted:
                return goal
        raise BoardError(f"unknown goal '{goal_id}'")

    def get_goal(self, goal_id):
        goal = self._goal(goal_id)
        self._refresh_context(goal)
        return copy.deepcopy(goal)

    def list_goals(self, status=None):
        if status is not None and status not in GOAL_STATUSES:
            raise BoardError(f"unknown goal status '{status}'")
        out = []
        for goal in self.data["goals"]:
            if status is None or goal.get("status") == status:
                self._refresh_context(goal)
                row = copy.deepcopy(goal)
                row["tag"] = f"@{goal.get('alias')}"
                out.append(row)
        return out

    def set_goal_status(self, goal_id, status, reason=None):
        if status not in GOAL_STATUSES:
            raise BoardError(f"unknown goal status '{status}'")
        goal = self._goal(goal_id)
        if goal.get("status") == "drafting" and status == "pursuing" \
                and (goal.get("spec") or {}).get("status") != "approved":
            raise BoardError(
                f"goal '@{goal.get('alias')}' is drafting; approve its "
                "spec first (approve_goal_spec)")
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
        self._refresh_context(goal)
        self.save()
        self.audit("goal_status", goal_id=goal["id"],
                   alias=goal.get("alias"), status=status, reason=reason)
        return copy.deepcopy(goal)

    def update_goal_budget(self, goal_id, budget):
        goal = self._goal(goal_id)
        goal["budget"] = _validate_budget(
            budget, {**DEFAULT_BUDGET, **(goal.get("budget") or {})})
        goal["updated_at"] = self.now_ms()
        self._refresh_context(goal)
        self.save()
        self.audit("goal_budget", goal_id=goal["id"],
                   budget=copy.deepcopy(goal["budget"]))
        return copy.deepcopy(goal)

    def goal_budget_status(self, goal_id):
        """Per-goal budget/quota view (limits are never shared)."""
        goal = self._goal(goal_id)
        budget, usage = goal.get("budget") or {}, goal.get("usage") or {}

        def remaining(key, used):
            return None if budget.get(key) is None else max(
                0, budget[key] - (usage.get(used) or 0))

        return {"goal_id": goal["id"], "alias": goal.get("alias"),
                "budget": copy.deepcopy(budget),
                "usage": copy.deepcopy(usage),
                "remaining": {"nudges": remaining("max_nudges", "nudges"),
                              "rounds": remaining("max_rounds", "rounds")},
                "quota_percent": budget.get("quota_percent")}

    # -- aliases / tags ----------------------------------------------------

    def ensure_account_alias(self, account_id, label=None):
        account_id = _need_text(account_id, "account_id")
        aliases = self.data.setdefault("account_aliases", {})
        row = aliases.get(account_id)
        if isinstance(row, dict) and row.get("alias"):
            if label and row.get("label") != label:
                row["label"] = label
                self.save()
            return row["alias"]
        if isinstance(row, str) and row:
            aliases[account_id] = {"alias": row, "label": label}
            self.save()
            return row
        alias = self._unique_alias(label or account_id, "a")
        aliases[account_id] = {"alias": alias, "label": label}
        self.save()
        self.audit("alias_set", kind="account", id=account_id, alias=alias)
        return alias

    def account_alias(self, account_id, label=None):
        return self.ensure_account_alias(account_id, label)

    def list_account_aliases(self, accounts=None):
        out = []
        seen = set()
        for row in accounts or []:
            if isinstance(row, dict) and row.get("id"):
                seen.add(row["id"])
                alias = self.ensure_account_alias(
                    row["id"], row.get("label"))
                out.append({"account_id": row["id"], "alias": alias,
                            "tag": f"@{alias}",
                            "label": row.get("label")})
        for account_id, row in (self.data.get("account_aliases")
                                or {}).items():
            if account_id not in seen:
                alias = row.get("alias") if isinstance(row, dict) else row
                out.append({"account_id": account_id, "alias": alias,
                            "tag": f"@{alias}",
                            "label": row.get("label")
                            if isinstance(row, dict) else None})
        return out

    def set_alias(self, kind, entity_id, alias):
        """Rename an account/goal/task alias; uniqueness is global."""
        if kind not in ("account", "goal", "task"):
            raise BoardError("'kind' must be account, goal or task")
        alias = validate_alias(alias)
        if kind == "account":
            entity_id = _need_text(entity_id, "account_id")
            self.ensure_account_alias(entity_id)
        elif kind == "goal":
            entity_id = self._goal(entity_id)["id"]
        else:
            entity_id = self._task(entity_id)["id"]
        if alias in self._taken_aliases(exclude=(kind, entity_id)):
            raise BoardError(f"alias '@{alias}' is already used")
        if kind == "account":
            self.data["account_aliases"][entity_id]["alias"] = alias
        elif kind == "goal":
            goal = self._goal(entity_id)
            goal["alias"] = alias
            goal["updated_at"] = self.now_ms()
            self._refresh_context(goal)
        else:
            self._task(entity_id)["alias"] = alias
        self.save()
        self.audit("alias_set", kind=kind, id=entity_id, alias=alias,
                   goal_id=entity_id if kind == "goal" else None)
        return {"kind": kind, "id": entity_id, "alias": alias,
                "tag": f"@{alias}"}

    def resolve_tag(self, tag):
        """@alias / id / @n1 -> {kind, id, alias, tag, ...} or None."""
        wanted = str(tag or "").strip().lstrip("@").lower()
        if not wanted:
            return None
        if _NEEDS_RE.match(wanted):
            item = next((i for i in self.data["inbox"]
                         if i.get("code") == wanted), None)
            if item:
                return {"kind": "needs_you", "id": item["id"],
                        "code": wanted, "alias": wanted,
                        "tag": f"@{wanted}", "goal_id": item.get("goal_id"),
                        "task_id": item.get("task_id"),
                        "account_id": item.get("account_id")}
            return None
        for goal in self.data["goals"]:
            if wanted in (goal.get("id"), goal.get("alias")):
                return {"kind": "goal", "id": goal["id"],
                        "alias": goal.get("alias"),
                        "tag": f"@{goal.get('alias')}",
                        "goal_id": goal["id"]}
        for task in self.data["tasks"]:
            if wanted in (task.get("id"), task.get("alias")):
                return {"kind": "task", "id": task["id"],
                        "alias": task.get("alias"),
                        "tag": f"@{task.get('alias')}",
                        "goal_id": task.get("goal_id"),
                        "task_id": task["id"],
                        "account_id": task.get("account_id")}
        for account_id, row in (self.data.get("account_aliases")
                                or {}).items():
            alias = row.get("alias") if isinstance(row, dict) else row
            if wanted in (account_id.lower(), alias):
                return {"kind": "account", "id": account_id,
                        "alias": alias, "tag": f"@{alias}",
                        "account_id": account_id}
        return None

    # -- per-goal orchestrator session / selection -------------------------

    def select_goal(self, goal_id):
        goal = self._goal(goal_id)
        self.data["selected_goal_id"] = goal["id"]
        self.save()
        self.audit("goal_selected", goal_id=goal["id"],
                   alias=goal.get("alias"))
        return {"goal_id": goal["id"], "alias": goal.get("alias"),
                "tag": f"@{goal.get('alias')}"}

    def selected_goal(self):
        goal_id = self.data.get("selected_goal_id")
        if not goal_id:
            return None
        try:
            return self.get_goal(goal_id)
        except BoardError:
            return None

    def get_orchestrator_session(self, goal_id):
        goal = self._goal(goal_id)
        account = goal.get("orchestrator_account") \
            or self.orchestrator_account
        session_id = goal.get("orchestrator_session_id")
        return {"goal_id": goal["id"], "alias": goal.get("alias"),
                "account_id": account, "session_id": session_id,
                "needs_create": not session_id}

    def set_orchestrator_session(self, goal_id, session_id,
                                 account_id=None):
        goal = self._goal(goal_id)
        if account_id:
            goal["orchestrator_account"] = _need_text(account_id,
                                                      "account_id")
        goal["orchestrator_session_id"] = _opt_text(session_id,
                                                    "session_id")
        goal["updated_at"] = self.now_ms()
        self.save()
        self.audit("orchestrator_session_set", goal_id=goal["id"],
                   account_id=goal.get("orchestrator_account"),
                   session_id=goal["orchestrator_session_id"])
        return self.get_orchestrator_session(goal["id"])

    def ensure_orchestrator_session(self, goal_id, create_fn=None):
        """Return the goal's orchestrator session, creating it if asked.

        ``create_fn(account_id, goal_dict)`` may return a session id or a
        dict with ``session_id``/``chat.session_id`` (bridge new_chat).
        Without it, the payload has ``needs_create: True`` and the caller
        creates the chat, then calls set_orchestrator_session.
        """
        info = self.get_orchestrator_session(goal_id)
        if info["session_id"] or create_fn is None:
            return info
        if not info["account_id"]:
            raise BoardError("no orchestrator account configured")
        created = create_fn(info["account_id"], self.get_goal(goal_id))
        session_id = created if isinstance(created, str) else (
            (created or {}).get("session_id")
            or ((created or {}).get("chat") or {}).get("session_id"))
        if not session_id:
            raise BoardError("create_fn returned no session id")
        return self.set_orchestrator_session(goal_id, session_id,
                                             info["account_id"])

    # -- spec / drafting -----------------------------------------------------

    def set_goal_spec(self, goal_id, spec, questions=None):
        goal = self._goal(goal_id)
        goal["spec"] = normalize_spec(spec, goal.get("objective") or "",
                                      goal.get("done_criteria") or "")
        if goal["spec"]["objective"]:
            goal["objective"] = goal["spec"]["objective"]
        if goal["spec"]["acceptance_criteria"]:
            goal["done_criteria"] = "; ".join(
                goal["spec"]["acceptance_criteria"])
        if questions is not None:
            self.add_question_set(goal["id"], questions, save=False)
        goal["updated_at"] = self.now_ms()
        self._refresh_context(goal)
        self.save()
        self.audit("goal_spec_set", goal_id=goal["id"],
                   alias=goal.get("alias"))
        return copy.deepcopy(goal)

    def add_question_set(self, goal_id, questions, save=True):
        goal = self._goal(goal_id)
        sets = goal.setdefault("question_sets", [])
        row = {"id": f"qs-{len(sets) + 1}", "created_at": self.now_ms(),
               "questions": validate_question_set(questions)}
        sets.append(row)
        goal["updated_at"] = self.now_ms()
        self._refresh_context(goal)
        if save:
            self.save()
            self.audit("goal_questions", goal_id=goal["id"],
                       question_set_id=row["id"])
        return copy.deepcopy(row)

    def answer_questions(self, goal_id, answers):
        """Record answers; answered points become user-confirmed."""
        goal = self._goal(goal_id)
        if isinstance(answers, dict):
            answers = [{"question_id": k, "answer": v}
                       for k, v in answers.items()]
        if not isinstance(answers, list) or not answers:
            raise BoardError("'answers' must be a non-empty list/object")
        by_id = {}
        for row in answers:
            if not isinstance(row, dict):
                raise BoardError("each answer must be an object")
            by_id[str(row.get("question_id") or row.get("id") or "")] = \
                _need_text(row.get("answer"), "answer")
        answered = 0
        for qset in goal.get("question_sets") or []:
            for question in qset.get("questions") or []:
                if question.get("id") in by_id:
                    question["answer"] = by_id[question["id"]]
                    answered += 1
                    goal["spec"].setdefault("assumptions", []).append({
                        "text": f"{question['question']} -> "
                                f"{question['answer']}",
                        "source": "user"})
        if not answered:
            raise BoardError("no answer matched a question id")
        if all(q.get("answer") for qset in goal.get("question_sets") or []
               for q in qset.get("questions") or []):
            goal["spec"]["open_questions"] = []
            if goal["spec"].get("status") == "draft":
                goal["spec"]["status"] = "ready"
        goal["updated_at"] = self.now_ms()
        self._refresh_context(goal)
        self.save()
        self.audit("goal_questions_answered", goal_id=goal["id"],
                   answered=answered)
        return copy.deepcopy(goal)

    def approve_goal_spec(self, goal_id, tasks=None):
        """Approve the spec: drafting -> pursuing, optionally split tasks.

        Task specs with a ``session_id`` are pinned immediately; without
        one they are returned as ``planned_tasks`` for the bridge to start
        a side chat per task, then pin via add_task.
        """
        goal = self._goal(goal_id)
        if goal.get("status") not in ("drafting", "paused", "pursuing"):
            raise BoardError(f"goal {goal['id']} is {goal.get('status')}")
        for spec_task in tasks or []:  # validate before flipping status
            if not isinstance(spec_task, dict):
                raise BoardError("planned tasks must be objects")
            _need_text(spec_task.get("title"), "title")
            _need_text(spec_task.get("account_id"), "account_id")
        goal["spec"]["status"] = "approved"
        goal["spec"]["approved_at"] = self.now_ms()
        goal["spec"]["open_questions"] = []
        goal["status"] = "pursuing"
        goal["usage"]["started_at"] = self.now_ms()
        goal["updated_at"] = self.now_ms()
        self._refresh_context(goal)
        self.save()
        self.audit("goal_spec_approved", goal_id=goal["id"],
                   alias=goal.get("alias"))
        created, planned = [], []
        for spec_task in tasks or []:
            if not isinstance(spec_task, dict):
                raise BoardError("planned tasks must be objects")
            if spec_task.get("session_id"):
                created.append(self.add_task(
                    goal["id"], spec_task.get("account_id"),
                    spec_task["session_id"], spec_task.get("title"),
                    criteria=spec_task.get("criteria")))
            else:
                planned.append({
                    "goal_id": goal["id"],
                    "account_id": spec_task.get("account_id"),
                    "title": _need_text(spec_task.get("title"), "title"),
                    "initial_message": spec_task.get("initial_message"),
                    "criteria": spec_task.get("criteria"),
                    "warnings": self.worker_contention(
                        spec_task.get("account_id"), goal["id"])
                    if spec_task.get("account_id") else []})
        return {"goal": self.get_goal(goal["id"]), "tasks": created,
                "planned_tasks": planned}

    # -- context packet ------------------------------------------------------

    def get_context_packet(self, goal_id):
        goal = self._goal(goal_id)
        self._refresh_context(goal)
        return copy.deepcopy(goal["context"])

    def record_decision(self, goal_id, summary, actions=None):
        """Store the decision summary into the goal's context packet."""
        goal = self._goal(goal_id)
        summary = _need_text(summary, "summary")
        context = goal.setdefault("context", {"summary": "",
                                              "decisions": []})
        context["summary"] = summary
        context.setdefault("decisions", []).append({
            "at_ms": self.now_ms(), "summary": summary,
            "actions": [a.get("type") for a in actions or []
                        if isinstance(a, dict)]})
        context["decisions"] = context["decisions"][-10:]
        goal["updated_at"] = self.now_ms()
        self._refresh_context(goal)
        self.save()
        self.audit("decision_recorded", goal_id=goal["id"],
                   alias=goal.get("alias"), summary=summary)
        return copy.deepcopy(goal["context"])

    def worker_contention(self, account_id, for_goal_id):
        """Warnings if a worker already holds a pursuing task elsewhere."""
        if not account_id:
            return []
        warnings = []
        for task in self.data["tasks"]:
            if task.get("account_id") != account_id \
                    or task.get("goal_id") == for_goal_id \
                    or task.get("status") not in OPEN_TASK_STATUSES:
                continue
            other = next((g for g in self.data["goals"]
                          if g.get("id") == task.get("goal_id")), None)
            if other and other.get("status") == "pursuing":
                warnings.append({
                    "type": "worker_contention",
                    "account_id": account_id,
                    "account_alias": self.ensure_account_alias(account_id),
                    "other_goal_id": other["id"],
                    "other_goal_alias": other.get("alias"),
                    "task_id": task["id"], "task_alias": task.get("alias"),
                    "task_status": task.get("status"),
                    "message": f"@{self.ensure_account_alias(account_id)} "
                               f"already holds @{task.get('alias')} on "
                               f"pursuing goal @{other.get('alias')}"})
        return warnings

    def annotate_proposal(self, proposal):
        """Proposal + contention warnings/budget, for the confirm card."""
        normalized = validate_proposal(proposal)
        goal = normalized["goal"]
        warnings = []
        for task in normalized["tasks"]:
            task_warnings = self.worker_contention(task["account_id"], None)
            task["warnings"] = task_warnings
            warnings.extend(task_warnings)
        return {"goal": goal, "tasks": normalized["tasks"],
                "warnings": warnings}

    # -- tasks -----------------------------------------------------------

    def add_task(self, goal_id, account_id, session_id, title,
                 criteria=None, spec_excerpt=None):
        goal = self._goal(goal_id)
        goal_id = goal["id"]
        account_id = _need_text(account_id, "account_id")
        title = _need_text(title, "title")
        warnings = self.worker_contention(account_id, goal_id)
        self.ensure_account_alias(account_id)
        spec = goal.get("spec") or {}
        task_criteria = _text_list(criteria, "criteria") or list(
            spec.get("acceptance_criteria") or [])
        now = self.now_ms()
        task = {"id": self._next_id("task"), "goal_id": goal_id,
                "alias": self._unique_alias(title, "t"),
                "account_id": account_id,
                "session_id": _need_text(session_id, "session_id"),
                "title": title, "status": "open",
                "acceptance_criteria": task_criteria,
                "spec": {"objective": spec.get("objective")
                         or goal.get("objective"),
                         "scope_in": list(spec.get("scope_in") or []),
                         "scope_out": list(spec.get("scope_out") or []),
                         "constraints": list(spec.get("constraints")
                                             or []),
                         "acceptance_criteria": task_criteria,
                         "excerpt": spec_excerpt},
                "evidence": None, "note": None, "nudge_count": 0,
                "last_nudge_at": None, "last_activity_at": None,
                "last_seen_seq": 0, "created_at": now, "updated_at": now,
                "closed_at": None}
        self.data["tasks"].append(task)
        self._refresh_context(goal)
        self.save()
        self.audit("task_added", task_id=task["id"], goal_id=goal_id,
                   alias=task["alias"], account_id=task["account_id"],
                   session_id=task["session_id"], title=task["title"],
                   warnings=warnings or None)
        out = copy.deepcopy(task)
        out["tag"] = f"@{task['alias']}"
        out["warnings"] = warnings  # transient: assign-time contention
        return out

    def task_brief(self, task_id):
        """Spec + criteria payload for the worker/evaluator of a task."""
        task = self._task(task_id)
        goal = self._goal(task["goal_id"])
        return {"task_id": task["id"], "task_alias": task.get("alias"),
                "title": task.get("title"), "goal_id": goal["id"],
                "goal_alias": goal.get("alias"),
                "account_id": task.get("account_id"),
                "session_id": task.get("session_id"),
                "spec": copy.deepcopy(task.get("spec") or {}),
                "acceptance_criteria": list(
                    task.get("acceptance_criteria") or []),
                "evidence_required": True}

    def format_task_brief(self, task_id, initial_message=None):
        brief = self.task_brief(task_id)
        lines = [f"Task @{brief['task_alias']} for goal "
                 f"@{brief['goal_alias']}: {brief['title']}"]
        if initial_message:
            lines.append(initial_message)
        spec = brief["spec"]
        if spec.get("objective"):
            lines.append(f"Objective: {spec['objective']}")
        if spec.get("excerpt"):
            lines.append(str(spec["excerpt"]))
        if brief["acceptance_criteria"]:
            lines.append("Acceptance criteria:")
            lines.extend(f"- {c}" for c in brief["acceptance_criteria"])
        if spec.get("scope_out"):
            lines.append("Out of scope: " + "; ".join(spec["scope_out"]))
        if spec.get("constraints"):
            lines.append("Constraints: " + "; ".join(spec["constraints"]))
        lines.append("Report concrete evidence when done.")
        return "\n".join(lines)

    def _task(self, task_id):
        wanted = str(task_id or "").strip().lstrip("@")
        for task in self.data["tasks"]:
            if task.get("id") == wanted or task.get("alias") == wanted:
                return task
        raise BoardError(f"unknown task '{task_id}'")

    def get_task(self, task_id):
        return copy.deepcopy(self._task(task_id))

    def list_tasks(self, goal_id=None, open_only=False):
        if goal_id is not None:
            goal_id = self._goal(goal_id)["id"]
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
        try:
            self._refresh_context(self._goal(task["goal_id"]))
        except BoardError:
            pass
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
        self._refresh_context(goal)
        self.save()
        self.audit("task_closed", task_id=task["id"], goal_id=goal["id"],
                   status=status, evidence=evidence)
        if achieved:
            self.audit("goal_status", goal_id=goal["id"],
                       status="achieved", reason="all tasks done")
        return copy.deepcopy(task)

    # -- inbox / Needs-You -------------------------------------------------
    #
    # Every inbox item gets a short stable code (@n1, @n2, …) that never
    # changes, even after resolving. Full text stays on the board; lists
    # carry a one-line summary. Replying by code routes back to the exact
    # worker session or approval card it came from.

    def add_inbox(self, kind, text, goal_id=None, task_id=None,
                  account_id=None, approval_id=None, detail=None,
                  summary=None):
        kind = _need_text(kind, "kind")
        text = _need_text(text, "text")
        if goal_id:
            goal_id = self._goal(goal_id)["id"]
        if task_id:
            task = self._task(task_id)
            task_id = task["id"]
            goal_id = goal_id or task.get("goal_id")
            account_id = account_id or task.get("account_id")
        for item in self.data["inbox"]:
            if item.get("resolved_at") is None \
                    and item.get("kind") == kind \
                    and item.get("task_id") == task_id \
                    and item.get("approval_id") == approval_id \
                    and item.get("text") == text:
                return self._inbox_view(item)
        self.data["counters"]["needs"] += 1
        item = {"id": self._next_id("inbox"),
                "code": f"n{self.data['counters']['needs']}",
                "kind": kind, "text": text,
                "detail": detail, "summary": summary,
                "goal_id": goal_id, "task_id": task_id,
                "account_id": account_id, "approval_id": approval_id,
                "created_at": self.now_ms(), "resolved_at": None,
                "reply": None}
        self.data["inbox"].append(item)
        self.save()
        self.audit("inbox_added", inbox_id=item["id"], code=item["code"],
                   kind=kind, goal_id=goal_id, task_id=task_id,
                   approval_id=approval_id)
        return self._inbox_view(item)

    def _inbox_view(self, item, full=True):
        row = copy.deepcopy(item)
        row["tag"] = f"@{item.get('code')}"
        goal = next((g for g in self.data["goals"]
                     if g.get("id") == item.get("goal_id")), None)
        row["goal_alias"] = goal.get("alias") if goal else None
        text = item.get("summary") or item.get("text") or ""
        row["summary"] = " ".join(str(text).split())[:140]
        if not full:
            row.pop("text", None)
            row.pop("detail", None)
        return row

    def list_inbox(self, unresolved_only=True):
        return [self._inbox_view(i) for i in self.data["inbox"]
                if not unresolved_only or i.get("resolved_at") is None]

    def list_needs_you(self, unresolved_only=True, goal_id=None):
        """Compact Needs-You list: @n code + one-line summary only."""
        if goal_id:
            goal_id = self._goal(goal_id)["id"]
        return [self._inbox_view(i, full=False)
                for i in self.data["inbox"]
                if (not unresolved_only or i.get("resolved_at") is None)
                and (goal_id is None or i.get("goal_id") == goal_id)]

    def _needs_item(self, code):
        wanted = str(code or "").strip().lstrip("@").lower()
        for item in self.data["inbox"]:
            if item.get("code") == wanted or item.get("id") == wanted:
                return item
        raise BoardError(f"unknown needs-you code '@{wanted}'")

    def get_needs_you(self, code):
        return self._inbox_view(self._needs_item(code))

    def resolve_inbox(self, inbox_id):
        item = self._needs_item(inbox_id)
        if item.get("resolved_at") is None:
            item["resolved_at"] = self.now_ms()
            self.save()
            self.audit("inbox_resolved", inbox_id=item["id"],
                       code=item.get("code"), goal_id=item.get("goal_id"))
        return self._inbox_view(item)

    def resolve_needs_you(self, code, reply=None, decision=None,
                          mark_resolved=True):
        """Route a reply/decision by @n code to worker or approval.

        Returns ``{code, tag, item, route}`` where route is one of
        ``worker_message`` (account_id+session_id+task_id+text),
        ``approval_decision`` (account_id+approval_id+decision) or
        ``inbox_reply`` (goal_id+text). The bridge executes the route;
        the board only records it, so nothing is sent from here.
        """
        item = self._needs_item(code)
        if decision is not None and decision not in ("approve", "deny"):
            raise BoardError("'decision' must be approve or deny")
        if item.get("approval_id"):
            if decision is None and reply is None:
                raise BoardError(
                    f"@{item['code']} is an approval; pass decision=")
            route = {"type": "approval_decision",
                     "account_id": item.get("account_id"),
                     "approval_id": item.get("approval_id"),
                     "decision": decision, "text": reply,
                     "goal_id": item.get("goal_id"),
                     "task_id": item.get("task_id")}
        elif item.get("task_id"):
            task = self._task(item["task_id"])
            route = {"type": "worker_message",
                     "account_id": task.get("account_id"),
                     "session_id": task.get("session_id"),
                     "task_id": task["id"], "goal_id": task.get("goal_id"),
                     "text": _need_text(reply, "reply")}
        else:
            route = {"type": "inbox_reply", "goal_id": item.get("goal_id"),
                     "account_id": item.get("account_id"),
                     "text": reply, "decision": decision}
        if mark_resolved and item.get("resolved_at") is None:
            item["resolved_at"] = self.now_ms()
            item["reply"] = reply
            item["decision"] = decision
            self.save()
            self.audit("needs_you_resolved", inbox_id=item["id"],
                       code=item.get("code"), goal_id=item.get("goal_id"),
                       task_id=item.get("task_id"), route=route["type"])
        return {"code": item.get("code"), "tag": f"@{item.get('code')}",
                "item": self._inbox_view(item), "route": route}

    # Back-compat / convenience alias.
    reply_needs_you = resolve_needs_you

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

    # -- views / context-isolated snapshots --------------------------------
    #
    # A snapshot for one goal contains only that goal's context packet,
    # its open tasks/events, compact available accounts, and one-line
    # status counts for other goals (alias + counts, never titles,
    # objectives or task detail). @tags filter the snapshot: @goal or
    # @task focuses that goal, @account filters to that worker, @n1
    # filters Needs-You to that item.

    def public(self):
        for goal in self.data["goals"]:
            self._refresh_context(goal)
        return {"paused": self.paused,
                "orchestrator_account": self.orchestrator_account,
                "orchestrator_session_id": self.orchestrator_session_id,
                "selected_goal_id": self.data.get("selected_goal_id"),
                "account_aliases": self.list_account_aliases(),
                "goals": copy.deepcopy(self.data["goals"]),
                "tasks": copy.deepcopy(self.data["tasks"]),
                "inbox": self.list_inbox(unresolved_only=True),
                "needs_you": self.list_needs_you()}

    def _compact_accounts(self, accounts, focus_goal_id=None):
        rows = {}
        for row in accounts or []:
            if isinstance(row, dict) and row.get("id"):
                rows[row["id"]] = row
        ids = list(rows)
        for task in self.data["tasks"]:
            if task.get("account_id") and task["account_id"] not in ids:
                ids.append(task["account_id"])
        if self.orchestrator_account \
                and self.orchestrator_account not in ids:
            ids.append(self.orchestrator_account)
        out = []
        for account_id in ids:
            row = rows.get(account_id) or {}
            alias = self.ensure_account_alias(account_id,
                                              row.get("label"))
            contention = self.worker_contention(account_id, focus_goal_id) \
                if focus_goal_id else []
            offline = row.get("activity") in ("offline", "auth") \
                or row.get("connection") in ("offline", "auth_needed") \
                or row.get("status") == "signed_out"
            out.append({
                "id": account_id, "alias": alias, "tag": f"@{alias}",
                "label": row.get("label"),
                "available": not offline and not row.get("working"),
                "working": bool(row.get("working")),
                "offline": bool(offline),
                "pending_approvals": row.get("pending_approvals") or 0,
                "contention": contention})
        return out

    def _other_goal_lines(self, focus_goal_id):
        lines = []
        for goal in self.data["goals"]:
            if goal.get("id") == focus_goal_id:
                continue
            tasks = [t for t in self.data["tasks"]
                     if t.get("goal_id") == goal.get("id")]
            counts = {}
            for task in tasks:
                counts[task.get("status")] = \
                    counts.get(task.get("status"), 0) + 1
            lines.append({"alias": goal.get("alias"),
                          "tag": f"@{goal.get('alias')}",
                          "status": goal.get("status"),
                          "task_counts": counts})
        return lines

    def build_snapshot(self, events=None, goal_id=None, tags=None,
                       accounts=None):
        events = copy.deepcopy(events or [])
        if isinstance(tags, str):
            tags = parse_tags(tags)
        resolved = [self.resolve_tag(t) for t in tags or []]
        resolved = [r for r in resolved if r]
        focus_goal_id = self._goal(goal_id)["id"] if goal_id else None
        focus_task_id = focus_account_id = focus_code = None
        for row in resolved:
            if row["kind"] in ("goal", "task") and not focus_goal_id:
                focus_goal_id = row.get("goal_id")
            if row["kind"] == "task":
                focus_task_id = row["task_id"]
            elif row["kind"] == "account":
                focus_account_id = row["account_id"]
            elif row["kind"] == "needs_you":
                focus_code = row["code"]
                focus_goal_id = focus_goal_id or row.get("goal_id")
        if not focus_goal_id:
            event_goals = {e.get("goal_id") for e in events
                           if isinstance(e, dict) and e.get("goal_id")}
            if len(event_goals) == 1:
                focus_goal_id = next(iter(event_goals))
        compact = self._compact_accounts(accounts, focus_goal_id)
        if focus_account_id:
            compact = [a for a in compact if a["id"] == focus_account_id]

        def task_view(task):
            return {k: copy.deepcopy(task.get(k)) for k in (
                "id", "alias", "goal_id", "account_id", "session_id",
                "title", "status", "nudge_count", "last_activity_at",
                "acceptance_criteria")}

        if focus_goal_id:
            goal = self._goal(focus_goal_id)
            packet = self.get_context_packet(focus_goal_id)
            open_tasks = [task_view(t) for t in self.data["tasks"]
                          if t.get("goal_id") == focus_goal_id
                          and t.get("status") in OPEN_TASK_STATUSES
                          and (not focus_task_id
                               or t.get("id") == focus_task_id)
                          and (not focus_account_id
                               or t.get("account_id") == focus_account_id)]
            goal_events = []
            for event in events:
                if not isinstance(event, dict):
                    continue
                event_goal = event.get("goal_id")
                if not event_goal and event.get("task_id"):
                    task = next((t for t in self.data["tasks"]
                                 if t.get("id") == event["task_id"]), None)
                    event_goal = task.get("goal_id") if task else None
                if event_goal != focus_goal_id:
                    continue
                if focus_task_id and event.get("task_id") != focus_task_id:
                    continue
                if focus_account_id and event.get("account_id") \
                        not in (None, focus_account_id):
                    continue
                goal_events.append(event)
            needs = self.list_needs_you(goal_id=focus_goal_id)
            if focus_code:
                needs = [n for n in needs if n.get("code") == focus_code]
            return {
                "goal_id": focus_goal_id, "goal_alias": goal.get("alias"),
                "goal_tag": f"@{goal.get('alias')}",
                "context_packet": packet,
                # Back-compat shape: exactly one goal, the focused one.
                "goals": [{k: copy.deepcopy(goal.get(k)) for k in (
                    "id", "alias", "title", "objective", "done_criteria",
                    "status", "budget", "usage", "spec")}],
                "open_tasks": open_tasks,
                "events": goal_events,
                "accounts": compact,
                "other_goals": self._other_goal_lines(focus_goal_id),
                "needs_you": needs,
                "tags": [r["tag"] for r in resolved],
            }
        # No focus (legacy chat context / account-only tag): pursuing
        # goals and open tasks only, still no closed/drafting detail.
        goals = [g for g in self.data["goals"]
                 if g.get("status") == "pursuing"]
        pursuing = {g["id"] for g in goals}
        open_tasks = [task_view(t) for t in self.data["tasks"]
                      if t.get("status") in OPEN_TASK_STATUSES
                      and t.get("goal_id") in pursuing
                      and (not focus_account_id
                           or t.get("account_id") == focus_account_id)]
        if focus_account_id:
            visible = {t["goal_id"] for t in open_tasks}
            goals = [g for g in goals if g["id"] in visible]
        needs = self.list_needs_you()
        if focus_code:
            needs = [n for n in needs if n.get("code") == focus_code]
        return {
            "goal_id": None, "goal_alias": None, "context_packet": None,
            "goals": [{k: copy.deepcopy(g.get(k)) for k in (
                "id", "alias", "title", "objective", "done_criteria",
                "status", "budget", "usage")} for g in goals],
            "open_tasks": open_tasks,
            "events": [e for e in events if not focus_account_id
                       or not isinstance(e, dict)
                       or e.get("account_id") in (None, focus_account_id)],
            "accounts": compact,
            "other_goals": [],
            "needs_you": needs,
            "tags": [r["tag"] for r in resolved],
        }

    def snapshot(self, events=None, goal_id=None, tags=None, accounts=None):
        return self.build_snapshot(events, goal_id=goal_id, tags=tags,
                                   accounts=accounts)

    def build_chat_context(self, text=None, goal_id=None, tags=None,
                           accounts=None):
        """Snapshot for orchestrator chat: @tags, else selected goal."""
        if tags is None and text:
            tags = parse_tags(text)
        if not goal_id and not tags:
            goal_id = self.data.get("selected_goal_id")
        snap = self.build_snapshot([], goal_id=goal_id, tags=tags,
                                   accounts=accounts)
        if snap.get("goal_id"):
            snap["orchestrator"] = self.get_orchestrator_session(
                snap["goal_id"])
        else:
            snap["orchestrator"] = {
                "goal_id": None,
                "account_id": self.orchestrator_account,
                "session_id": self.orchestrator_session_id,
                "needs_create": not self.orchestrator_session_id}
        snap["selected_goal_id"] = self.data.get("selected_goal_id")
        return snap

    def validate_decision_actions(self, actions, goal_id):
        """Reject actions touching tasks/accounts outside the goal.

        ``create_task`` is the one exception: it may bring a new account
        into the goal, but its goal_id must be this goal.
        """
        goal = self._goal(goal_id)
        goal_accounts = {t.get("account_id") for t in self.data["tasks"]
                         if t.get("goal_id") == goal["id"]
                         and t.get("status") in OPEN_TASK_STATUSES}
        for action in actions or []:
            kind = action.get("type")
            if kind in ("send_message", "close_task"):
                task = self._task(action.get("task_id"))
                if task.get("goal_id") != goal["id"]:
                    raise BoardError(
                        f"action {kind} touches task {task['id']} outside "
                        f"goal {goal['id']}")
            elif kind == "create_task":
                if action.get("goal_id") != goal["id"]:
                    raise BoardError(
                        "create_task goal_id does not match decision goal")
            elif kind == "decide_approval":
                if action.get("account_id") not in goal_accounts:
                    raise BoardError(
                        "decide_approval account has no open task in "
                        f"goal {goal['id']}")
            elif kind == "ask_user":
                if action.get("goal_id") not in (None, goal["id"]):
                    raise BoardError(
                        "ask_user goal_id does not match decision goal")
                if action.get("task_id"):
                    task = self._task(action["task_id"])
                    if task.get("goal_id") != goal["id"]:
                        raise BoardError(
                            "ask_user task is outside the decision goal")
        return actions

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
            self._refresh_context(goal)
        self.save()
        return copy.deepcopy(task)

    def record_round(self, goal_id):
        goal = self._goal(goal_id)
        goal["usage"]["rounds"] = (goal["usage"].get("rounds") or 0) + 1
        goal["updated_at"] = self.now_ms()
        self._refresh_context(goal)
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


def parse_decision_envelope(text, expected_goal_id=None):
    """Validate {"goal_id", "summary", "actions"}; goal_id is mandatory.

    ``summary`` is the compressed context update stored in the goal's
    packet. A goal_id that does not match the event's goal is rejected
    before any action runs.
    """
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
    goal_id = obj.get("goal_id")
    if not isinstance(goal_id, str) or not goal_id.strip():
        raise BoardError('decision must include a non-empty "goal_id"')
    goal_id = goal_id.strip()
    if expected_goal_id and goal_id != expected_goal_id:
        raise BoardError(
            f"decision goal_id '{goal_id}' does not match event goal "
            f"'{expected_goal_id}'")
    summary = obj.get("summary")
    if not isinstance(summary, str) or not summary.strip():
        raise BoardError('decision must include a non-empty "summary"')
    summary = summary.strip()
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
            if raw.get("criteria") is not None:
                action["criteria"] = _text_list(raw["criteria"],
                                                "criteria")
        elif kind == "ask_user":
            action["text"] = _action_text(raw, "text")
            for field in ("goal_id", "task_id"):
                value = _action_text(raw, field, required=False)
                if value is not None:
                    action[field] = value
        actions.append(action)
    return {"goal_id": goal_id, "summary": summary, "actions": actions}


def parse_decision(text, expected_goal_id=None):
    """Actions only, after full envelope validation (see above)."""
    return parse_decision_envelope(text, expected_goal_id)["actions"]


def decision_prompt(snapshot):
    return (
        "You are the orchestrator. Worker accounts do the work; local code "
        "enforces policy and executes your decision. The board snapshot "
        "below is the only source of truth and is context-isolated to "
        "one goal: its context packet, open tasks, and what just "
        "happened. Other goals appear only as alias/status counts; "
        "never act on them. Finished tasks are not listed and must "
        "never be asked about again.\n\n"
        "Snapshot:\n"
        + json.dumps(snapshot, ensure_ascii=False, indent=2)
        + "\n\nReply with ONLY one JSON object, no prose, no code fence:\n"
        '{"goal_id": "' + str(snapshot.get("goal_id") or "goal-N")
        + '", "summary": "compressed state of this goal", '
        '"actions": [...]}\n'
        "goal_id is mandatory and must match the snapshot goal; summary "
        "replaces the goal's stored context summary, so keep it complete "
        "but short. Actions touching tasks/accounts of another goal are "
        "blocked by code (create_task may add a new account to this "
        "goal).\n"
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
        row = {"account_id": _need_text(task.get("account_id"),
                                        "account_id"),
               "title": _need_text(task.get("title"), "title"),
               "initial_message": initial.strip()}
        if task.get("criteria") is not None:
            row["criteria"] = _text_list(task["criteria"], "criteria")
        normalized_tasks.append(row)
    normalized_goal = {
        "title": _need_text(goal.get("title"), "title"),
        "objective": _need_text(goal.get("objective"), "objective"),
        "done_criteria": done_criteria.strip()}
    # Optional spec/questions only join the canonical form when present,
    # so hashes of pre-spec proposals stay stable.
    if goal.get("spec") is not None:
        normalized_goal["spec"] = normalize_spec(
            goal["spec"], normalized_goal["objective"],
            normalized_goal["done_criteria"])
    if goal.get("questions") is not None:
        normalized_goal["questions"] = validate_question_set(
            goal["questions"])
    if goal.get("fast"):
        normalized_goal["fast"] = True
    return {"goal": normalized_goal, "tasks": normalized_tasks}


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
    if event == "goal_spec_approved":
        return f"Spec approved for goal {goal_title(row.get('goal_id'))}"
    if event == "goal_questions":
        return f"Questions for goal {goal_title(row.get('goal_id'))}"
    if event == "needs_you_resolved":
        return f"Resolved @{row.get('code')}"
    if event == "alias_set":
        return f"Alias @{row.get('alias')} set"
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


def _approval_options(row):
    # Same lazy import: one-time/deny option spellings live in bridge.
    from .bridge import allow_once_option, deny_option
    return allow_once_option(row), deny_option(row)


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
                fetch_failed = False
                if account not in approvals_cache:
                    # Dispatching `approvals` runs the card through
                    # publish_approvals/auto-approve first: what comes
                    # back is only what still needs a human, annotated
                    # with why auto-approve did not decide it.
                    try:
                        got = self._dispatch("approvals",
                                             {"account_id": account})
                        approvals_cache[account] = \
                            (got or {}).get("pending") or []
                    except Exception as e:
                        approvals_cache[account] = []
                        fetch_failed = True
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
                        "risk": _approval_risk(approval),
                        "auto_approve_policy": approval.get(
                            "auto_approve_policy"),
                        "auto_approve_blocked_code": approval.get(
                            "auto_approve_blocked_code"),
                        "auto_approve_blocked_reason": approval.get(
                            "auto_approve_blocked_reason")
                        or approval.get("auto_approve_reason")})
                fresh = [a for a in reduced
                         if not self._seen_recently(
                             ("approval", task["id"], a["id"]))]
                # An empty list after a successful read means
                # auto-approve (or the user) already decided the card
                # the stale pending count pointed at: no event, no
                # needs-you. Only a failed read still wakes the
                # orchestrator, once per idle window.
                if fresh or (fetch_failed and not reduced
                             and not self._seen_recently(
                                 ("approval", task["id"], None))):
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

    def _ask_orchestrator(self, account, prompt, goal_id=None):
        """Send one prompt to the goal's own orchestrator session."""
        if goal_id:
            goal = self.board.get_goal(goal_id)
            title = f"Orchestrator @{goal.get('alias')}"
            info = self.board.ensure_orchestrator_session(
                goal_id,
                create_fn=lambda acct, _goal: self._dispatch(
                    "new_chat", {"account_id": acct, "title": title}))
            account = info["account_id"] or account
            session_id = info["session_id"]
        else:
            title = "Orchestrator"
            session_id = self.board.orchestrator_session_id
            if not session_id:
                created = self._dispatch("new_chat", {
                    "account_id": account, "title": title})
                chat = (created or {}).get("chat") or {}
                session_id = chat.get("session_id") \
                    or created.get("session_id")
                if not session_id:
                    raise BoardError("new_chat returned no session id")
                self.board.set_orchestrator(account, session_id)
        baseline = _max_seq(self._open_messages(account, session_id, title))
        self._dispatch("send", {"account_id": account,
                                "session_id": session_id, "text": prompt})
        deadline = self.clock() + self.reply_timeout
        while True:
            reply = _final_assistant(
                self._open_messages(account, session_id, title), baseline)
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

    def _execute(self, action, rows, report, goal_id=None):
        kind = action["type"]
        board = self.board

        def blocked(reason):
            entry = {**action, "goal_id": goal_id, "reason": reason}
            report["actions_blocked"].append(entry)
            board.audit("action_blocked", goal_id=goal_id, action=action,
                        reason=reason)

        def executed(**extra):
            entry = {**action, "goal_id": goal_id, **extra}
            report["actions_executed"].append(entry)
            board.audit("action_executed", goal_id=goal_id, action=action,
                        **extra)

        try:
            if goal_id:
                # Cross-goal actions are blocked, never executed.
                board.validate_decision_actions([action], goal_id)
            if kind == "noop":
                executed()
            elif kind == "ask_user":
                for field, getter in (("goal_id", board.get_goal),
                                      ("task_id", board.get_task)):
                    if action.get(field):
                        getter(action[field])
                item = board.add_inbox("ask_user", action["text"],
                                       goal_id=action.get("goal_id")
                                       or goal_id,
                                       task_id=action.get("task_id"))
                executed(inbox_id=item["id"], code=item.get("code"),
                         tag=item.get("tag"))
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
                if goal_id and approval.get("session_id"):
                    owned = any(
                        t["account_id"] == account
                        and t["session_id"] == approval["session_id"]
                        for t in board.list_tasks(goal_id=goal_id,
                                                  open_only=True))
                    if not owned:
                        return blocked(
                            "approval session is outside the decision goal")
                if _approval_risk(approval) == "never":
                    task = next(
                        (t for t in board.list_tasks(open_only=True)
                         if t["account_id"] == account and (
                             not approval.get("session_id")
                             or t["session_id"]
                             == approval.get("session_id"))), None)
                    # The reason auto-approve left this card manual
                    # rides on the needs-you item, so the user sees
                    # why it is theirs to decide.
                    reason = approval.get(
                        "auto_approve_blocked_reason") \
                        or approval.get("auto_approve_reason")
                    item = board.add_inbox(
                        "approval",
                        "Approval needs your decision: "
                        f"{approval.get('title') or action['approval_id']}",
                        goal_id=task["goal_id"] if task else None,
                        task_id=task["id"] if task else None,
                        account_id=account,
                        approval_id=action["approval_id"],
                        detail=reason,
                        summary=reason)
                    return blocked(
                        f"never-list approval handed to user "
                        f"({item['id']})"
                        + (f": {reason}" if reason else ""))
                allow_option, deny = _approval_options(approval)
                if action["decision"] == "approve":
                    option = allow_option
                    if option is None:
                        return blocked(
                            "no allow-once option; refusing allow_always")
                else:
                    option = deny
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
                                      session_id, action["title"],
                                      criteria=action.get("criteria"))
                if action.get("initial_message"):
                    try:
                        self._send_to_task(task,
                                           action["initial_message"],
                                           count_budget=False)
                    except Exception as e:
                        report["errors"].append(
                            f"initial message for {task['id']}: {e}")
                        board.audit("action_error", goal_id=goal_id,
                                    action=action, task_id=task["id"],
                                    error=str(e))
                executed(task_id=task["id"], session_id=session_id,
                         warnings=task.get("warnings") or [],
                         brief=board.task_brief(task["id"]))
        except BoardError as e:
            blocked(str(e))
        except Exception as e:
            report["errors"].append(f"{kind}: {e}")
            board.audit("action_error", goal_id=goal_id, action=action,
                        error=str(e))
            report["actions_blocked"].append(
                {**action, "reason": f"error: {e}"})

    # -- tick / run ----------------------------------------------------------

    def tick(self):
        """One tick; decision rounds are per goal, context-isolated.

        Events are grouped by goal: each goal gets its own snapshot
        (only its packet), its own orchestrator session, a decision
        whose goal_id must match, and its own round/budget accounting.
        Drafting goals produce no events and are never nudged.
        """
        report = {"paused": False, "dry_run": self.dry_run, "events": [],
                  "actions_executed": [], "actions_blocked": [],
                  "errors": [], "decision_round": False,
                  "decision_rounds": [], "snapshots_by_goal": {}}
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
        by_goal = {}
        for event in events:
            if event.get("goal_id"):
                by_goal.setdefault(event["goal_id"], []).append(event)
        accounts = list(rows.values())
        for goal_id, goal_events in by_goal.items():
            snapshot = self.board.build_snapshot(
                goal_events, goal_id=goal_id, accounts=accounts)
            report["snapshots_by_goal"][goal_id] = snapshot
            if "snapshot" not in report:
                report["snapshot"] = snapshot
        if self.dry_run:
            return report
        for goal_id, goal_events in by_goal.items():
            snapshot = report["snapshots_by_goal"][goal_id]
            try:
                goal = self.board.get_goal(goal_id)
            except BoardError:
                continue
            account = goal.get("orchestrator_account") \
                or self.board.orchestrator_account
            if not account:
                item = self.board.add_inbox(
                    "ask_user",
                    "Orchestrator events are waiting but no orchestrator "
                    "account is configured.", goal_id=goal_id)
                report["errors"].append(
                    "no orchestrator account configured")
                self.board.audit("decision_skipped", goal_id=goal_id,
                                 code=item.get("code"),
                                 reason="no orchestrator account")
                continue
            report["decision_round"] = True
            round_row = {"goal_id": goal_id, "alias": goal.get("alias"),
                         "account_id": account, "summary": None}
            report["decision_rounds"].append(round_row)
            self.board.audit("decision_round", goal_id=goal_id,
                             alias=goal.get("alias"), account_id=account,
                             events=[e.get("type") for e in goal_events])
            try:
                reply = self._ask_orchestrator(
                    account, decision_prompt(snapshot), goal_id=goal_id)
                try:
                    envelope = parse_decision_envelope(
                        reply, expected_goal_id=goal_id)
                except BoardError as first_error:
                    self.board.audit("decision_parse_failed",
                                     goal_id=goal_id,
                                     error=str(first_error))
                    reply = self._ask_orchestrator(
                        account,
                        "Your previous reply was not a valid decision "
                        f"({first_error}). Reply again with ONLY one JSON "
                        f'object: {{"goal_id": "{goal_id}", '
                        '"summary": "...", "actions": [...]} using the '
                        "allowed action types and required fields.",
                        goal_id=goal_id)
                    envelope = parse_decision_envelope(
                        reply, expected_goal_id=goal_id)
            except (BoardError, TimeoutError) as e:
                item = self.board.add_inbox(
                    "ask_user",
                    f"Orchestrator decision failed: {e}. "
                    "Events are waiting on the board.", goal_id=goal_id)
                report["errors"].append(str(e))
                self.board.audit("decision_failed", goal_id=goal_id,
                                 code=item.get("code"), error=str(e))
                self._count_round(goal_id)
                continue
            except Exception as e:
                report["errors"].append(f"orchestrator: {e}")
                self.board.audit("decision_failed", goal_id=goal_id,
                                 error=str(e))
                continue
            round_row["summary"] = envelope["summary"]
            round_row["session_id"] = self.board.get_orchestrator_session(
                goal_id)["session_id"]
            self.board.record_decision(goal_id, envelope["summary"],
                                       envelope["actions"])
            for action in envelope["actions"]:
                self._execute(action, rows, report, goal_id=goal_id)
            self._count_round(goal_id)
        return report

    def _count_round(self, goal_id):
        try:
            goal = self.board.record_round(goal_id)
        except BoardError:
            return
        max_rounds = (goal.get("budget") or {}).get("max_rounds")
        if goal.get("status") == "pursuing" \
                and max_rounds is not None \
                and (goal["usage"].get("rounds") or 0) >= max_rounds:
            self._limit_goal(goal, f"max_rounds {max_rounds} reached")

    def _count_rounds(self, snapshot):
        for goal_row in snapshot.get("goals") or []:
            self._count_round(goal_row["id"])

    def run(self, interval=60, once=False):
        while True:
            report = self.tick()
            if once:
                return report
            self.sleep(interval)

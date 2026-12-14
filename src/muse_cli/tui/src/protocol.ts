export type Chat = { session_id: string | null; title: string; account_id?: string }

/** One pasted/dropped image riding a send request (bridge validates size/mime). */
export type SendAttachment = { filename: string; mime_type: string; data_base64: string }

/** Safe, flat diagnostics the bridge may attach to a failed quota
 *  fetch (stage timings, route-hash prefix, attempt count…). The TUI
 *  re-filters keys/values before logging or showing them, so a stray
 *  credential-shaped entry never reaches tui.log or the screen. */
export type UsageDiagnostics =
  | Record<string, string | number | boolean | null | string[]
      | Array<Record<string, string | number | boolean | null>>>
  | string[]

/** Plan quota for one account; percent_used null means unlimited. */
export type AccountUsage = {
  plan?: string | null
  plan_code?: string | null
  is_paid?: boolean | null
  state?: string | null
  percent_used?: number | null
  /** False when the payload carried no usage state: percent is unknown, not unlimited. */
  quota_known?: boolean
  /** Epoch seconds when the quota period resets. */
  resets_at?: number | null
  quota_status?: string | null
  period_label?: string | null
  extra_tokens_total?: number | null
  extra_tokens_balance?: number | null
  extra_tokens_left_label?: string | null
  checked_at?: number | string | null
  /** Identity from the subscription payload, when it carries one
   *  (plan fallback detail shows it even if the row has none). */
  identity_name?: string | null
  identity_email?: string | null
  /** Why quota is unknown, when the bridge nests it in `usage`
   *  (plan known, quota_known false). The same fields may instead
   *  ride on the account_usage result row; the TUI reads both. */
  error?: string | null
  error_code?: string | null
  error_status?: number | null
  error_stage?: string | null
  error_reason?: string | null
  diagnostics?: UsageDiagnostics | null
}

/** What one account's agent is doing right now (bridge-derived). */
export type AccountActivity =
  | "working" | "tool" | "browser" | "approval"
  | "idle" | "offline" | "auth" | "connecting"

export type Account = {
  id: string
  label: string
  status: "signed_in" | "signed_out" | "unknown"
  connection?: ConnectionState
  connection_detail?: string | null
  vm_id?: string | null
  identity_name?: string | null
  /** Browser profile this account's login came from, so a signed-out
   *  account can say exactly which profile to reopen. `login_browser`
   *  is the bridge id ("chrome"), `login_profile` the profile
   *  directory ("Profile 3"), `login_profile_name` its display name
   *  in the browser ("Trading Age"). Absent on older bridges and on
   *  accounts imported before the source was recorded. */
  login_browser?: string | null
  login_browser_label?: string | null
  login_profile?: string | null
  login_profile_name?: string | null
  login_email?: string | null
  identity_email?: string | null
  /** Why the last connect/login attempt failed, when the bridge says. */
  login_error?: string | null
  error?: string | null
  has_cookies?: boolean
  /** ISO string or epoch (s or ms), depending on the bridge build. */
  last_used_at?: string | number | null
  last_checked_at?: string | number | null
  /** Epoch seconds when the saved login cookie expires; null = session/unknown. */
  cookie_expires_at?: number | null
  /** Flat quota percent when the bridge sends it outside `usage`. */
  usage_percent?: number | null
  unread?: number
  approvals?: number
  thinking?: boolean
  /** Agent is mid-turn (thinking/tool/browser, or blocked on approval). */
  working?: boolean
  /** Epoch ms when the current stretch of work began; null when idle. */
  working_since?: number | null
  status_seq?: number
  /** Epoch ms of the last sign of life from this account. */
  last_activity_at?: number | null
  activity?: AccountActivity
  /** Bridge's own words for the activity, e.g. "running tool". */
  activity_label?: string
  pending_approvals?: number
  active?: boolean
  /** Per-account policy; "inherit" (or absent) takes the global default. */
  auto_approve?: "off" | "safe" | "all" | "inherit" | string | null
  auto_approve_policy?: "off" | "safe" | "all" | string | null
  /** The account's own setting (null = unset, inherits the default). */
  auto_approve_set?: "off" | "safe" | "all" | string | null
  /** "account" (own setting) | "global_default" (inherited). */
  auto_approve_source?: string | null
  auto_approve_effective?: "off" | "safe" | "all" | string | null
  /** Global default, when the bridge sends it on the row (any name). */
  auto_approve_default?: "off" | "safe" | "all" | string | null
  auto_approve_global?: "off" | "safe" | "all" | string | null
  global_auto_approve?: "off" | "safe" | "all" | string | null
  default_auto_approve?: "off" | "safe" | "all" | string | null
  /** Short @mention alias ("wrk"); absent on older bridges — derive one. */
  alias?: string | null
  usage?: AccountUsage | null
  usage_error?: string | null
  /** Backend error detail for offline/usage, when it sends structured fields. */
  connection_error?: string | null
  error_code?: string | null
  error_status?: number | null
  usage_error_code?: string | null
  usage_error_status?: number | null
  /** Where the quota fetch failed ("hash", "auth", "parse",
   *  "timeout", …), the bridge's short human reason, and its safe
   *  diagnostics — from the account_usage row's error_stage /
   *  error_reason / diagnostics. Drive the status-line short reason
   *  ("quota ! 409 hash · Ctrl+U"), the detail overlay and tui.log. */
  usage_error_stage?: string | null
  usage_error_reason?: string | null
  usage_error_diagnostics?: UsageDiagnostics | null
  /** The same diagnostics under the row's own name, when an account
   *  row carries them directly instead of via account_usage. */
  error_stage?: string | null
  error_reason?: string | null
  diagnostics?: UsageDiagnostics | null
}

/** One account a Chrome-profile scan imported or refreshed (bridge shape). */
export type ChromeSyncEntry = {
  id?: string | null; label?: string; browser?: string; profile?: string
  vm_id?: string; identity_name?: string | null; reason?: string
}

/** Outcome of scanning Chrome profiles for muse.ai logins and importing
 *  them. The bridge sends arrays of entries; numbers are tolerated so an
 *  older bridge/fake cannot break the toast. */
export type ChromeSyncSummary = {
  imported: number | ChromeSyncEntry[]
  updated: number | ChromeSyncEntry[]
  skipped: number | ChromeSyncEntry[]
}

export type Session = {
  account_id?: string
  session_id: string | null
  title: string
  is_thread: boolean
  pinned: boolean
  archived: boolean
  updated_at_ms: number
  unread: number
}

export type FileRef = {
  path: string
  kind?: string
  mime?: string
  label?: string
  byte_len?: number
}

/** Quick replies the agent offered; `selected` is the one already picked, if any. */
export type Choice = { id: string; options: string[]; selected: string | null }

/** A link, browser task or other widget the agent showed, drawn as a small card. */
export type Card = {
  id: string | null
  kind: string
  title: string
  subtitle: string | null
  url: string | null
  status: string | null
}

export type Message = {
  seq: number
  id: string
  role: "user" | "assistant"
  text: string
  at_ms: number
  final: boolean
  push: boolean
  /** The id of the message this one replies to, when the server reports one. */
  reply_to?: string | null
  files: FileRef[]
  choices?: Choice[]
  card?: Card | null
  /** An image, file or card the agent added after its text, not a reply of its own. */
  widget?: boolean
}

export type ConnectionState = "connecting" | "online" | "offline" | "auth_needed"

export type ErrorKind = "auth" | "not_found" | "gateway" | "timeout" | "bad_request" | "internal" | "bridge"

export type BridgeErrorShape = { kind: ErrorKind; message: string; status?: number; code?: string }

export type FeedUnit = {
  id: string
  title: string
  date?: string
  edition?: string
  summary?: string
  reaction?: string | null
  emoji?: string | null
  kicker?: string | null
  category?: string | null
  source?: string | null
  why?: string | null
}

export type Goal = { id: string; title: string; status?: string; subtitle?: string }
export type Idea = { id: string; title: string; section?: string; summary?: string }
export type Task = {
  id: string
  title: string
  mode?: string
  enabled?: boolean
  pausable?: boolean
  schedule?: string
  next_run?: string | null
  timezone?: string
}
export type TaskRun = {
  run_id: string
  job_id: string
  status?: string
  trigger?: string
  scheduled?: string | null
  summary?: string | null
  error?: string | null
}
export type MailThread = {
  id: string
  subject?: string
  messages?: number
  participants?: unknown
  last_from?: string
  last_date?: string | null
  preview?: string
}
export type MailMessage = {
  id: string
  thread_id?: string
  direction?: string
  from?: string
  to?: unknown
  subject?: string
  date?: string | null
  text?: string
  attachments?: { index: number; filename?: string; mime?: string; size?: number }[]
}
export type ChatFile = FileRef & { seq?: number; message_id?: string }

/** One decision the server offers; `kind` is what goes back to it. */
export type ApprovalOption = { kind: string; label: string; scope?: string | null }
export type ApprovalDetail = { label: string; value: string }

/** A pending approval from the sentinel service (what the agent wants to do). */
export type Approval = {
  account_id?: string
  account_label?: string
  /** Why auto-approve did not decide this card (never-list, policy off…).
   *  Any of these names may carry it, depending on bridge build. */
  auto_approve_reason?: string | null
  auto_approve_blocked_reason?: string | null
  auto_approve_blocked_code?: string | null
  auto_approve_blocked?: string | { code?: string | null; reason?: string | null } | null
  auto_approve_policy?: "off" | "safe" | "all" | string | null
  auto_approve_source?: string | null
  auto_approve_default?: "off" | "safe" | "all" | string | null
  auto_approve_code?: string | null
  auto_approve_risk?: string | null
  risk?: string | null
  /** Needs-You code ("n1") when the bridge assigns one to approvals too. */
  code?: string | null
  id: string
  session_id: string | null
  title: string
  action: string
  summary: string
  details: ApprovalDetail[]
  expires_at_ms: number | null
  revision: number | null
  options: ApprovalOption[]
}

/** Orchestrator board (bridge `orchestrate_board`): goals the fleet is
 *  pursuing, the per-account tasks under them, and what needs the user.
 *  Timestamps may be epoch s/ms or ISO strings depending on the bridge. */
export type OrchGoalStatus = "drafting" | "pursuing" | "paused" | "achieved" | "unmet" | "budget_limited"
export type OrchTaskStatus = "open" | "working" | "waiting_approval" | "blocked" | "done" | "failed"
export type OrchTime = string | number | null

/** One spec assumption; `source` says who owns it (user said it, the AI
 *  proposed it, or --fast mode filled it in). Plain strings tolerated. */
export type OrchAssumption = string | {
  text?: string
  source?: "user" | "ai_proposed" | "fast_mode" | string
}

/** Ask→Goal spec/contract (drafting flow). Every field optional: older
 *  bridges send none of this, newer ones may send partial specs. List
 *  fields tolerate a single string; criteria may arrive under either name. */
export type OrchSpec = {
  title?: string | null
  objective?: string | null
  scope_in?: string[] | string | null
  scope_out?: string[] | string | null
  in_scope?: string[] | string | null
  out_scope?: string[] | string | null
  acceptance_criteria?: string[] | string | null
  criteria?: string[] | string | null
  done_criteria?: string | null
  constraints?: string[] | string | null
  assumptions?: OrchAssumption[] | null
  assumptions_user?: string[] | string | null
  assumptions_ai?: string[] | string | null
  open_questions?: string[] | string | null
  status?: "draft" | "ready" | "approved" | string | null
  fast?: boolean | null
  approved_at?: OrchTime
}

/** One clarifying question in an Ask→Goal round (at most 4 per card). */
export type OrchQuestion = {
  id?: string | null
  question?: string | null
  text?: string | null
  options?: (string | { label?: string; value?: string; recommended?: boolean })[] | null
  /** Index or label of the recommended option, when not flagged inline. */
  recommended?: number | string | null
  allow_custom?: boolean | null
  answer?: string | null
}

export type OrchGoal = {
  id: string
  title: string
  /** Short @mention alias ("ship"); absent on older bridges. */
  alias?: string | null
  objective?: string | null
  done_criteria?: string | null
  status: OrchGoalStatus
  spec?: OrchSpec | null
  questions?: OrchQuestion[] | null
  budget?: { max_nudges?: number | null; max_rounds?: number | null; max_minutes?: number | null; quota_percent?: number | null } | null
  usage?: { nudges?: number | null; rounds?: number | null; started_at?: OrchTime } | null
  orchestrator_account?: string | null
  created_at?: OrchTime
  updated_at?: OrchTime
  closed_at?: OrchTime
  close_reason?: string | null
}

export type OrchTask = {
  id: string
  goal_id: string
  alias?: string | null
  account_id?: string | null
  session_id?: string | null
  title: string
  status: OrchTaskStatus
  evidence?: string | null
  note?: string | null
  nudge_count?: number | null
  last_nudge_at?: OrchTime
  last_activity_at?: OrchTime
  last_seen_seq?: number | null
  created_at?: OrchTime
  updated_at?: OrchTime
  closed_at?: OrchTime
}

export type OrchInboxItem = {
  id: string
  kind: string
  text: string
  /** Needs-You code ("n1", shown as @n1); absent → position-derived. */
  code?: string | null
  title?: string | null
  /** Long-form detail for the Needs-You detail view; `text` is the summary. */
  detail?: string | null
  auto_approve_reason?: string | null
  auto_approve_blocked_reason?: string | null
  auto_approve_blocked_code?: string | null
  auto_approve_policy?: "off" | "safe" | "all" | string | null
  auto_approve_risk?: string | null
  goal_id?: string | null
  task_id?: string | null
  account_id?: string | null
  approval_id?: string | null
  created_at?: OrchTime
  resolved_at?: OrchTime
}

export type OrchestratorBoard = {
  paused: boolean
  orchestrator_account?: string | null
  orchestrator_session_id?: string | null
  /** account_id → @alias, when aliases live on the board not the rows. */
  account_aliases?: Record<string, string> | null
  /** Global auto-approve default, when the bridge sends one. */
  auto_approve_default?: "off" | "safe" | "all" | string | null
  auto_approve_global?: "off" | "safe" | "all" | string | null
  global_auto_approve?: "off" | "safe" | "all" | string | null
  default_auto_approve?: "off" | "safe" | "all" | string | null
  goals: OrchGoal[]
  tasks: OrchTask[]
  inbox: OrchInboxItem[]
}

export type OrchBudget = {
  max_nudges?: number | null
  max_rounds?: number | null
  max_minutes?: number | null
  quota_percent?: number | null
}

/** One message in the orchestrator account's own chat (`orchestrate_chat`).
 *  `final: false` is the in-progress draft while it is still writing. */
export type OrchChatMessage = {
  seq: number
  role: "user" | "assistant"
  text: string
  at_ms: number
  final: boolean
}

/** A system activity line for the chat transcript ("sent to worker X"). */
export type OrchActivity = { ts_ms: number; text: string }

/** A goal the orchestrator proposed in chat, awaiting Create/Dismiss. */
export type OrchProposal = {
  hash: string
  goal: { title: string; objective: string; done_criteria: string; alias?: string | null }
  tasks: { account_id: string; title: string; initial_message: string; alias?: string | null }[]
  /** Ask→Goal: the spec behind the proposal, and/or clarifying questions. */
  spec?: OrchSpec | null
  questions?: OrchQuestion[] | null
  goal_id?: string | null
}

export type OrchChat = {
  account_id: string | null
  session_id: string | null
  messages: OrchChatMessage[]
  activity: OrchActivity[]
  proposal: OrchProposal | null
  /** Pending Ask→Goal clarifying questions (≤4), when the bridge sends them. */
  questions?: OrchQuestion[] | null
  /** Pending goal spec awaiting Duyệt/Sửa/Huỷ, when sent outside a proposal. */
  spec?: OrchSpec | null
  spec_goal_id?: string | null
  error?: string | null
}

/** One browser profile for the /login picker (`login_profiles`). Field
 *  names vary by bridge build; the picker normalizes defensively. */
export type LoginProfile = {
  id?: string | null
  /** Bridge browser id ("chrome"); `browser_label` is for display. */
  browser: string
  browser_label?: string | null
  /** Profile directory inside the browser ("Profile 3"); some builds
   *  repeat it as `profile_dir`. `profile_name` is the name the user
   *  gave the profile in the browser ("Trading Age"). */
  profile: string
  profile_dir?: string | null
  profile_name?: string | null
  name?: string | null
  label?: string | null
  /** Already signed in to muse.ai in this profile. */
  logged_in?: boolean | null
  has_login?: boolean | null
  signed_in?: boolean | null
  /** "signed_in" | "signed_out" | "unknown" (unreadable profile). */
  login_state?: string | null
  readable?: boolean | null
  can_import?: boolean | null
  can_open?: boolean | null
  /** Why this profile cannot be read/imported, when it cannot. */
  error?: string | null
  probe_error?: string | null
  waiting?: boolean | null
  imported?: boolean | null
  vm_id?: string | null
  /** The muse-cli account this login matches, when known. */
  account_id?: string | null
  account_label?: string | null
  account_alias?: string | null
  identity_name?: string | null
  identity_email?: string | null
  email?: string | null
  expires?: number | string | null
}

export type OrchAuditEntry = { ts_ms: number; text: string }

/** Detail payload for one goal/task/worker (`orchestrate_detail`). */
export type OrchDetail = {
  kind: "goal" | "task" | "worker"
  goal?: OrchGoal | null
  task?: OrchTask | null
  account?: Account | null
  tasks: OrchTask[]
  audit: OrchAuditEntry[]
  latest_reply: { text: string; at_ms: number; seq: number } | null
  sessions: { session_id: string; title: string }[]
}

export type OrchAction =
  | "pause_goal" | "resume_goal" | "pause_all" | "resume_all"
  | "resolve_inbox" | "nudge_task" | "close_task"
  | "set_orchestrator" | "create_goal_proposal" | "dismiss_proposal"
  | "add_task" | "update_goal_budget" | "close_goal" | "add_goal"
  // Mentions / Needs-You / Ask→Goal. Older bridges reject these as
  // unknown actions; the controller falls back to a chat message then.
  | "set_alias" | "reply_inbox" | "answer_questions"
  | "approve_spec" | "edit_spec" | "cancel_spec"
export type OrchActionParams = {
  action: OrchAction
  goal_id?: string
  task_id?: string
  inbox_id?: string
  evidence?: string
  text?: string
  account_id?: string
  proposal?: OrchProposal
  hash?: string
  title?: string
  objective?: string
  done_criteria?: string
  session_id?: string | null
  initial_message?: string
  budget?: OrchBudget
  status?: string
  reason?: string
  /** set_alias: which kind + the new alias (no @). */
  kind?: "account" | "goal" | "task"
  alias?: string
  /** reply_inbox: the @n1 code as typed, alongside inbox_id. */
  code?: string
  /** answer_questions / spec actions. */
  answers?: { question_id?: string; question: string; answer: string }[]
  spec?: OrchSpec
}

export type Events = {
  ready: { version: string; demo: boolean; bridge_path?: string }
  connection: { account_id?: string; state: ConnectionState; detail?: string }
  message: { account_id?: string; session_id: string | null; message: Message }
  draft: { account_id?: string; session_id: string | null; message: Message }
  thinking: { account_id?: string; session_id: string | null; since_ms: number }
  idle: { account_id?: string; session_id: string | null; replied: boolean }
  unread: { account_id?: string; [key: string]: unknown }
  approvals: { account_id?: string; pending: Approval[]; auto_approve_default?: string | null; auto_approve_global?: string | null; global_auto_approve?: string | null }
  /** Authoritative per-account working/status snapshot from the bridge. */
  account_status: {
    account_id: string
    connection?: ConnectionState
    thinking?: boolean
    working?: boolean
    working_since?: number | null
    last_activity_at?: number | null
    activity?: AccountActivity
    activity_label?: string
    approvals?: number
    pending_approvals?: number
    unread?: number
    status_seq?: number
  }
  auto_approved: { account_id?: string; id: string; action?: string; title?: string; risk?: string; policy?: string; revision?: number | null; auto_approve_reason?: string | null; reason?: string | null }
  dictation: { account_id?: string; recording_id: string } & (
    | { state: "installing" }
    | { state: "recording" }
    | { state: "partial" | "done"; text: string }
    | { state: "error"; message: string; kind: "auth" | "dictation" }
  )
  voice_call: { account_id?: string; attempt_id: string } & (
    | { state: "connecting" | "installing" | "active" }
    | { state: "ended"; reason: string }
    | { state: "error"; message: string; kind?: "auth" }
  )
  log: { account_id?: string; level: string; text: string }
  accounts_updated: { accounts?: Account[]; active_account_id?: string; summary?: ChromeSyncSummary; auto_approve_default?: string | null; auto_approve_global?: string | null; global_auto_approve?: string | null }
  exit: { code: number | null; reason: string }
}

/** `/export` file format; the bridge picks its default when absent. */
export type ExportFormat = "md" | "json" | "html"

/** `export_chat` result: where the file landed and what is in it. */
export type ExportChatResult = {
  path: string
  dir: string
  format: ExportFormat
  messages: number
  attachments: number
  bytes: number
}

type A = { account_id?: string }

export type Methods = {
  connect: [A, { account_id?: string; account_label?: string; vm_id?: string; chat: Chat; identity?: any; accounts?: Account[]; active_account_id?: string; auth_error?: string; connection_error?: string; version?: string; bridge_path?: string; auto_approve_default?: string | null; auto_approve_global?: string | null; global_auto_approve?: string | null }]
  accounts: [{}, { accounts: Account[]; active_account_id: string; auto_approve_default?: string | null; auto_approve_global?: string | null; global_auto_approve?: string | null }]
  account_check: [A, { id: string; label: string; status: string; vm_id?: string | null; identity?: any; error?: string | null; accounts?: Account[]; active_account_id?: string }]
  account_add: [{ label: string }, { account: Account; accounts: Account[]; active_account_id: string }]
  account_rename: [{ account_id: string; label: string }, { accounts: Account[]; active_account_id: string }]
  account_remove: [{ account_id: string; purge?: boolean }, { accounts: Account[]; active_account_id: string }]
  account_auto_approve: [
    { account_id?: string; policy: "off" | "safe" | "all" | "default"; global?: boolean; all_accounts?: boolean; scope?: string },
    { accounts: Account[]; active_account_id: string; auto_approve_default?: string | null; auto_approve_global?: string | null; global_auto_approve?: string | null; applied_account_ids?: string[] },
  ]
  // force_rediscover is sent only by an explicit retry (Ctrl+U,
  // clicking a failed quota, palette): the bridge re-discovers the
  // quota route/hash instead of reusing its cached discovery.
  // Regular refreshes omit it. A failed fetch may still carry a
  // usage object with plan + quota_known false alongside error and
  // the structured error_*/diagnostics fields.
  account_usage: [
    A & { force_rediscover?: boolean },
    { account_id: string; label: string; usage: AccountUsage | null; error: string | null;
      error_code?: string | null; error_status?: number | null;
      error_stage?: string | null; error_reason?: string | null;
      diagnostics?: UsageDiagnostics | null },
  ]
  accounts_sync_chrome: [{}, { accounts: Account[]; active_account_id?: string; summary: ChromeSyncSummary }]
  login_profiles: [A, { profiles: LoginProfile[] }]
  login_profile_import: [{ browser: string; profile: string; id?: string }, { ok?: boolean; accounts?: Account[]; active_account_id?: string; account?: Account; summary?: ChromeSyncSummary }]
  login_profile_open: [{ browser: string; profile: string; id?: string }, { ok?: boolean; waiting?: boolean; message?: string }]
  login_profile_cancel: [{ browser?: string; profile?: string }, { ok?: boolean }]
  sessions: [A & { archived?: boolean }, { sessions: Session[] }]
  open: [A & { session_id: string | null; title: string; limit?: number; refresh?: boolean; cached?: boolean }, { chat: Chat; messages: Message[]; cached?: boolean }]
  history: [A & { limit?: number; before_seq?: number }, { messages: Message[] }]
  send: [A & { text: string; in_reply_to?: string; attachments?: SendAttachment[] }, { sent: boolean; baseline: number }]
  new_chat: [A & { title?: string }, { chat: Chat }]
  session_op: [A & { op: string; session_id: string; title?: string }, any]
  status: [A, { vm_id?: string; sessions?: number; unread?: any; identity?: any }]
  feed: [A & { limit?: number }, { units: FeedUnit[] }]
  feed_react: [A & { unit: string; reaction: string }, any]
  goals: [A, { goals: Goal[] }]
  goal: [A & { id: string }, any]
  ideas: [A, { ideas: Idea[] }]
  idea: [A & { id: string }, any]
  idea_exec: [A & { id: string }, any]
  tasks: [A, { tasks: Task[] }]
  task_runs: [A & { job?: string; limit?: number }, { runs: TaskRun[] }]
  task_pause: [A & { id: string }, any]
  task_resume: [A & { id: string }, any]
  email: [A, { mailbox?: any; threads: MailThread[] }]
  email_thread: [A & { id: string }, { messages: MailMessage[] }]
  files: [A & { limit?: number }, { files: ChatFile[] }]
  // Export one chat to a file on this machine. Absent name = the
  // bridge generates one, absent format = its default, absent
  // session_id = the focused account's open chat (the orchestrator
  // composer passes its pinned session explicitly when it knows it).
  export_chat: [
    A & { name?: string; format?: ExportFormat; session_id?: string | null },
    ExportChatResult,
  ]
  download: [A & { path: string; dir?: string }, { rows: { path: string; file?: string; bytes?: number; error?: string; skipped?: string }[] }]
  image_preview: [A & { path: string }, { data: string; mime: string; bytes: number }]
  orchestrate_board: [{}, { board: OrchestratorBoard; accounts: Account[]; auto_approve_default?: string | null; auto_approve_global?: string | null; global_auto_approve?: string | null }]
  orchestrate_action: [OrchActionParams, { ok: boolean; board: OrchestratorBoard }]
  orchestrate_chat: [{}, { board: OrchestratorBoard; accounts: Account[]; chat: OrchChat; auto_approve_default?: string | null; auto_approve_global?: string | null; global_auto_approve?: string | null }]
  orchestrate_chat_send: [{ text: string }, { ok: boolean; baseline: number; session_id: string | null; account_id: string | null; board: OrchestratorBoard }]
  orchestrate_detail: [{ kind: "goal" | "task" | "worker"; id: string }, { board: OrchestratorBoard; accounts: Account[]; detail: OrchDetail }]
  approvals: [A, { pending: Approval[]; auto_approve_default?: string | null; auto_approve_global?: string | null; global_auto_approve?: string | null }]
  approval_decide: [A & { id: string; decision: string; revision?: number | null; scope?: string | null }, { ok: boolean }]
  dictation_start: [A & { recording_id: string }, { starting: boolean }]
  dictation_stop: [A & { recording_id: string; cancel?: boolean }, { stopping: boolean }]
  voice_call_start: [A & { attempt_id: string }, null]
  voice_call_stop: [A & { attempt_id: string }, { stopping: boolean }]
  ping: [A, { pong: boolean; version?: string; bridge_path?: string }]
  shutdown: [A, {}]
}

// In-memory stand-in for `python -m muse_cli.bridge`, for tests and quick UI work
// (MUSE_CLI_TUI_FAKE=1). The Python bridge's --demo mode is the real demo.
import type { Transport } from "../src/bridge"
import type { Message, Session } from "../src/protocol"

export type FakeOptions = {
  authFails?: boolean
  mailOff?: boolean
  dictationFails?: boolean
  delayMs?: number
  streamMs?: number
  failFirstSend?: boolean
  voiceCallFails?: boolean | "auth"
  voiceStopStale?: boolean
  /** account_usage answers by account id; null usage + error simulates
   *  failure. A row may carry usage (plan, quota_known false) plus
   *  error/error_code/error_status/error_stage/error_reason/
   *  diagnostics, exactly like the real bridge; force_rediscover
   *  arrives in params for tests to assert on. */
  usage?: Record<string, { usage: any; error: string | null;
    error_code?: string | null; error_status?: number | null;
    error_stage?: string | null; error_reason?: string | null;
    diagnostics?: Record<string, string | number | boolean | null> | string[] | null }>
  usageFails?: boolean
  /** Extra response delay per bridge method, to simulate a slow bridge. */
  methodDelayMs?: Record<string, number>
  /** accounts_sync_chrome fails with this message. */
  syncFails?: string
  /** Chrome profiles hold an extra muse.ai login to import (default true). */
  chromeImport?: boolean
  /** orchestrate_board fails, like a bridge without the feature. */
  orchFails?: boolean
  /** No orchestrator account on the board yet (chat shows the picker). */
  orchNoAccount?: boolean
  /** login_* bridge methods are unknown, like an older bridge. */
  loginFails?: boolean
  /** export_chat fails with this message. */
  exportFails?: string
  /** Two extra signed-out accounts: one with a recorded source
   *  profile, one without any login metadata. */
  brokenAccounts?: boolean
}

const now = Date.now()
const min = 60_000

function msg(seq: number, role: "user" | "assistant", text: string, agoMin: number, extra: Partial<Message> = {}): Message {
  return { seq, id: `${role}-${seq}`, role, text, at_ms: now - agoMin * min, final: true, push: false, files: [], ...extra }
}

export function fakeData() {
  const sessions: Session[] = [
    { session_id: null, title: "main chat", is_thread: false, pinned: false, archived: false, updated_at_ms: now - 2 * min, unread: 0 },
    { session_id: "s-lisbon", title: "Trip to Lisbon", is_thread: true, pinned: true, archived: false, updated_at_ms: now - 50 * min, unread: 2 },
    { session_id: "s-bread", title: "Sourdough lab", is_thread: true, pinned: false, archived: false, updated_at_ms: now - 26 * 60 * min, unread: 0 },
  ]
  const messages: Record<string, Message[]> = {
    main: [
      msg(10, "user", "Morning! What's on today?", 30),
      msg(11, "assistant", "Morning! Three things:\n\n- **10:00** design review\n- **13:30** dentist\n- Pick up the *sourdough starter* from Maya", 29),
      msg(12, "user", "Can you draft a quick note to Maya?", 3),
      msg(13, "assistant", "Sure, here's a draft:\n\n> Hi Maya! Still okay if I swing by around 5 for the starter? 🍞", 2, {
        files: [{ path: "sandbox://workspace/note.png", kind: "image", mime: "image/png", byte_len: 48213 }],
      }),
    ],
    "s-lisbon": [msg(20, "user", "Best day trip from Lisbon?", 70), msg(21, "assistant", "**Sintra**, easily. Go early to beat the crowds.", 69)],
    "s-bread": [],
  }
  return { sessions, messages }
}

export function createFakeTransport(opts: FakeOptions = {}): Transport & { sent: any[]; emitEvent: (event: string, data: unknown) => void; setApprovals: (rows: any[], accountId?: string) => void } {
  const accounts: any[] = [
    { id: "personal", label: "Personal", alias: "per", auto_approve: "off", auto_approve_set: "off", auto_approve_source: "account", auto_approve_default: "off", status: "signed_in", connection: "online", has_cookies: true,
      identity_name: "Test Muse", login_browser: "chrome", login_profile: "Default",
      login_profile_name: "Personal", login_email: "personal@example.com", vm_id: "vm-personal", unread: 2, approvals: 0, pending_approvals: 0,
      thinking: false, working: false, working_since: null, last_activity_at: now - 2 * min,
      activity: "idle", activity_label: "idle",
      last_used_at: new Date(now - 5 * min).toISOString(),
      last_checked_at: Math.floor((now - 12 * min) / 1000),
      cookie_expires_at: Math.floor(now / 1000) + 3 * 24 * 3600, usage_percent: 28 },
    { id: "work", label: "Work", alias: "wrk", auto_approve: "all", auto_approve_set: "all", auto_approve_source: "account", auto_approve_default: "off", status: "signed_in", connection: "online", has_cookies: true,
      identity_name: "Work Muse", login_browser: "brave", login_profile: "Profile 1",
      login_profile_name: "Work", login_email: "work@example.com", vm_id: "vm-work", unread: 1, approvals: 1, pending_approvals: 1,
      thinking: true, working: true, working_since: now - 5 * min, last_activity_at: now - min,
      activity: "approval", activity_label: "approval",
      last_used_at: Math.floor((now - 2 * 60 * min) / 1000),
      last_checked_at: new Date(now - 26 * 60 * min).toISOString(),
      cookie_expires_at: Math.floor(now / 1000) + 90 * 24 * 3600, usage_percent: null },
  ]
  if (opts.brokenAccounts) {
    accounts.push(
      { id: "chrome-profile-3", label: "Chrome Profile 3", alias: "cp3", auto_approve: "off",
        status: "signed_out", connection: "auth_needed", has_cookies: true,
        identity_name: "Trading Muse", login_browser: "chrome", login_profile: "Profile 3",
        login_profile_name: "Trading Age", login_email: "trading.age@example.com",
        connection_detail: "saved login was refused by muse.ai (401) — sign in again in the source profile",
        vm_id: "vm-trading", unread: 0, approvals: 0, pending_approvals: 0,
        thinking: false, working: false, working_since: null, last_activity_at: now - 60 * min,
        activity: "auth", activity_label: "sign-in needed",
        last_used_at: null, last_checked_at: Math.floor(now / 1000),
        cookie_expires_at: null, usage_percent: null },
      { id: "mystery", label: "Mystery", alias: "mys", auto_approve: "off",
        status: "signed_out", connection: "offline", has_cookies: true,
        identity_name: null, vm_id: null, unread: 0, approvals: 0, pending_approvals: 0,
        thinking: false, working: false, working_since: null, last_activity_at: null,
        activity: "offline", activity_label: "offline",
        last_used_at: null, last_checked_at: null,
        cookie_expires_at: null, usage_percent: null },
    )
  }
  const byAccount: Record<string, ReturnType<typeof fakeData>> = { personal: fakeData(), work: fakeData() }
  byAccount.work!.sessions[1] = { ...byAccount.work!.sessions[1]!, session_id: "s-sprint", title: "Sprint board", unread: 1 }
  byAccount.work!.messages.main = [
    msg(210, "user", "Standup notes?", 20),
    msg(211, "assistant", "Work main chat: the sprint board is green.", 19),
  ]
  byAccount.work!.messages["s-sprint"] = [msg(220, "assistant", "Sprint board updated.", 10)]

  // Orchestrator board seed: every goal/task status, plus inbox items.
  const board: any = {
    paused: false,
    orchestrator_account: opts.orchNoAccount ? null : "personal",
    orchestrator_session_id: opts.orchNoAccount ? null : "s-orch",
    account_aliases: { personal: "per", work: "wrk", research: "res" },
    goals: [
      { id: "og1", alias: "ship", title: "Ship the release", objective: "Get v2 out the door", done_criteria: "Release tagged and notes posted",
        status: "pursuing", budget: { max_nudges: 12, max_rounds: 6, max_minutes: 240, quota_percent: 80 },
        usage: { nudges: 3, rounds: 2, started_at: now - 42 * min }, orchestrator_account: "personal",
        created_at: now - 60 * min, updated_at: now - 2 * min, closed_at: null, close_reason: null },
      { id: "og5", alias: "docs", title: "Launch the new documentation site for the whole product line",
        objective: "Publish the rewritten docs and announce them to existing users",
        done_criteria: "Docs live at the public URL, announcement posted, old links redirect",
        status: "drafting", budget: { max_nudges: 12, max_rounds: 6, max_minutes: 240, quota_percent: 80 },
        usage: { nudges: 0, rounds: 1, started_at: now - 6 * min }, orchestrator_account: "personal",
        created_at: now - 6 * min, updated_at: now - 2 * min, closed_at: null, close_reason: null,
        spec: {
          objective: "Publish the rewritten docs and announce them to existing users",
          scope_in: ["New docs site build + deploy", "Redirects from old URLs", "Launch announcement"],
          scope_out: ["Rewriting API reference content", "Paid promotion"],
          acceptance_criteria: ["Docs live at the public URL", "Old links redirect", "Announcement posted"],
          constraints: ["No downtime for the current site", "Finish before Friday"],
          assumptions: [
            { text: "Existing users get the announcement in-app", source: "user" },
            { text: "Work account owns the deploy", source: "ai_proposed" },
          ],
          open_questions: ["Custom domain or project subdomain?"],
          status: "draft", fast: false,
        },
        questions: [
          { id: "q1", question: "Deploy docs ở domain nào?",
            options: [
              { label: "docs.example.com", recommended: true },
              { label: "example.com/docs" },
              { label: "Subdomain tạm rồi chuyển sau" },
            ] },
          { id: "q2", question: "Ai viết announcement?",
            options: ["@wrk Work", "@per Personal", "Orchestrator tự viết"] },
        ] },
      { id: "og2", alias: "clean", title: "Clean the inbox", objective: "Zero unread", done_criteria: "Inbox empty",
        status: "paused", budget: { max_nudges: 5, max_rounds: 3, max_minutes: 60, quota_percent: 50 },
        usage: { nudges: 1, rounds: 1, started_at: now - 90 * min }, orchestrator_account: "personal",
        created_at: now - 120 * min, updated_at: now - 30 * min, closed_at: null, close_reason: null },
      { id: "og3", alias: "venue", title: "Book the venue", objective: "Find a hall", done_criteria: "Contract signed",
        status: "achieved", budget: { max_nudges: 8, max_rounds: 4, max_minutes: 120, quota_percent: 60 },
        usage: { nudges: 2, rounds: 2, started_at: now - 300 * min }, orchestrator_account: "personal",
        created_at: now - 400 * min, updated_at: now - 200 * min, closed_at: now - 200 * min, close_reason: "done" },
      { id: "og4", alias: "comp", title: "Research competitors", objective: "Survey the market", done_criteria: "Report written",
        status: "budget_limited", budget: { max_nudges: 4, max_rounds: 2, max_minutes: 45, quota_percent: 40 },
        usage: { nudges: 4, rounds: 2, started_at: now - 50 * min }, orchestrator_account: "personal",
        created_at: now - 80 * min, updated_at: now - 5 * min, closed_at: null, close_reason: null },
    ],
    tasks: [
      { id: "ot1", alias: "notes", goal_id: "og1", account_id: "work", session_id: "s-sprint", title: "Draft release notes",
        status: "working", evidence: null, note: null, nudge_count: 1, last_nudge_at: now - 10 * min,
        last_activity_at: now - min, last_seen_seq: 42, created_at: now - 40 * min, updated_at: now - min, closed_at: null },
      { id: "ot2", alias: "ann", goal_id: "og1", account_id: "work", session_id: null, title: "Post the announcement",
        status: "waiting_approval", evidence: null, note: null, nudge_count: 0, last_nudge_at: null,
        last_activity_at: now - 3 * min, last_seen_seq: 7, created_at: now - 35 * min, updated_at: now - 3 * min, closed_at: null },
      { id: "ot3", alias: "tag", goal_id: "og1", account_id: "personal", session_id: null, title: "Tag the build",
        status: "open", evidence: null, note: null, nudge_count: 0, last_nudge_at: null,
        last_activity_at: null, last_seen_seq: null, created_at: now - 30 * min, updated_at: now - 30 * min, closed_at: null },
      { id: "ot4", alias: "arch", goal_id: "og2", account_id: "work", session_id: null, title: "Archive old threads",
        status: "blocked", evidence: null, note: "Waiting on a label decision", nudge_count: 2, last_nudge_at: now - 20 * min,
        last_activity_at: now - 25 * min, last_seen_seq: 3, created_at: now - 90 * min, updated_at: now - 25 * min, closed_at: null },
      { id: "ot5", alias: "sign", goal_id: "og3", account_id: "personal", session_id: null, title: "Sign the contract",
        status: "done", evidence: "Signed copy in Drive", note: null, nudge_count: 0, last_nudge_at: null,
        last_activity_at: now - 200 * min, last_seen_seq: 9, created_at: now - 300 * min, updated_at: now - 200 * min, closed_at: now - 200 * min },
      { id: "ot6", alias: "scrape", goal_id: "og4", account_id: "research", session_id: null, title: "Scrape pricing pages",
        status: "failed", evidence: null, note: "Site blocked the crawler", nudge_count: 3, last_nudge_at: now - 15 * min,
        last_activity_at: now - 12 * min, last_seen_seq: 5, created_at: now - 70 * min, updated_at: now - 12 * min, closed_at: now - 12 * min },
    ],
    inbox: [
      { id: "oi1", code: "n1", kind: "ask_user",
        title: "Which label scheme should archiving use?",
        text: "Which label scheme should archiving use? @wrk found three schemes in the mailbox: " +
          "year-based (2024/, 2025/), project-based (release/, docs/), and sender-based. " +
          "Year-based is reversible and matches the existing folders, but project-based is what " +
          "you asked for in March. Archiving is blocked until you pick one — reply here or type " +
          "\"@n1 <scheme>\" in the orchestrator chat and @arch will continue immediately.",
        detail: "Counts: year-based would move 1,240 threads, project-based 986, sender-based 1,402. " +
          "Nothing is deleted either way; labels only. The worker already dry-ran all three and " +
          "the numbers above are from that dry run, so picking one is the only remaining step.",
        goal_id: "og2",
        task_id: "ot4", account_id: "work", approval_id: null, created_at: now - 4 * min, resolved_at: null },
      { id: "oi2", code: "n2", kind: "idle", text: "Research went quiet on release notes", goal_id: "og1",
        task_id: "ot1", account_id: "research", approval_id: null, created_at: now - 8 * min, resolved_at: null },
      { id: "oi4", code: "n3", kind: "approval",
        text: "Post the announcement to the public channel",
        auto_approve_blocked_reason: "gửi tin ra ngoài (never-list) — auto-approve all vẫn phải hỏi",
        goal_id: "og1", task_id: "ot2", account_id: "work", approval_id: null,
        created_at: now - 2 * min, resolved_at: null },
      { id: "oi3", kind: "done", text: "Venue booked", goal_id: "og3", task_id: "ot5",
        account_id: "personal", approval_id: null, created_at: now - 200 * min, resolved_at: now - 190 * min },
    ],
  }
  const boardCopy = () => JSON.parse(JSON.stringify(board))

  // /login picker seed: signed-in profiles (one matched, one new) and
  // one signed-out profile that "signs in" after login_profile_open +
  // the next list (the picker's Rescan/poll).
  const loginProfiles: any[] = [
    { browser: "chrome", browser_label: "Chrome", profile: "Default", profile_name: "Personal",
      name: "Personal", logged_in: true, login_state: "signed_in",
      account_id: "personal", account_label: "Personal", account_alias: "per",
      identity_name: "Test Muse", identity_email: "personal@example.com" },
    { browser: "chrome", browser_label: "Chrome", profile: "Profile 7",
      profile_name: "Research — thị trường châu Á và các sàn giao dịch dài hạn",
      name: "Research", logged_in: true, login_state: "signed_in",
      account_id: "research", account_label: "Research", account_alias: "res",
      identity_name: "Research Muse", identity_email: "research@example.com" },
    { browser: "brave", browser_label: "Brave", profile: "Profile 1", profile_name: "Work",
      name: "Work", logged_in: true, login_state: "signed_in",
      account_id: "work", account_label: "Work", account_alias: "wrk",
      identity_name: "Work Muse", identity_email: "work@example.com" },
    { browser: "chrome", browser_label: "Chrome", profile: "Profile 9",
      profile_name: "New account", name: "New account",
      logged_in: false, login_state: "signed_out" },
    { browser: "edge", browser_label: "Edge", profile: "Default", profile_name: "Default",
      name: "Default", logged_in: null, login_state: "unknown", readable: false,
      error: "reading Edge profiles directly is macOS-only; sign in with Chrome or use the dedicated sign-in window instead" },
    { browser: "chrome", browser_label: "Chrome", profile: "Profile 3",
      profile_name: "Trading Age", name: "Trading Age",
      logged_in: false, login_state: "signed_out",
      account_id: "chrome-profile-3", account_label: "Chrome Profile 3", account_alias: "cp3",
      identity_name: "Trading Muse", identity_email: "trading.age@example.com" },
  ]
  let loginOpenedKey: string | null = null

  // Orchestrator chat seed: a short conversation, activity lines and a
  // proposal waiting for Create/Dismiss.
  let orchSeq = 500
  const orchChat: any = {
    account_id: opts.orchNoAccount ? null : "personal",
    session_id: opts.orchNoAccount ? null : "s-orch",
    messages: opts.orchNoAccount ? [] : [
      { seq: 501, role: "user", text: "How is the release going? (@ship — ping @wrk if @notes slips)", at_ms: now - 12 * min, final: true },
      { seq: 502, role: "assistant", text: "On track: release notes (@notes) are being drafted by @wrk, @ann waits on your approval (@n3), and @tag is queued for @per. @docs is drafting — chốt 2 câu bên dưới nhé.",
        at_ms: now - 11 * min, final: true },
    ],
    activity: opts.orchNoAccount ? [] : [
      { ts_ms: now - 10 * min, text: "Sent to worker Work: Draft release notes" },
      { ts_ms: now - 4 * min, text: "Work is waiting on your approval" },
    ],
    questions: opts.orchNoAccount ? null : [
      { id: "q1", question: "Deploy docs ở domain nào?",
        options: [
          { label: "docs.example.com", recommended: true },
          { label: "example.com/docs" },
          { label: "Subdomain tạm rồi chuyển sau" },
        ] },
      { id: "q2", question: "Ai viết announcement?",
        options: ["@wrk Work", "@per Personal", "Orchestrator tự viết"] },
    ],
    proposal: opts.orchNoAccount ? null : {
      hash: "prop-1",
      goal: { alias: "docs", title: "Launch the docs site", objective: "Publish the new docs and announce them",
        done_criteria: "Docs live at the public URL and announcement posted" },
      tasks: [
        { alias: "deploy", account_id: "work", title: "Build and deploy the docs site",
          initial_message: "Build the docs site and deploy it, then report the public URL." },
        { alias: "post", account_id: "personal", title: "Write the launch announcement",
          initial_message: "Draft a short launch announcement for the docs site." },
      ],
      spec: {
        objective: "Publish the new docs and announce them",
        scope_in: ["Build + deploy docs site", "Redirects from old URLs", "Launch announcement"],
        scope_out: ["Rewriting API reference", "Paid promotion"],
        acceptance_criteria: ["Docs live at the public URL", "Announcement posted"],
        constraints: ["No downtime", "Before Friday"],
        assumptions: [
          { text: "Announcement goes in-app", source: "user" },
          { text: "@wrk owns the deploy", source: "ai_proposed" },
        ],
        open_questions: ["Custom domain?"],
        status: "ready", fast: false,
      },
    },
  }
  orchSeq = 502
  let orchGoalSeq = 10
  let orchTaskSeq = 10
  let orchPropSeq = 1
  const orchChatCopy = () => JSON.parse(JSON.stringify(orchChat))
  let accountId = "personal"
  let autoApproveDefault = "off"
  const data = () => byAccount[accountId] ?? byAccount.personal!
  const activeByAccount: Record<string, string | null> = { personal: null, work: null }
  let active: string | null = null
  let seq = 100
  const lineCbs: ((l: string) => void)[] = []
  const closeCbs: ((c: number | null) => void)[] = []
  const sent: any[] = []
  const approvalsByAccount: Record<string, any[]> = { personal: [], work: [] }
  const approvals = () => approvalsByAccount[accountId] ?? []
  let calling: string | null = null
  const delay = opts.delayMs ?? 5
  const emit = (obj: unknown) => setTimeout(() => lineCbs.forEach((cb) => cb(JSON.stringify(obj))), 0)
  const emitApprovals = (id = accountId) => emit({ event: "approvals", data: { account_id: id, pending: approvalsByAccount[id] ?? [] } })
  // Keep the fake account rows' working/status fields in step with what
  // happens, like the real bridge's account_status events.
  const syncApprovalRow = (id: string) => {
    const row = accounts.find((a) => a.id === id)
    if (!row) return
    const n = (approvalsByAccount[id] ?? []).length
    row.approvals = row.pending_approvals = n
    row.activity = n > 0 ? "approval" : row.working ? "working" : "idle"
    row.activity_label = row.activity
    row.last_activity_at = Date.now()
  }
  const emitStatus = (id: string) => {
    const row = accounts.find((a) => a.id === id)
    if (!row) return
    emit({ event: "account_status", data: {
      account_id: id, connection: row.connection, thinking: row.thinking,
      working: row.working, working_since: row.working_since,
      last_activity_at: row.last_activity_at, activity: row.activity,
      activity_label: row.activity_label, approvals: row.approvals,
      pending_approvals: row.pending_approvals, unread: row.unread } })
  }
  const key = () => active ?? "main"
  let authed = !opts.authFails
  let failSend = opts.failFirstSend
  let recordingId: string | null = null

  setTimeout(() => emit({ event: "ready", data: { version: "0.0.0-test", demo: true, bridge_path: "/fake/bridge.py" } }), 0)

  function handle(method: string, params: any): any {
    if (params?.account_id && byAccount[params.account_id]) {
      accountId = params.account_id
      active = activeByAccount[accountId] ?? null
    }
    const acct = accountId
    switch (method) {
      case "connect":
        if (!authed) return { account_id: acct, vm_id: null, chat: { session_id: null, title: "main chat" },
          identity: null, accounts: [accounts[0]], active_account_id: acct,
          auth_error: "no cookies at ~/.config/muse-cli/cookies.txt" }
        return { account_id: acct, vm_id: `vm-${acct}`, chat: { session_id: active, title: "main chat" },
          identity: { name: acct === "work" ? "Work Muse" : "Test" },
          version: "0.0.0-test", bridge_path: "/fake/bridge.py",
          accounts: accounts.map((a) => ({ ...a, active: a.id === acct })), active_account_id: acct }
      case "accounts":
        return { accounts, active_account_id: accountId, auto_approve_default: autoApproveDefault }
      case "account_add": {
        const id = String(params.label).toLowerCase().replace(/[^a-z0-9]+/g, "-")
        if (!byAccount[id]) {
          byAccount[id] = fakeData()
          approvalsByAccount[id] = []
          accounts.push({ id, label: params.label, status: "unknown", connection: "auth_needed", has_cookies: false,
            identity_name: null, vm_id: null, unread: 0, approvals: 0, pending_approvals: 0,
            thinking: false, working: false, working_since: null, last_activity_at: null,
            activity: "auth", activity_label: "sign-in needed",
            last_used_at: null, last_checked_at: null, cookie_expires_at: null, usage_percent: null })
        }
        return { account: accounts.find((a) => a.id === id), accounts, active_account_id: accountId }
      }
      case "account_check": {
        const row = accounts.find((a) => a.id === acct)
        if (!row) throw { kind: "bad_request", message: `unknown account '${acct}'` }
        row.last_checked_at = Math.floor(Date.now() / 1000)
        const ok = row.has_cookies !== false
        if (ok) Object.assign(row, { status: "signed_in", connection: "online" })
        return { id: acct, label: row.label, status: ok ? "signed_in" : "signed_out",
          vm_id: ok ? row.vm_id : null, identity: ok ? { name: row.identity_name } : null,
          error: ok ? null : "no cookies saved for this account",
          accounts, active_account_id: accountId }
      }
      case "account_rename": {
        const row = accounts.find((a) => a.id === params.account_id)
        if (!row) throw { kind: "bad_request", message: `unknown account '${params.account_id}'` }
        if (!String(params.label ?? "").trim()) throw { kind: "bad_request", message: "label can't be empty" }
        row.label = String(params.label).trim()
        return { accounts, active_account_id: accountId }
      }
      case "account_auto_approve": {
        // Mirror the bridge: {global:true} sets the default unset
        // accounts inherit; {policy:"default"} clears one account.
        if (params.global || params.scope === "global" || !params.account_id) {
          if (!["off", "safe", "all"].includes(params.policy)) throw { kind: "bad_request", message: "bad policy" }
          autoApproveDefault = params.policy
          const applied: string[] = []
          for (const row of accounts) {
            row.auto_approve_default = autoApproveDefault
            if (row.auto_approve_set == null) {
              row.auto_approve = autoApproveDefault
              row.auto_approve_source = "global_default"
              applied.push(row.id)
            }
          }
          return { accounts, active_account_id: accountId,
            auto_approve_default: autoApproveDefault, applied_account_ids: applied }
        }
        const row = accounts.find((a) => a.id === params.account_id)
        if (!row) throw { kind: "bad_request", message: `unknown account '${params.account_id}'` }
        if (params.policy === "default") {
          row.auto_approve_set = null
          row.auto_approve_source = "global_default"
          row.auto_approve = autoApproveDefault
          row.auto_approve_default = autoApproveDefault
          return { accounts, active_account_id: accountId, auto_approve_default: autoApproveDefault }
        }
        if (!["off", "safe", "all"].includes(params.policy)) throw { kind: "bad_request", message: "bad policy" }
        row.auto_approve = params.policy
        row.auto_approve_set = params.policy
        row.auto_approve_source = "account"
        row.auto_approve_default = autoApproveDefault
        return { accounts, active_account_id: accountId, auto_approve_default: autoApproveDefault }
      }
      case "account_remove": {
        const i = accounts.findIndex((a) => a.id === params.account_id)
        if (i < 0) throw { kind: "bad_request", message: `unknown account '${params.account_id}'` }
        if (accounts.length <= 1) throw { kind: "bad_request", message: "can't remove the last account" }
        accounts.splice(i, 1)
        delete byAccount[params.account_id]
        delete approvalsByAccount[params.account_id]
        if (accountId === params.account_id) {
          accountId = accounts[0]!.id
          active = activeByAccount[accountId] ?? null
        }
        return { accounts, active_account_id: accountId }
      }
      case "account_usage": {
        if (opts.usageFails) return { account_id: acct, label: acct, usage: null,
          error: "usage service unavailable", error_code: "usage_unavailable",
          error_status: 503, error_stage: "gateway",
          error_reason: "usage service unavailable",
          diagnostics: { attempt: 1, route: "account_usage" } }
        const resets = Math.floor(Date.now() / 1000) + 3 * 24 * 3600
        const byId: Record<string, any> = opts.usage ?? {
          personal: { usage: { plan: "Plus", plan_code: "plus", is_paid: true, state: "active",
            percent_used: 28, resets_at: resets, quota_status: "ok", period_label: "this week",
            extra_tokens_total: 100000, extra_tokens_balance: 42000,
            extra_tokens_left_label: "42k extra tokens left", checked_at: Math.floor(Date.now() / 1000) }, error: null },
          work: { usage: { plan: "Team", plan_code: "team", is_paid: true, state: "active",
            percent_used: null, resets_at: null, quota_status: "unlimited", period_label: null,
            extra_tokens_total: null, extra_tokens_balance: null,
            extra_tokens_left_label: null, checked_at: Math.floor(Date.now() / 1000) }, error: null },
          research: { usage: { plan: "Plus", plan_code: "plus", is_paid: true, state: "active",
            percent_used: 86, resets_at: resets, quota_status: "ok", period_label: "this week",
            extra_tokens_total: null, extra_tokens_balance: null,
            extra_tokens_left_label: null, checked_at: Math.floor(Date.now() / 1000) }, error: null },
        }
        const row = byId[acct]
        return row
          ? { account_id: acct, label: accounts.find((a) => a.id === acct)?.label ?? acct, ...row }
          : { account_id: acct, label: acct, usage: null, error: "not connected" }
      }
      case "accounts_sync_chrome": {
        if (opts.syncFails) throw { kind: "bad_request", message: opts.syncFails }
        // Same shape as the Python bridge: arrays of entry objects.
        const imported: any[] = [], updated: any[] = []
        // Expired/never-connected accounts whose login is in Chrome get refreshed.
        for (const row of accounts) {
          if (row.has_cookies === false) {
            Object.assign(row, { has_cookies: true, status: "signed_in", connection: "online",
              ...(row.working || row.pending_approvals ? {} : { activity: "idle", activity_label: "idle" }) })
            updated.push({ browser: "chrome", profile: "Profile 4", vm_id: row.vm_id,
              identity_name: row.identity_name ?? null, id: row.id, label: row.label })
          }
        }
        if (!authed && opts.chromeImport !== false) {
          authed = true
          const row = accounts[0]
          if (row) {
            Object.assign(row, { has_cookies: true, status: "signed_in", connection: "online",
              ...(row.working || row.pending_approvals ? {} : { activity: "idle", activity_label: "idle" }) })
            updated.push({ browser: "chrome", profile: "Profile 4", vm_id: row.vm_id,
              identity_name: row.identity_name ?? null, id: row.id, label: row.label })
          }
        }
        if (opts.chromeImport !== false && !accounts.some((a) => a.id === "research")) {
          byAccount.research = fakeData()
          approvalsByAccount.research = []
          accounts.push({ id: "research", label: "Research", alias: "res", auto_approve: "safe", status: "signed_in", connection: "online", has_cookies: true,
            identity_name: "Research Muse", vm_id: "vm-research", unread: 0, approvals: 0, pending_approvals: 0,
            thinking: true, working: true, working_since: Date.now() - 2 * min - 10_000,
            last_activity_at: Date.now(), activity: "working", activity_label: "working",
            last_used_at: null, last_checked_at: Math.floor(now / 1000),
            cookie_expires_at: Math.floor(now / 1000) + 90 * 24 * 3600, usage_percent: 86 })
          imported.push({ browser: "chrome", profile: "Profile 7", vm_id: "vm-research",
            identity_name: "Research Muse", id: "research", label: "Research" })
        }
        return { accounts, active_account_id: accountId,
          summary: { imported, updated, skipped: [] } }
      }
      case "login_profiles": {
        if (opts.loginFails) throw { kind: "bad_request", message: "unknown method login_profiles" }
        // An opened profile has finished signing in by the next list.
        if (loginOpenedKey) {
          const row = loginProfiles.find((p) => `${p.browser}:${p.profile}` === loginOpenedKey)
          if (row && !row.logged_in) {
            row.logged_in = true
            row.account_id = "new-account"
            row.account_label = "New account"
            row.account_alias = "new"
          }
          loginOpenedKey = null
        }
        return { profiles: JSON.parse(JSON.stringify(loginProfiles)) }
      }
      case "login_profile_open": {
        if (opts.loginFails) throw { kind: "bad_request", message: "unknown method login_profile_open" }
        const row = loginProfiles.find((p) => p.browser === params.browser && p.profile === params.profile)
        if (!row) throw { kind: "not_found", message: `unknown profile ${params.browser}/${params.profile}` }
        loginOpenedKey = `${row.browser}:${row.profile}`
        return { ok: true, waiting: true }
      }
      case "login_profile_cancel":
        loginOpenedKey = null
        return { ok: true }
      case "login_profile_import": {
        if (opts.loginFails) throw { kind: "bad_request", message: "unknown method login_profile_import" }
        const row = loginProfiles.find((p) => p.browser === params.browser && p.profile === params.profile)
        if (!row) throw { kind: "not_found", message: `unknown profile ${params.browser}/${params.profile}` }
        if (!row.logged_in) throw { kind: "bad_request", message: "profile is not signed in to muse.ai" }
        const id = row.account_id ?? "imported"
        if (!accounts.some((a) => a.id === id)) {
          byAccount[id] = fakeData()
          approvalsByAccount[id] = []
          accounts.push({ id, label: row.account_label ?? id, alias: row.account_alias ?? undefined,
            auto_approve: "off", status: "signed_in", connection: "online", has_cookies: true,
            identity_name: row.account_label ?? id, vm_id: `vm-${id}`, unread: 0, approvals: 0,
            pending_approvals: 0, thinking: false, working: false, working_since: null,
            last_activity_at: Date.now(), activity: "idle", activity_label: "idle",
            last_used_at: null, last_checked_at: Math.floor(now / 1000),
            cookie_expires_at: Math.floor(now / 1000) + 90 * 24 * 3600, usage_percent: 12 })
        }
        return { ok: true, accounts, active_account_id: accountId,
          account: accounts.find((a) => a.id === id) }
      }
      case "sessions":
        return { sessions: data().sessions }
      case "open": {
        active = params.session_id ?? null
        activeByAccount[acct] = active
        const s = data().sessions.find((x) => (x.session_id ?? null) === active)
        if (!s && active) throw { kind: "not_found", message: "session not found", status: 404 }
        return { chat: { session_id: active, title: s?.title ?? "main chat" }, messages: data().messages[key()] ?? [] }
      }
      case "history": {
        const list = data().messages[key()] ?? []
        return { messages: list.filter((m) => params.before_seq == null || m.seq < params.before_seq) }
      }
      case "send": {
        if (failSend) {
          failSend = false
          throw { kind: "gateway", message: "test send rejected" }
        }
        const sid = active
        const user = { ...msg(++seq, "user", params.text, 0), at_ms: Date.now(), reply_to: params.in_reply_to ?? null,
          files: (params.attachments ?? []).map((a: any) => ({ path: `sandbox://workspace/${a.filename}`, kind: "image", mime: a.mime_type, label: a.filename, byte_len: Math.floor(a.data_base64.length * 3 / 4) })) }
        ;(data().messages[key()] ??= []).push(user)
        const reply = `You said **${params.text}**. Here's a list:\n\n- one\n- two`
        const id = `assistant-${++seq}`
        const replySeq = seq
        setTimeout(() => {
          const row = accounts.find((a) => a.id === acct)
          if (row) {
            if (!row.working) row.working_since = Date.now()
            Object.assign(row, { thinking: true, working: true, last_activity_at: Date.now(),
              activity: row.pending_approvals ? "approval" : "working" })
            row.activity_label = row.activity
          }
          emit({ event: "message", data: { account_id: acct, session_id: sid, message: user } })
          emit({ event: "thinking", data: { account_id: acct, session_id: sid, since_ms: row?.working_since ?? Date.now() } })
          emitStatus(acct)
        }, delay)
        const words = reply.split(/(?<= )/)
        let acc = ""
        const step = opts.streamMs ?? 20
        words.forEach((w, i) => {
          setTimeout(() => {
            acc += w
            emit({ event: "draft", data: { account_id: acct, session_id: sid, message: { ...msg(replySeq, "assistant", acc, 0), id, final: false, at_ms: Date.now() } } })
          }, delay * 2 + step * (i + 1))
        })
        setTimeout(() => {
          const final = { ...msg(replySeq, "assistant", reply, 0), id, at_ms: Date.now() }
          ;((byAccount[acct] ?? data()).messages[sid ?? "main"] ??= []).push(final)
          const row = accounts.find((a) => a.id === acct)
          if (row) Object.assign(row, { thinking: false, working: false, working_since: null,
            last_activity_at: Date.now(),
            activity: row.pending_approvals ? "approval" : "idle",
            activity_label: row.pending_approvals ? "approval" : "idle" })
          emit({ event: "message", data: { account_id: acct, session_id: sid, message: final } })
          emit({ event: "idle", data: { account_id: acct, session_id: sid, replied: true } })
          emitStatus(acct)
        }, delay * 3 + step * (words.length + 1))
        return { sent: true, baseline: replySeq - 2 }
      }
      case "new_chat": {
        const s: Session = { session_id: `s-${++seq}`, title: params.title || "New chat", is_thread: true, pinned: false, archived: false, updated_at_ms: Date.now(), unread: 0 }
        data().sessions.splice(1, 0, s)
        data().messages[s.session_id!] = []
        return { chat: { session_id: s.session_id, title: s.title } }
      }
      case "session_op": {
        const s = data().sessions.find((x) => x.session_id === params.session_id)
        if (!s) throw { kind: "not_found", message: "session not found", status: 404 }
        if (params.op === "rename") s.title = params.title
        if (params.op === "pin") s.pinned = true
        if (params.op === "unpin") s.pinned = false
        if (params.op === "delete" || params.op === "archive") data().sessions.splice(data().sessions.indexOf(s), 1)
        return { ok: true }
      }
      case "feed":
        return { units: [{ id: "u1", title: "Your morning edition", date: "2026-11-08", edition: "morning", summary: "Rain after 3pm. Bring the good umbrella." }] }
      case "feed_react":
        return { ok: true }
      case "goals":
        return { goals: [{ id: "g1", title: "Run a half marathon", status: "in_progress", subtitle: "12 of 16 weeks done" }] }
      case "goal":
        return { goal: { title: "Run a half marathon", status: "active", momentum_status: "on_track", description: "Training plan" }, updates: [{ title: "Ran a 10k", effective_at: "2026-11-01T09:00:00Z" }] }
      case "ideas":
        return { ideas: [{ id: "i1", title: "Plan a picnic", section: "This weekend", summary: "Sunny Saturday" }] }
      case "idea":
        return { card: { title: "Plan a picnic", summary: "Find a park and pack food.", primaryLabel: "This weekend", content: { buildSummary: "Checks the weather first." } } }
      case "idea_exec":
        return { ok: true }
      case "tasks":
        return { tasks: [{ id: "t1", title: "Water the plants", enabled: true, schedule: "every 3 days", next_run: "2026-11-09 09:00" }] }
      case "task_runs":
        return { runs: [{ run_id: "r1", job_id: "t1", status: "completed", scheduled: "2026-11-06 09:00", summary: "Reminded you" }] }
      case "email":
        if (opts.mailOff) throw { kind: "gateway", status: 403, code: "email_not_enabled", message: "Muse mail is not enabled for this account" }
        return { mailbox: { address: "muse@example.com" }, threads: [{ id: "th1", subject: "Your flight to Lisbon", messages: 2, last_from: "TAP", last_date: "2026-11-07 18:20", preview: "Check-in opens tomorrow" }] }
      case "email_thread":
        return { messages: [{ id: "em1", from: "TAP <no-reply@flytap.example>", subject: "Your flight to Lisbon", date: "2026-11-07 18:20", text: "Check-in opens tomorrow." }] }
      case "files":
        return { files: (data().messages[key()] ?? []).flatMap((m) => m.files.map((f) => ({ ...f, seq: m.seq, message_id: m.id }))) }
      case "dictation_start": {
        const recording_id = params.recording_id
        if (opts.dictationFails) {
          emit({ event: "dictation", data: { recording_id, state: "error", kind: "dictation", message: "No microphone recorder found. Install arecord (alsa-utils) or ffmpeg." } })
          return { starting: true }
        }
        if (recordingId) throw { kind: "bad_request", message: "dictation is already recording" }
        recordingId = recording_id
        emit({ event: "dictation", data: { recording_id, state: "recording" } })
        setTimeout(() => {
          if (recordingId === recording_id) emit({ event: "dictation", data: { recording_id, state: "partial", text: "Streaming words" } })
        }, delay * 2)
        return { starting: true }
      }
      case "dictation_stop": {
        const recording_id = params.recording_id
        if (params.cancel) {
          if (recordingId === recording_id) recordingId = null
          return { stopping: false }
        }
        if (recordingId !== recording_id) throw { kind: "bad_request", message: "dictation is not recording" }
        recordingId = null
        setTimeout(() => emit({ event: "dictation", data: { recording_id, state: "done", text: "Hello from dictation." } }), delay)
        return { stopping: true }
      }

      case "orchestrate_board": {
        if (opts.orchFails) throw { kind: "bad_request", message: "unknown method orchestrate_board" }
        return { board: boardCopy(), accounts }
      }
      case "orchestrate_chat": {
        if (opts.orchFails) throw { kind: "bad_request", message: "unknown method orchestrate_chat" }
        return { board: boardCopy(), accounts, chat: orchChatCopy() }
      }
      case "orchestrate_chat_send": {
        if (opts.orchFails) throw { kind: "bad_request", message: "unknown method orchestrate_chat_send" }
        if (!board.orchestrator_account)
          throw { kind: "bad_request", message: "no orchestrator account set" }
        const text = String(params.text ?? "")
        const baseline = orchSeq
        orchChat.messages.push({ seq: ++orchSeq, role: "user", text, at_ms: Date.now(), final: true })
        const propose = text.match(/^Propose a goal:\s*(.+)$/s)
        let reply: string
        if (propose) {
          const fast = text.includes("[--fast")
          const worker = text.match(/\[worker: @\S+ .*\(account_id: (\S+)\)\]/)?.[1] ?? "work"
          const desc = propose[1].split("\n")[0]!.trim()
          const title = desc.length > 48 ? `${desc.slice(0, 47)}…` : desc
          orchChat.questions = fast ? null : [
            { id: "q1", question: `Chốt phạm vi cho “${title}”?`,
              options: [{ label: "Làm bản nhỏ trước", recommended: true }, { label: "Làm đầy đủ ngay" }] },
          ]
          orchChat.proposal = {
            hash: `prop-${++orchPropSeq}`,
            goal: { title, objective: desc, done_criteria: "Done and reported back with evidence" },
            tasks: [{ account_id: worker, title: `Start: ${title}`,
              initial_message: `Please start on this goal: ${desc}` }],
            spec: {
              objective: desc,
              scope_in: [title], scope_out: ["Ngoài phạm vi đã chốt"],
              acceptance_criteria: ["Done and reported back with evidence"],
              constraints: [], assumptions: fast
                ? [{ text: "Fast mode: tự điền assumptions", source: "fast_mode" }] : [],
              open_questions: [], status: fast ? "ready" : "draft", fast,
            },
          }
          reply = fast
            ? `⚡ Fast mode — proposed goal “${title}” for @${worker}, no questions. Duyệt spec bên dưới nhé.`
            : `Here is a proposed goal for “${title}” — chốt câu hỏi rồi Duyệt spec bên dưới.`
        } else {
          reply = `Got it — noted “${text}”. I will keep the workers moving and report back here.`
          orchChat.activity.push({ ts_ms: Date.now(), text: "Sent to worker Work: follow-up instruction" })
        }
        orchChat.messages.push({ seq: ++orchSeq, role: "assistant", text: reply, at_ms: Date.now(), final: true })
        return { ok: true, baseline, session_id: orchChat.session_id,
          account_id: orchChat.account_id, board: boardCopy() }
      }
      case "orchestrate_detail": {
        if (opts.orchFails) throw { kind: "bad_request", message: "unknown method orchestrate_detail" }
        const { kind, id } = params
        const audit = [
          { ts_ms: now - 40 * min, text: "Created by the orchestrator" },
          { ts_ms: now - 10 * min, text: "Nudged the worker to keep going" },
          { ts_ms: now - 2 * min, text: "Worker reported progress" },
        ]
        const sessionsOf = (accountId: string) =>
          (byAccount[accountId]?.sessions ?? [])
            .filter((s) => s.session_id)
            .map((s) => ({ session_id: s.session_id, title: s.title }))
        if (kind === "goal") {
          const goal = board.goals.find((g: any) => g.id === id)
          if (!goal) throw { kind: "not_found", message: `unknown goal ${id}` }
          return { board: boardCopy(), accounts, detail: {
            kind, goal: JSON.parse(JSON.stringify(goal)), task: null, account: null,
            tasks: JSON.parse(JSON.stringify(board.tasks.filter((t: any) => t.goal_id === id))),
            audit, latest_reply: null,
            sessions: sessionsOf("work"),
          } }
        }
        if (kind === "task") {
          const task = board.tasks.find((t: any) => t.id === id)
          if (!task) throw { kind: "not_found", message: `unknown task ${id}` }
          return { board: boardCopy(), accounts, detail: {
            kind, goal: null, task: JSON.parse(JSON.stringify(task)), account: null,
            tasks: [], audit,
            latest_reply: { text: "Draft is about 80% done — highlights and upgrade notes are in, links check next.",
              at_ms: now - 3 * min, seq: 777 },
            sessions: sessionsOf(task.account_id ?? "personal"),
          } }
        }
        const account = accounts.find((a) => a.id === id)
        if (!account) throw { kind: "not_found", message: `unknown account ${id}` }
        return { board: boardCopy(), accounts, detail: {
          kind, goal: null, task: null, account: { ...account },
          tasks: JSON.parse(JSON.stringify(board.tasks.filter((t: any) => t.account_id === id))),
          audit, latest_reply: null, sessions: sessionsOf(id),
        } }
      }
      case "orchestrate_action": {
        const goal = board.goals.find((g: any) => g.id === params.goal_id)
        const task = board.tasks.find((t: any) => t.id === params.task_id)
        const item = board.inbox.find((i: any) => i.id === params.inbox_id)
        switch (params.action) {
          case "pause_goal": if (goal) { goal.status = "paused"; goal.updated_at = Date.now() } break
          case "resume_goal": if (goal) { goal.status = "pursuing"; goal.updated_at = Date.now() } break
          case "pause_all": board.paused = true; break
          case "resume_all": board.paused = false; break
          case "resolve_inbox": if (item) item.resolved_at = Date.now(); break
          case "nudge_task":
            if (task) { task.nudge_count = (task.nudge_count ?? 0) + 1; task.last_nudge_at = Date.now()
              if (task.status === "open" || task.status === "blocked") task.status = "working" }
            break
          case "close_task":
            if (task) { task.status = "done"; task.evidence = params.evidence ?? "Closed by you"; task.closed_at = Date.now() }
            break
          case "set_orchestrator": {
            board.orchestrator_account = params.account_id
            board.orchestrator_session_id = "s-orch"
            orchChat.account_id = params.account_id
            orchChat.session_id = "s-orch"
            if (!orchChat.messages.length)
              orchChat.messages.push({ seq: ++orchSeq, role: "assistant",
                text: "I am your orchestrator now. Tell me an outcome — /goal … — and I will propose a plan.",
                at_ms: Date.now(), final: true })
            break
          }
          case "create_goal_proposal": {
            const proposal = params.proposal
            const goalId = `og-new-${++orchGoalSeq}`
            board.goals.push({ id: goalId, title: proposal.goal.title,
              objective: proposal.goal.objective, done_criteria: proposal.goal.done_criteria,
              status: "pursuing",
              budget: { max_nudges: 12, max_rounds: 6, max_minutes: 240, quota_percent: 80 },
              usage: { nudges: 0, rounds: 0, started_at: Date.now() },
              orchestrator_account: board.orchestrator_account,
              created_at: Date.now(), updated_at: Date.now(), closed_at: null, close_reason: null })
            for (const t of proposal.tasks)
              board.tasks.push({ id: `ot-new-${++orchTaskSeq}`, goal_id: goalId,
                account_id: t.account_id, session_id: null, title: t.title, status: "open",
                evidence: null, note: t.initial_message ?? null, nudge_count: 0,
                last_nudge_at: null, last_activity_at: null, last_seen_seq: null,
                created_at: Date.now(), updated_at: Date.now(), closed_at: null })
            orchChat.proposal = null
            orchChat.activity.push({ ts_ms: Date.now(), text: `Goal created: ${proposal.goal.title}` })
            break
          }
          case "dismiss_proposal":
            if (orchChat.proposal?.hash === params.hash) orchChat.proposal = null
            break
          case "add_task":
            board.tasks.push({ id: `ot-new-${++orchTaskSeq}`, goal_id: params.goal_id,
              account_id: params.account_id, session_id: params.session_id ?? null,
              title: params.title, status: "open", evidence: null,
              note: params.initial_message ?? null, nudge_count: 0, last_nudge_at: null,
              last_activity_at: null, last_seen_seq: null,
              created_at: Date.now(), updated_at: Date.now(), closed_at: null })
            break
          case "update_goal_budget":
            if (goal) { goal.budget = { ...(goal.budget ?? {}), ...params.budget }; goal.updated_at = Date.now() }
            break
          case "close_goal":
            if (goal) { goal.status = params.status ?? "achieved"
              goal.close_reason = params.reason ?? null; goal.closed_at = Date.now() }
            break
          case "add_goal":
            board.goals.push({ id: `og-new-${++orchGoalSeq}`, title: params.title,
              objective: params.objective ?? null, done_criteria: params.done_criteria ?? null,
              status: "pursuing",
              budget: { max_nudges: 12, max_rounds: 6, max_minutes: 240, quota_percent: 80 },
              usage: { nudges: 0, rounds: 0, started_at: Date.now() },
              orchestrator_account: board.orchestrator_account,
              created_at: Date.now(), updated_at: Date.now(), closed_at: null, close_reason: null })
            break
          case "set_alias": {
            const alias = String(params.alias ?? "").replace(/^@/, "").toLowerCase()
            if (!/^[a-z][a-z0-9_-]{0,15}$/.test(alias) || /^n\d+$/.test(alias))
              throw { kind: "bad_request", message: `alias '@${alias}' is reserved or invalid` }
            if (params.kind === "account" || params.account_id) {
              const row = accounts.find((a) => a.id === params.account_id)
              if (row) row.alias = alias
              if (params.account_id) board.account_aliases[params.account_id] = alias
            } else if (params.kind === "goal" || params.goal_id) {
              if (goal) goal.alias = alias
            } else if (params.kind === "task" || params.task_id) {
              if (task) task.alias = alias
            }
            orchChat.activity.push({ ts_ms: Date.now(), text: `Alias set to @${alias}` })
            break
          }
          case "reply_inbox": {
            if (item) {
              item.resolved_at = Date.now()
              item.reply = params.text
              orchChat.activity.push({ ts_ms: Date.now(),
                text: `Replied @${params.code ?? item.code ?? ""}: ${params.text}` })
              orchChat.messages.push({ seq: ++orchSeq, role: "assistant",
                text: `Đã chuyển trả lời của bạn tới @${item.account_id ?? "worker"} cho @${params.code ?? item.code ?? ""}.`,
                at_ms: Date.now(), final: true })
            }
            break
          }
          case "answer_questions": {
            orchChat.questions = null
            if (goal) goal.questions = null
            orchChat.activity.push({ ts_ms: Date.now(), text: "Questions answered" })
            orchChat.messages.push({ seq: ++orchSeq, role: "assistant",
              text: "Cảm ơn — đã chốt theo câu trả lời của bạn. Duyệt spec để bắt đầu nhé.",
              at_ms: Date.now(), final: true })
            break
          }
          case "approve_spec": {
            if (goal) {
              goal.status = "pursuing"
              if (goal.spec) goal.spec.status = "approved"
              goal.questions = null
            }
            orchChat.activity.push({ ts_ms: Date.now(), text: "Spec approved" })
            break
          }
          case "edit_spec":
            orchChat.activity.push({ ts_ms: Date.now(), text: "Spec edit requested" })
            break
          case "cancel_spec": {
            if (goal) { goal.status = "unmet"; goal.close_reason = "spec cancelled" }
            if (orchChat.proposal?.hash === params.hash) orchChat.proposal = null
            orchChat.activity.push({ ts_ms: Date.now(), text: "Spec cancelled" })
            break
          }
          default: throw { kind: "bad_request", message: `unknown action ${params.action}` }
        }
        return { ok: true, board: boardCopy() }
      }
      case "approvals":
        return { pending: approvals() }
      case "approval_decide": {
        const rows = approvals()
        const i = rows.findIndex((a) => a.id === params.id)
        if (i >= 0) rows.splice(i, 1)
        syncApprovalRow(acct)
        emitApprovals(acct)
        return { ok: true }
      }
      case "voice_call_start":
        if (opts.voiceCallFails) throw { kind: opts.voiceCallFails === "auth" ? "auth" : "gateway", message: "No microphone recorder found. Install arecord (alsa-utils) or ffmpeg." }
        if (calling) throw { kind: "bad_request", message: "a call is already in progress" }
        const started = params.attempt_id
        calling = started
        setTimeout(() => emit({ event: "voice_call", data: { attempt_id: started, state: "active" } }), delay)
        return null
      case "voice_call_stop":
        if (!calling || opts.voiceStopStale || params.attempt_id !== calling) throw { kind: "bad_request", message: "no call is in progress" }
        const ended = calling
        calling = null
        setTimeout(() => emit({ event: "voice_call", data: { attempt_id: ended, state: "ended", reason: "hung up" } }), delay)
        return { stopping: true }
      case "export_chat": {
        if (opts.exportFails) throw { kind: "gateway", message: opts.exportFails }
        // Contract: absent session_id = the account's open chat; the
        // orchestrator composer passes its pinned session explicitly.
        const sessionId = params.session_id !== undefined ? params.session_id : active
        const orch = sessionId != null && sessionId === board.orchestrator_session_id
        const list: any[] = orch ? orchChat.messages
          : data().messages[sessionId ?? "main"] ?? []
        const title = orch ? "orchestrator-chat"
          : data().sessions.find((s) => (s.session_id ?? null) === (sessionId ?? null))?.title
            ?? "main chat"
        const slug = title.toLowerCase().replace(/[^a-z0-9]+/g, "-").replace(/^-|-$/g, "")
        const format = params.format ?? "md"
        const name = String(params.name ?? slug ?? "chat-export")
          .replace(/\.(md|json|html)$/i, "") || "chat-export"
        const dir = "/home/you/Downloads/muse/exports"
        const attachments = list.reduce((n, m) => n + (m.files?.length ?? 0), 0)
        const bytes = list.reduce((n, m) => n + String(m.text ?? "").length + 64, 128)
        return { path: `${dir}/${name}.${format}`, dir, format,
          messages: list.length, attachments, bytes }
      }
      case "download":
        return { rows: [{ path: params.path, file: `/tmp/${params.path.split("/").pop()}`, bytes: 10 }] }
      case "image_preview":
        // 1x1 transparent PNG
        return { data: "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8Xw8AAwMCAO+ip1sAAAAASUVORK5CYII=", mime: "image/png", bytes: 68 }
      case "status":
        return { vm_id: "vm-test", sessions: data().sessions.length, unread: { total: 2 }, identity: {} }
      case "ping":
        return { pong: true, version: "0.0.0-test", bridge_path: "/fake/bridge.py" }
      case "shutdown":
        return {}
    }
    throw { kind: "bad_request", message: `unknown method ${method}` }
  }

  return {
    sent,
    emitEvent: (event, data) => emit({ event, data }),
    setApprovals(rows: any[], id = "personal") {
      const list = approvalsByAccount[id] ?? (approvalsByAccount[id] = [])
      list.splice(0, list.length, ...rows)
      syncApprovalRow(id)
      emitApprovals(id)
    },
    send(line) {
      const req = JSON.parse(line)
      sent.push(req)
      const extra = opts.methodDelayMs?.[req.method] ?? 0
      // A slow method still does its work promptly; only the response
      // queues. That is the real bridge failure mode behind
      // "account_add took longer than 30 s" for a created account.
      let outcome: any
      if (extra > 0) {
        try { outcome = { id: req.id, result: handle(req.method, req.params ?? {}) } }
        catch (e: any) { outcome = { id: req.id, error: { kind: e.kind ?? "internal", message: e.message ?? String(e), status: e.status, code: e.code } } }
      }
      setTimeout(() => {
        if (outcome) return emit(outcome)
        try {
          emit({ id: req.id, result: handle(req.method, req.params ?? {}) })
        } catch (e: any) {
          emit({ id: req.id, error: { kind: e.kind ?? "internal", message: e.message ?? String(e), status: e.status, code: e.code } })
        }
      }, delay + extra)
    },
    onLine(cb) {
      lineCbs.push(cb)
    },
    onClose(cb) {
      closeCbs.push(cb)
    },
    close() {
      closeCbs.forEach((cb) => cb(0))
    },
  }
}

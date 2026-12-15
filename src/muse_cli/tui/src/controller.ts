import { ATTACH_MAX_COUNT, attachmentFromBytes, imagePathFromPaste, mimeFromName, type Attachment } from "./attach"
import {
  accountAutoApprove, approvalAutoApproveReason, autoApproveStatusSummary,
  autoApproveStatusText, autoApprovedToastText, globalAutoApprovePolicy,
  isAutoApprovedLog, type AutoApprovePolicy,
} from "./auto-approve"
import { Bridge, BridgeError } from "./bridge"
import { readClipboardImage } from "./clipboard"
import { exportDir, exportDoneText, parseExportArg } from "./export-chat"
import {
  accountUsageError, accountUsagePercent, hasUsageError, safeDiagnostics,
  safeUsageText, sortTasks, usageDetail,
} from "./format"
import {
  accountAlias, accountLoginProfile, loginProfileView, mentionCandidates, parseAliasArg, parseGoalArg,
  parseNeedsReply, type Mention,
} from "./mentions"
import type { Account, AccountActivity, Approval, ApprovalOption, Chat, ChromeSyncSummary, Events, LoginProfile, Message, Methods, OrchActionParams, OrchChat, OrchSpec, Task, TaskRun } from "./protocol"
import { Store, VIEWS, mergeMessages, type AccountNotice, type DetailBody, type LoginPickerState, type OrchLocalLine, type Overlay, type Pending, type Quote, type State, type Toast, type View } from "./store"

const HISTORY = 60

export function approvalExpired(a: Approval, now = Date.now()) {
  return a.expires_at_ms !== null && a.expires_at_ms > 0 && a.expires_at_ms <= now
}

export function sameApprovalOption(a: ApprovalOption, b: ApprovalOption) {
  return a.kind === b.kind && (a.scope ?? null) === (b.scope ?? null)
}

function sameApproval(a: Approval, b: Approval) {
  return a.id === b.id && a.revision === b.revision && a.session_id === b.session_id &&
    a.auto_approve_reason === b.auto_approve_reason &&
    a.auto_approve_blocked_reason === b.auto_approve_blocked_reason &&
    a.auto_approve_policy === b.auto_approve_policy &&
    a.title === b.title && a.action === b.action && a.summary === b.summary && a.expires_at_ms === b.expires_at_ms &&
    a.details.length === b.details.length &&
    a.details.every((d, i) => d.label === b.details[i]?.label && d.value === b.details[i]?.value) &&
    a.options.length === b.options.length &&
    a.options.every((o, i) => sameApprovalOption(o, b.options[i]!) && o.label === b.options[i]!.label)
}

/** Count of one summary field, whether the bridge sent entries or a number. */
export function chromeSyncCount(field: ChromeSyncSummary[keyof ChromeSyncSummary] | undefined): number {
  if (Array.isArray(field)) return field.length
  return typeof field === "number" && field > 0 ? field : 0
}

function chromeSyncLabels(field: ChromeSyncSummary[keyof ChromeSyncSummary] | undefined): string[] {
  if (!Array.isArray(field)) return []
  return field.map((e) => e?.label || e?.identity_name || e?.id || "").filter(Boolean)
}

/** "Imported 2 (Research, ACC 2), updated 1 (www)" — Chrome-scan toast. */
export function chromeSyncText(sum: ChromeSyncSummary): string {
  const imported = chromeSyncCount(sum.imported)
  const updated = chromeSyncCount(sum.updated)
  const parts = []
  if (imported) {
    const labels = chromeSyncLabels(sum.imported)
    parts.push(`Imported ${imported}${labels.length ? ` (${labels.join(", ")})` : ""}`)
  }
  if (updated) {
    const labels = chromeSyncLabels(sum.updated)
    parts.push(`updated ${updated}${labels.length ? ` (${labels.join(", ")})` : ""}`)
  }
  if (!parts.length) return "No new muse.ai logins found in Chrome profiles"
  return `${parts.join(", ")} account${imported + updated === 1 ? "" : "s"} from Chrome`
}

/** Text as the server echo may return it: upload/widget placeholders
 *  stripped, markdown decoration and whitespace normalized away. */
function normalizeEchoText(text: string): string {
  return text
    .replace(/[ \t]*\[\[?hatch_widget:[^\]\s]+\]\]?/g, " ")
    .replace(/[ \t]*\[(?:image|video|audio|file|document):[^\]\s]+ [^\]]+\]/g, " ")
    .replace(/!\[([^\]]*)\]\([^)]*\)/g, "$1")
    .replace(/\[([^\]]+)\]\([^)]*\)/g, "$1")
    .replace(/^\s*>\s?/gm, "")
    .replace(/[*_~`#]/g, "")
    .replace(/\s+/g, " ")
    .trim()
    .toLowerCase()
}

function echoScore(p: Pending, m: Message): number {
  if (m.role !== "user") return -1
  // An echo must land after everything known when the send started;
  // otherwise an old identical message would retire a fresh bubble.
  if (p.after_seq != null && m.seq <= p.after_seq) return -1
  if (p.baseline != null && m.seq <= p.baseline) return -1
  const replyKnown = !!(p.reply_to && m.reply_to)
  if (replyKnown && p.reply_to !== m.reply_to) return -1
  // A failed bubble only retires on a strict echo: it may genuinely
  // never have landed, and a similar message must not hide the retry.
  if (p.failed && (p.reply_to || null) !== (m.reply_to || null)) return -1
  const wantFiles = p.attachments?.length ?? 0
  const gotFiles = m.files?.length ?? 0
  if (wantFiles && !gotFiles && !p.sent) return -1
  if (!wantFiles && gotFiles && !p.sent) return -1

  const want = normalizeEchoText(p.text)
  const got = normalizeEchoText(m.text)
  let score = -1
  if (!want && wantFiles && gotFiles) score = 90
  else if (want && want === got) score = 100
  else if (want && got && Math.min(want.length, got.length) >= 8 &&
           (want.includes(got) || got.includes(want))) score = 80
  else if (p.sent && p.baseline != null) {
    // The bridge confirmed this send and the echo is past its
    // baseline; server-side rewriting/truncation must not strand the
    // bubble. Guard only against echoes from well before the send.
    if (!m.at_ms || m.at_ms >= p.at_ms - 5 * 60_000) score = 40
  }
  if (score < 0) return -1
  if (replyKnown) score += 10
  if (wantFiles && wantFiles === gotFiles) score += 10
  return score
}

/** Drop pending bubbles whose server echo is in `messages`. Each echo
 *  retires at most one bubble, best score first, oldest on ties, so
 *  several sends in flight reconcile in order. */
export function reconcilePending(pending: Pending[], messages: Message[],
                                 accountId?: string, sessionId?: string | null,
                                 history = false): Pending[] {
  return reconcilePendingDetailed(pending, messages, accountId, sessionId, history).pending
}

function reconcilePendingDetailed(pending: Pending[], messages: Message[],
                                  accountId?: string, sessionId?: string | null,
                                  history = false): { pending: Pending[]; matchedSeqs: number[] } {
  let out = pending
  const matchedSeqs: number[] = []
  const echoes = messages.filter((m) => m.role === "user").sort((a, b) => a.seq - b.seq)
  for (const m of echoes) {
    let best = -1, bestScore = -1
    out.forEach((p, i) => {
      if (accountId != null && p.account_id != null && p.account_id !== accountId) return
      if (sessionId !== undefined && p.session_id !== undefined &&
          (p.session_id ?? null) !== (sessionId ?? null)) return
      // History can contain an old identical message; without a seq
      // watermark there is no safe way to tell it from the echo.
      if (history && !p.after_seq && p.baseline == null) return
      const score = echoScore(p, m)
      if (score > bestScore) { best = i; bestScore = score }
    })
    if (best >= 0) {
      out = out.filter((_, i) => i !== best)
      matchedSeqs.push(m.seq)
    }
  }
  return { pending: out, matchedSeqs }
}

/** Retry delay after the nth consecutive quota failure with the
 *  same signature (code/status/stage): 30 s once, then a same-code
 *  repeat backs off hard (2m, 4m, 8m, capped 15m) instead of
 *  re-hammering a route/hash that will keep failing the same way.
 *  A different signature restarts at 30 s; Ctrl+U always forces. */
export function usageBackoffMs(streak: number): number {
  if (streak <= 1) return 30_000
  return Math.min(120_000 * 2 ** (streak - 2), 900_000)
}

export class Controller {
  private toastId = 1
  private unsubs: (() => void)[] = []
  private recordingId: string | null = null
  private dictationTimer?: ReturnType<typeof setTimeout>
  private voiceAttempt: string | null = null
  /** Per-account UI state, swapped in/out on switch; backends stay live. */
  private snapshots = new Map<string, Partial<State>>()
  private generation = 0
  private usageTimer?: ReturnType<typeof setInterval>
  private usagePending = new Set<string>()
  /** Last account_usage attempt per account + pending post-turn
   *  refresh timers, so send/reply triggers cannot hammer usage. */
  private usageAttemptAt = new Map<string, number>()
  private usageRefreshTimers = new Map<string, ReturnType<typeof setTimeout>>()
  /** When each pending usage timer fires, so a later schedule never
   *  replaces (and loses) an earlier retry. */
  private usageRefreshDue = new Map<string, number>()
  private usageFailures = new Map<string, number>()
  /** Signature (code|status|stage|reason) of each account's current
   *  failure streak, and when its backoff ends: a repeat of the same
   *  failure logs less and retries later; regular refreshes inside
   *  the backoff window are skipped, Ctrl+U bypasses it. */
  private usageFailureKey = new Map<string, string>()
  private usageBackoffUntil = new Map<string, number>()
  /** In-flight account_usage per account, plus a queued force
   *  retry: Ctrl+U during a regular refresh must not lose its
   *  force_rediscover — it runs right after the pending one. */
  private usageInFlight = new Map<string, Promise<void>>()
  private usageForceQueued = new Map<string, Promise<void>>()
  /** Minimum gap between account_usage attempts per account. Tests shrink it. */
  usageMinIntervalMs = 20_000
  /** account_usage deadline: the bridge's own total budget for the
   *  call is ~50 s, so a shorter client timeout abandoned requests
   *  the bridge was about to answer and left quota loading. */
  usageTimeoutMs = 50_000
  private syncPromise: Promise<{ sum: ChromeSyncSummary | null; error?: string }> | null = null
  /** Echoes that already retired a bubble; history reloads must not
   *  spend the same echo on a later pending send. */
  private matchedEchoes = new Set<string>()
  private autoSynced = false
  /** Account management can queue behind slow gateway work in the bridge;
   *  30 s was short enough to toast "account_add took longer than 30 s"
   *  while the bridge was still creating the account. Tests shrink this. */
  accountTimeoutMs = 120_000
  /** export_chat deadline: a chat with thousands of messages (plus
   *  attachments to fetch) legitimately takes minutes; the default
   *  120 s would false-error while the bridge is still writing the
   *  file. Tests shrink this. */
  exportTimeoutMs = 600_000
  /** Chats with an export already in flight (account:session keys),
   *  so a second /export cannot race the same file. */
  private exporting = new Set<string>()
  /** In-flight export progress toast per account, so the bridge's
   *  "Exporting… N messages so far" log lines fold into it instead
   *  of stacking duplicate toasts. */
  private exportToasts = new Map<string, number>()
  onQuit: () => void = () => {}
  /** Approval keys decided this run (auto or manual) with when, so a
   *  stale pending list cannot resurrect the card. Mirrored into the
   *  store for needs-you inbox filtering. */
  private decidedAt = new Map<string, number>()
  /** In-flight approvals refresh, shared by F2 / needs-you / auto-open. */
  private approvalsRefresh: Promise<boolean> | null = null
  /** Coalesced auto-approved toast: bursts update one toast with a count. */
  private autoToast: { id: number; count: number; at: number; accountId: string } | null = null
  private toastTimers = new Map<number, ReturnType<typeof setTimeout>>()
  /** Last auto-approved log line toasted without a structured event. */
  private lastAutoLog = { text: "", at: 0 }

  /** Every request is scoped to the focused account unless told otherwise. */
  request<M extends keyof Methods>(method: M, params?: Methods[M][0], timeoutMs?: number): Promise<Methods[M][1]> {
    const scoped = { ...(this.s.activeAccountId ? { account_id: this.s.activeAccountId } : {}), ...(params as object ?? {}) }
    return this.bridge.request(method, scoped as Methods[M][0], timeoutMs)
  }

  accountLabel(id?: string | null): string {
    return this.s.accounts.find((a) => a.id === id)?.label ?? id ?? "account"
  }

  private isFocused(accountId?: string | null): boolean {
    return !accountId || accountId === this.s.activeAccountId
  }

  private patchAccount(id: string, patch: Partial<Account>) {
    this.store.set((s) => ({
      accounts: s.accounts.map((a) => (a.id === id ? { ...a, ...patch } : a)),
    }))
  }

  /** Learn the global auto-approve default from any payload that
   *  carries one (accounts/connect/board responses, account rows,
   *  events). Absent field keeps the last known value. */
  noteAutoApproveGlobal(source: unknown) {
    const policy = globalAutoApprovePolicy(source) ??
      (Array.isArray(source)
        ? source.map((a) => globalAutoApprovePolicy(a)).find(Boolean)
        : undefined)
    if (policy && policy !== this.s.autoApproveGlobal)
      this.store.set({ autoApproveGlobal: policy })
    return policy
  }

  private setAccounts(accounts: Account[] | undefined, activeId?: string, source?: unknown) {
    // Row defaults first, payload top-level last: it is the fresher word.
    this.noteAutoApproveGlobal(accounts)
    this.noteAutoApproveGlobal(source)
    if (!accounts?.length) return
    this.store.set((s) => ({
      accounts: accounts.map((a) => {
        const old = s.accounts.find((x) => x.id === a.id)
        const merged: Account = { ...old, ...a, active: a.id === (activeId ?? s.activeAccountId) }
        // Quota diagnostics may ride on the account row under the
        // account_usage names (error_stage/error_reason/diagnostics):
        // mirror them into usage_error_* so every reader sees one
        // shape. Omitted fields keep the last account_usage word
        // via the merge above; an explicit usage_error_* wins.
        if (a.error_stage !== undefined && a.usage_error_stage === undefined)
          merged.usage_error_stage = a.error_stage
        if (a.error_reason !== undefined && a.usage_error_reason === undefined)
          merged.usage_error_reason = a.error_reason
        if (a.diagnostics !== undefined && a.usage_error_diagnostics === undefined)
          merged.usage_error_diagnostics = a.diagnostics
        // A row snapshot computed before the last account_status event
        // must not turn the spinner back off (or on): status_seq only
        // rises, so an older row keeps the event's status fields.
        if (old && a.status_seq !== undefined && old.status_seq !== undefined &&
            a.status_seq < old.status_seq) {
          Object.assign(merged, {
            connection: old.connection, working: old.working,
            thinking: old.thinking, working_since: old.working_since,
            activity: old.activity, activity_label: old.activity_label,
            approvals: old.approvals, pending_approvals: old.pending_approvals,
            unread: old.unread, last_activity_at: old.last_activity_at,
            status_seq: old.status_seq,
          })
        }
        // Keep the two approval counts in step whichever one arrived.
        const pending = a.pending_approvals ?? a.approvals
        if (pending !== undefined) merged.approvals = merged.pending_approvals = pending
        // A row that stopped working must not keep a stale start time
        // from the merge; a working row without one starts counting now
        // (or keeps the start we already knew).
        if (merged.working === false ||
            (merged.activity && ["idle", "offline", "auth", "connecting"].includes(merged.activity))) {
          if (a.working_since === undefined) merged.working_since = null
        } else if (merged.working && !merged.working_since) {
          merged.working_since = old?.working_since ?? Date.now()
        }
        if (a.activity && a.activity !== old?.activity && a.activity_label === undefined) {
          merged.activity_label = a.activity
        }
        return merged
      }),
      ...(activeId ? { activeAccountId: activeId } : {}),
    }))
  }

  private accountRow(id: string): Account | undefined {
    return this.s.accounts.find((a) => a.id === id)
  }

  /** Mark an account mid-turn without resetting when the work began:
   *  draft/thinking events repeat for one turn, and the sidebar counts
   *  from the first sign of it. Tool/browser/approval flavour and a
   *  custom bridge label survive a plain draft. */
  private markWorking(id: string, opts: { since?: number; at?: number; activity?: AccountActivity; label?: string } = {}) {
    const row = this.accountRow(id)
    if (!row) return
    const at = opts.at ?? Date.now()
    const pending = row.pending_approvals ?? row.approvals ?? 0
    const keep = row.activity === "tool" || row.activity === "browser" || row.activity === "approval"
      ? row.activity : undefined
    const activity = pending > 0 ? "approval" : opts.activity ?? keep ?? "working"
    const known = row.working || row.thinking ? row.working_since : null
    const since = known && opts.since ? Math.min(known, opts.since) : known ?? opts.since ?? at
    this.patchAccount(id, {
      thinking: true, working: true, working_since: since,
      last_activity_at: Math.max(row.last_activity_at ?? 0, at),
      activity,
      activity_label: opts.label ?? (activity === row.activity ? row.activity_label : activity),
    })
  }

  /** Work finished: clear the clock. A pending approval or a dead
   *  connection still outranks plain idle in what the row shows. */
  private markIdle(id: string, at = Date.now()) {
    const row = this.accountRow(id)
    if (!row) return
    const pending = row.pending_approvals ?? row.approvals ?? 0
    const activity: AccountActivity = row.connection === "auth_needed" ? "auth"
      : row.connection === "offline" ? "offline"
      : row.connection === "connecting" ? "connecting"
      : pending > 0 ? "approval"
      : row.has_cookies === false ? "auth" : "idle"
    this.patchAccount(id, {
      thinking: false, working: false, working_since: null,
      last_activity_at: Math.max(row.last_activity_at ?? 0, at),
      activity, activity_label: activity,
    })
  }

  /** Approval count changed. Arriving approvals flip the row to
   *  "⚠ approval" but keep the working clock (the turn is blocked, not
   *  done); clearing them falls back to working or idle. */
  private patchApprovals(id: string, count: number) {
    const row = this.accountRow(id)
    if (!row) return
    if (count > 0) {
      // A dead connection still outranks the approval in the row, the
      // same priority the bridge reports.
      const activity: AccountActivity = row.connection === "auth_needed" ? "auth"
        : row.connection === "offline" ? "offline"
        : row.connection === "connecting" ? "connecting" : "approval"
      this.patchAccount(id, {
        approvals: count, pending_approvals: count,
        activity, activity_label: activity,
        last_activity_at: Date.now(),
      })
      return
    }
    const activity: AccountActivity = row.connection === "auth_needed" ? "auth"
      : row.connection === "offline" ? "offline"
      : row.connection === "connecting" ? "connecting"
      : row.working || row.thinking
        ? (row.activity === "tool" || row.activity === "browser" ? row.activity : "working")
        : row.has_cookies === false ? "auth" : "idle"
    this.patchAccount(id, {
      approvals: 0, pending_approvals: 0, activity,
      activity_label: activity === row.activity ? row.activity_label : activity,
      ...(activity === "working" || activity === "tool" || activity === "browser"
        ? {} : { working_since: null }),
    })
  }

  /** The bridge's authoritative status snapshot for one account. Fields
   *  it omits keep their local value; working_since only moves when the
   *  bridge says so, and clears when the work is over. */
  private applyAccountStatus(d: Events["account_status"]) {
    const row = this.accountRow(d.account_id)
    if (!row) return
    if (d.status_seq !== undefined && row.status_seq !== undefined &&
        d.status_seq < row.status_seq) return   // stale snapshot
    const now = Date.now()
    const pending = d.pending_approvals ?? d.approvals ?? row.pending_approvals ?? row.approvals ?? 0
    const connection = d.connection ?? row.connection
    const patch: Partial<Account> = { last_activity_at: d.last_activity_at ?? row.last_activity_at ?? now }
    if (d.status_seq !== undefined) patch.status_seq = d.status_seq
    if (d.connection) {
      patch.connection = d.connection
      if (d.connection === "online") patch.status = "signed_in"
      else if (d.connection === "auth_needed") patch.status = "signed_out"
    }
    if (d.pending_approvals !== undefined || d.approvals !== undefined) {
      patch.approvals = patch.pending_approvals = pending
    }
    if (d.unread !== undefined) patch.unread = d.unread
    const stopped = d.activity === "idle" || d.activity === "offline" ||
      d.activity === "auth" || d.activity === "connecting"
    const working = d.working ?? (stopped ? false
      : d.activity ? true : row.working ?? row.thinking ?? false)
    patch.working = working
    patch.thinking = d.thinking ?? (working ? true : stopped || d.working === false ? false : row.thinking ?? false)
    const activity: AccountActivity = d.activity ??
      (connection === "auth_needed" ? "auth"
        : connection === "offline" ? "offline"
        : connection === "connecting" ? "connecting"
        : pending > 0 ? "approval"
        : working
          ? (row.activity === "tool" || row.activity === "browser" ? row.activity : "working")
          : "idle")
    patch.activity = activity
    patch.activity_label = d.activity_label ?? (activity === row.activity ? row.activity_label : activity)
    patch.working_since = !working && activity !== "approval" ? null
      : d.working_since ?? (row.working || row.thinking ? row.working_since : null) ??
        patch.last_activity_at ?? now
    this.patchAccount(d.account_id, patch)
    if (d.connection && this.isFocused(d.account_id)) {
      this.store.set({ connection: d.connection })
    }
  }

  constructor(
    public bridge: Bridge,
    public store: Store,
  ) {
    this.wire()
  }

  get s(): State {
    return this.store.get()
  }

  private wire() {
    const b = this.bridge
    this.unsubs.push(
      b.on("ready", (d) => this.store.set({
        version: d.version, demo: d.demo,
        ...(d.bridge_path ? { bridgePath: d.bridge_path } : {}),
      })),
      b.on("connection", (d) => {
        if (d.account_id) {
          const row = this.accountRow(d.account_id)
          const pending = row?.pending_approvals ?? row?.approvals ?? 0
          const activity: AccountActivity = d.state === "auth_needed" ? "auth"
            : d.state === "offline" ? "offline"
            : d.state === "connecting" ? "connecting"
            : pending > 0 ? "approval"
            : row?.working || row?.thinking
              ? (row.activity === "tool" || row.activity === "browser" ? row.activity : "working")
              : "idle"
          this.patchAccount(d.account_id, {
            connection: d.state, connection_detail: d.detail ?? null,
            activity,
            activity_label: activity === row?.activity ? row.activity_label : activity,
            // Only online/auth_needed say anything about sign-in; spreading
            // `status: undefined` for connecting/offline would erase it.
            ...(d.state === "online" ? { status: "signed_in" as const }
              : d.state === "auth_needed" ? { status: "signed_out" as const } : {}),
          })
        }
        if (!this.isFocused(d.account_id)) {
          // A just-added account with no cookies yet isn't "expired"; its
          // connect prompt covers it, so don't toast over it.
          const row = this.s.accounts.find((a) => a.id === d.account_id)
          if (this.s.phase === "ready" && d.state === "auth_needed" && row?.has_cookies !== false) {
            this.toast(`${this.accountLabel(d.account_id)}: sign-in expired`, "error")
          }
          return
        }
        const was = this.s.connection
        this.store.set({ connection: d.state, connectionDetail: d.detail ?? "" })
        if (this.s.phase !== "ready") return
        if (d.state === "offline" && was !== "offline") this.toast("Lost the connection. Reconnecting…", "error")
        if (d.state === "online" && was === "offline") this.toast("Back online", "success")
        if (d.state === "auth_needed") this.askConnect()
      }),
      b.on("message", (d) => {
        const accountId = d.account_id ?? this.s.activeAccountId
        // The echo retires its pending bubble wherever the user is
        // looking now; pending is scoped, so this cannot touch a
        // bubble belonging to another account or chat. The focused
        // chat reconciles inside receive(), atomically with the
        // message merge — doing it here too would retire two bubbles
        // for one echo.
        if (d.message.role === "user" && !(this.isFocused(d.account_id) && this.isActive(d.session_id))) {
          this.store.set((s) => ({
            pending: this.reconcileOnce(s.pending, [d.message], accountId, d.session_id ?? null),
          }))
        }
        // Account status follows the message whoever is looking: a user
        // message or a streaming reply means work, a landed final reply
        // means idle again (push/widget cards say nothing either way).
        const at = d.message.at_ms || Date.now()
        if (d.message.role === "user" || (d.message.role === "assistant" && !d.message.final)) {
          this.markWorking(accountId, { since: at, at })
        } else if (d.message.role === "assistant" && d.message.final &&
                   !d.message.push && !d.message.widget) {
          this.markIdle(accountId, at)
          // A finished turn is when quota actually moved.
          this.scheduleUsageRefresh(accountId)
        } else {
          this.patchAccount(accountId, { last_activity_at: at })
        }
        if (!this.isFocused(d.account_id)) {
          const row = this.s.accounts.find((a) => a.id === d.account_id)
          const replyLanded = d.message.role === "assistant" && !d.message.push && !d.message.widget
          // Prefetch into the snapshot so switching to this account
          // renders the reply immediately instead of refetching history.
          this.patchSnapshot(d.account_id!, d.session_id, (snap) => ({
            messages: mergeMessages(snap.messages ?? [], [d.message]),
            ...(replyLanded ? { draft: null, thinkingSince: null, awaiting: false } : {}),
          }))
          if (d.message.role === "assistant" && d.message.final && !d.message.widget) {
            this.patchAccount(d.account_id!, { unread: (row?.unread ?? 0) + 1 })
            this.toast(`${this.accountLabel(d.account_id)} replied`, "success")
          }
          return
        }
        if (!this.isActive(d.session_id)) return
        this.receive(d.message)
      }),
      b.on("draft", (d) => {
        // Repeated drafts keep the original working_since (markWorking).
        this.markWorking(d.account_id ?? this.s.activeAccountId,
          { at: d.message.at_ms || Date.now() })
        if (!this.isFocused(d.account_id)) {
          this.patchSnapshot(d.account_id!, d.session_id, () => ({
            draft: d.message, thinkingSince: null, awaiting: true,
          }))
          return
        }
        if (!this.isActive(d.session_id)) return
        this.store.set({ draft: d.message, thinkingSince: null })
      }),
      b.on("thinking", (d) => {
        this.markWorking(d.account_id ?? this.s.activeAccountId,
          { since: d.since_ms || Date.now() })
        if (!this.isFocused(d.account_id)) return
        if (!this.isActive(d.session_id)) return
        const since = d.since_ms || Date.now()
        this.store.set((s) => ({
          thinkingSince: s.thinkingSince ? Math.min(s.thinkingSince, since) : since,
          awaiting: true,
        }))
      }),
      b.on("idle", (d) => {
        this.markIdle(d.account_id ?? this.s.activeAccountId)
        if (d.replied) this.scheduleUsageRefresh(d.account_id ?? this.s.activeAccountId)
        if (!this.isFocused(d.account_id)) return
        if (!this.isActive(d.session_id)) return
        const hadDraft = this.s.draft
        this.store.set({ awaiting: false, thinkingSince: null, draft: null })
        if (!d.replied && !hadDraft) this.toast("No reply yet. Your Muse may answer later; it will show up here.", "info")
      }),
      b.on("dictation", (d) => {
        if (d.recording_id !== this.recordingId) return
        if (d.state === "installing") {
          this.toast("Installing voice support for dictation…", "info")
          return
        }
        if (d.state === "recording") {
          if (this.s.dictation === "starting") this.store.set({ dictation: "recording" })
          return
        }
        if (d.state === "partial") {
          this.store.set({ dictationPartial: d.text })
          return
        }
        this.resetDictation()
        if (d.state === "error") {
          if (d.kind === "auth") this.askConnect()
          this.toast(d.message, "error")
          return
        }
        const text = d.text.trim()
        if (!text) {
          this.toast("Didn't catch any speech.", "info")
          return
        }
        this.store.set({ dictationDraft: text })
        if (this.s.view !== "chat") this.toast("Transcript ready in Chat.", "info")
      }),
      b.on("unread", (d: any) => {
        const n = countUnread(d)
        if (n === null) return
        if (d.account_id) this.patchAccount(d.account_id, { unread: n })
        if (!this.isFocused(d.account_id)) return
        const changed = n !== this.s.unread
        this.store.set({ unread: n })
        // A reply in a side chat you aren't viewing only shows up as this count; refresh the list's badges.
        if (changed && this.s.phase === "ready") this.refreshSessions()
      }),
      b.on("approvals", (d) => {
        this.noteAutoApproveGlobal(d)
        const pending = Array.isArray(d.pending) ? d.pending : []
        const accountId = d.account_id ?? this.s.activeAccountId
        const beforeRows = this.s.approvals.filter((a) => (a.account_id ?? this.s.activeAccountId) === accountId)
        const live = pending.filter((a) => !this.isDecided(accountId, a.id))
        this.patchApprovals(accountId, live.length)
        // Approvals aggregate across accounts; only the focused account
        // pops the picker, background ones badge + toast with the reason
        // auto-approve did not decide it.
        this.applyApprovals(pending, accountId, this.isFocused(accountId))
        if (!this.isFocused(accountId) && live.length > beforeRows.length) {
          const first = live.find((a) => !beforeRows.some((x) => x.id === a.id)) ?? live[0]
          const reason = first
            ? approvalAutoApproveReason(
                { ...first, account_id: accountId, account_label: this.accountLabel(accountId) },
                this.accountRow(accountId), this.s.autoApproveGlobal)
            : ""
          this.toast(
            `${this.accountLabel(accountId)} needs approval (F2)${reason ? ` — Không tự duyệt: ${reason}` : ""}`,
            "info")
        }
      }),
      b.on("auto_approved", (d) => this.onAutoApproved(d)),
      b.on("account_status", (d) => this.applyAccountStatus(d)),
      b.on("voice_call", (d) => this.onVoiceCall(d)),
      b.on("log", (d) => {
        // A never-connected account's "no cookies" log is covered by its
        // Connect prompt; row.has_cookies can be stale/unknown when this
        // arrives, so suppress by message, not by row state.
        if (/no cookies at /i.test(d.text)) return
        // The bridge emits auto_approved + a log line per auto-decision.
        // The structured event owns the toast (and removes the card);
        // the log twin must not toast a second time. A log with no
        // event (older bridge) still toasts, deduped.
        if (isAutoApprovedLog(d.text)) {
          const now = Date.now()
          if (this.autoToast && now - this.autoToast.at < 5_000) return
          if (d.text === this.lastAutoLog.text && now - this.lastAutoLog.at < 5_000) return
          this.lastAutoLog = { text: d.text, at: now }
          this.toast(`✓ ${d.text}`, "success")
          return
        }
        // The bridge logs export progress ("Exporting… N messages so
        // far"); fold it into the /export progress toast it belongs
        // to. With no local export in flight it toasts as usual.
        if (/^Exporting\b/.test(d.text)) {
          const id = this.exportToasts.get(d.account_id ?? "")
            ?? (this.exportToasts.size === 1 ? [...this.exportToasts.values()][0] : undefined)
          if (id !== undefined) {
            const count = d.text.match(/(\d+) messages so far/)
            if (count) this.updateToast(id,
              `Đang export chat… đã lấy ${count[1]} message`, "info", { durationMs: 0 })
            return
          }
        }
        this.toast(
          this.isFocused(d.account_id) ? d.text : `${this.accountLabel(d.account_id)}: ${d.text}`,
          d.level === "error" ? "error" : "info")
      }),
      b.on("accounts_updated", (d) => {
        // Background auto-import finished in the bridge. Refresh the list;
        // when our own sync request is in flight its response toasts, so
        // don't double-report the same import.
        if (d.accounts?.length) this.setAccounts(d.accounts, undefined, d)
        else { this.noteAutoApproveGlobal(d); void this.refreshAccounts() }
        const sum = d.summary
        if (!this.syncPromise && sum && (chromeSyncCount(sum.imported) > 0 || chromeSyncCount(sum.updated) > 0)) {
          this.toast(chromeSyncText(sum), "success")
          this.settleConnectOverlay(sum)
          void this.refreshUsage()
        }
      }),
      b.on("exit", () => {
        this.resetDictation()
        this.store.set({ phase: "fatal", phaseDetail: "The muse-cli bridge stopped. See ~/.config/muse-cli/tui.log." })
      }),
    )
  }

  private reconcileOnce(pending: Pending[], messages: Message[],
                        accountId: string, sessionId: string | null, history = false): Pending[] {
    const fresh = messages.filter((m) =>
      m.role !== "user" || !this.matchedEchoes.has(`${accountId}:${sessionId ?? ""}:${m.seq}`))
    const { pending: out, matchedSeqs } =
      reconcilePendingDetailed(pending, fresh, accountId, sessionId, history)
    for (const seq of matchedSeqs) this.matchedEchoes.add(`${accountId}:${sessionId ?? ""}:${seq}`)
    return out
  }

  private isActive(sessionId: string | null | undefined) {
    return (sessionId ?? null) === (this.s.chat.session_id ?? null)
  }

  private receive(m: Message) {
    this.store.set((s) => {
      const pending = m.role === "user"
        ? this.reconcileOnce(s.pending, [m], s.activeAccountId, s.chat.session_id ?? null)
        : s.pending
      const replyLanded = m.role === "assistant" && !m.push && !m.widget
      const draft = s.draft && (s.draft.seq === m.seq || s.draft.id === m.id || replyLanded) ? null : s.draft
      return {
        messages: mergeMessages(s.messages, [m]),
        pending,
        draft,
        thinkingSince: replyLanded ? null : s.thinkingSince,
        // The bridge keeps listening a little longer for follow-ups, but the reply is here.
        awaiting: replyLanded ? false : s.awaiting,
      }
    })
  }

  /** Record build identity from a connect/ping result, when reported. */
  private noteBuild(res: { version?: string; bridge_path?: string }) {
    const patch: Partial<State> = {}
    if (res.version) patch.version = res.version
    if (res.bridge_path) patch.bridgePath = res.bridge_path
    if (Object.keys(patch).length) this.store.set(patch)
  }

  toast(text: string, level: Toast["level"] = "info",
        opts: { durationMs?: number; action?: Toast["action"] } = {}): number {
    // A never-connected account's "no cookies … run accounts login" error
    // can arrive via log events, connection details, or request failures;
    // its Connect/Rescan notice already covers it, so never toast it.
    if (/no cookies|accounts login/i.test(text)) return -1
    const id = this.toastId++
    this.store.set((s) => ({
      toasts: [...s.toasts.slice(-3), { id, text, level, at: Date.now(), action: opts.action }],
    }))
    this.armToastTimer(id, level, opts.durationMs)
    return id
  }

  /** durationMs 0 = stay until rewritten/removed (an export in flight
   *  must not vanish mid-write and leave the user guessing). */
  private armToastTimer(id: number, level: Toast["level"], durationMs?: number) {
    clearTimeout(this.toastTimers.get(id))
    this.toastTimers.delete(id)
    const ms = durationMs ?? (level === "error" ? 6000 : 4500)
    if (ms <= 0) return
    this.toastTimers.set(id, setTimeout(() => {
      this.toastTimers.delete(id)
      if (this.autoToast?.id === id) this.autoToast = null
      this.store.set((s) => ({ toasts: s.toasts.filter((t) => t.id !== id) }))
    }, ms))
  }

  /** Rewrite a live toast in place (auto-approve bursts, export
   *  progress → result) and re-arm it. */
  private updateToast(id: number, text: string, level: Toast["level"] = "success",
                      opts: { durationMs?: number; action?: Toast["action"] } = {}) {
    if (!this.s.toasts.some((t) => t.id === id)) return this.toast(text, level, opts)
    this.store.set((s) => ({
      toasts: s.toasts.map((t) => (t.id === id
        ? { ...t, text, level, at: Date.now(), action: opts.action } : t)),
    }))
    this.armToastTimer(id, level, opts.durationMs)
    return id
  }

  async boot(accountId?: string) {
    this.store.set({ phase: "connecting", phaseDetail: "Signing in to muse.ai" })
    try {
      const res = await this.bridge.request("connect",
        { account_id: accountId ?? (this.s.activeAccountId || undefined) }, 90_000)
      this.noteBuild(res)
      const active = res.active_account_id ?? res.account_id ?? accountId ?? this.s.activeAccountId
      this.setAccounts(res.accounts, active, res)
      this.store.set({
        activeAccountId: active, vmId: res.vm_id ?? "", identity: res.identity ?? null,
        phaseDetail: "Opening your chat",
        connection: res.auth_error ? "auth_needed" : res.connection_error ? "offline" : "online",
        connectionDetail: res.auth_error ?? res.connection_error ?? "",
      })
      if (res.auth_error && (res.accounts?.length ?? 1) <= 1) {
        this.store.set({ phase: "auth", phaseDetail: res.auth_error })
        this.autoSyncChrome()
        return
      }
      await this.openChat(res.chat, { quiet: true })
      this.store.set({ phase: "ready" })
      this.refreshSessions()
      void this.refreshAccounts()
      void this.refreshUsage()
      this.startUsageTimer()
      if (res.auth_error) this.askConnect(active)
      else if (res.connection_error) this.toast(res.connection_error, "error")
      this.autoSyncChrome()
    } catch (e) {
      if (e instanceof BridgeError && e.kind === "auth") {
        this.store.set({ phase: "auth", phaseDetail: e.message })
      } else {
        this.store.set({ phase: "fatal", phaseDetail: errText(e) })
      }
    }
  }

  async refreshAccounts() {
    try {
      const res = await this.bridge.request("accounts", {}, this.accountTimeoutMs)
      this.setAccounts(res.accounts, undefined, res)
    } catch {
      // Badges are best-effort; events keep them current.
    }
  }

  /** Fetch plan quota for every account in parallel and merge it into the
   *  account rows. Usage is best-effort: failures land in the
   *  usage_error_* fields for the status line/detail, never a toast,
   *  and never clear a known badge (a plan-only quota_known:false
   *  payload keeps the last known number, marked stale). Regular
   *  refreshes omit force_rediscover and respect failure backoff;
   *  only an explicit retry (retryUsage) forces rediscovery. */
  async refreshUsage(accountIds?: string[], opts?: { forceRediscover?: boolean }) {
    const force = !!opts?.forceRediscover
    const ids = (accountIds ?? this.s.accounts.map((a) => a.id))
      .filter((id) => id && !this.usagePending.has(id))
      // Inside a failure backoff a regular refresh (5m tick, switch,
      // overview, post-turn) is spam against a known-bad route:
      // skip it; the armed retry timer fires when backoff ends.
      .filter((id) => force || (this.usageBackoffUntil.get(id) ?? 0) <= Date.now())
    await Promise.all(ids.map((id) => {
      const run = this.refreshUsageOne(id, force)
      this.usageInFlight.set(id, run)
      return run
    }))
  }

  private async refreshUsageOne(id: string, force: boolean) {
    this.usagePending.add(id)
    this.usageAttemptAt.set(id, Date.now())
    this.usageBackoffUntil.delete(id)
    try {
      const res = await this.bridge.request("account_usage",
        force ? { account_id: id, force_rediscover: true } : { account_id: id },
        this.usageTimeoutMs)
      // Structured error detail may ride on the result row or
      // nested in usage; usage itself may accompany the error
      // (plan known, quota unknown).
      const code = res.error_code ?? res.usage?.error_code ?? null
      const status = res.error_status ?? res.usage?.error_status ?? null
      const stage = res.error_stage ?? res.usage?.error_stage ?? null
      const errReason = res.error_reason ?? res.usage?.error_reason ?? null
      const diagnostics = res.diagnostics ?? res.usage?.diagnostics ?? null
      // A payload without usage state (quota_known false) is a
      // failure even when the bridge sent no error string: record
      // a short reason so the status line shows the failure
      // instead of loading forever.
      const reason = res.error ?? res.usage?.error ?? errReason ??
        (res.usage?.quota_known === false ? "quota unknown"
          : !res.usage ? "usage unavailable" : null)
      const errorPatch: Partial<Account> = reason
        ? { usage_error: reason, usage_error_code: code,
            usage_error_status: status, usage_error_stage: stage,
            usage_error_reason: errReason,
            usage_error_diagnostics: diagnostics }
        : { usage_error: null, usage_error_code: null,
            usage_error_status: null, usage_error_stage: null,
            usage_error_reason: null, usage_error_diagnostics: null }
      // Keep a known number when the new payload cannot replace
      // it (quota_known false / no percent): take the fresh plan
      // identity, keep percent/reset/checked_at as stale truth.
      const old = this.accountRow(id)?.usage
      const oldKnown = !!old && old.quota_known !== false &&
        old.percent_used !== undefined
      const newKnown = !!res.usage && res.usage.quota_known !== false &&
        res.usage.percent_used !== undefined
      const usage = res.usage && oldKnown && !newKnown
        ? { ...old,
            ...(res.usage.plan ? { plan: res.usage.plan } : {}),
            ...(res.usage.plan_code ? { plan_code: res.usage.plan_code } : {}),
            ...(res.usage.is_paid !== undefined ? { is_paid: res.usage.is_paid } : {}),
            ...(res.usage.state ? { state: res.usage.state } : {}) }
        : res.usage
      this.patchAccount(id, usage
        ? { usage, ...errorPatch }
        : errorPatch)
      if (reason) {
        this.noteUsageFailure(id, { reason, code, status, stage,
          errReason, diagnostics })
      } else {
        this.usageFailures.delete(id)
        this.usageFailureKey.delete(id)
        this.usageBackoffUntil.delete(id)
      }
    } catch (e) {
      const reason = errText(e)
      const code = e instanceof BridgeError ? e.code ?? null : null
      const status = e instanceof BridgeError ? e.status ?? null : null
      const stage = e instanceof BridgeError
        ? (e.kind === "timeout" ? "timeout" : e.kind === "auth" ? "auth" : e.kind)
        : null
      this.patchAccount(id, {
        usage_error: reason, usage_error_code: code,
        usage_error_status: status, usage_error_stage: stage,
        usage_error_reason: null, usage_error_diagnostics: null,
      })
      this.noteUsageFailure(id, { reason, code, status, stage,
        errReason: null, diagnostics: null })
    } finally {
      this.usagePending.delete(id)
      this.usageInFlight.delete(id)
    }
  }

  /** Record one quota failure: log stage/code/status/reason (safe,
   *  one line) to tui.log and arm the retry backoff. The same
   *  signature repeating logs only at streak milestones and backs
   *  off far longer (usageBackoffMs); never toasts. */
  private noteUsageFailure(id: string, f: {
    reason: string; code: string | null; status: number | null
    stage: string | null; errReason: string | null
    diagnostics: Account["usage_error_diagnostics"]
  }) {
    const key = [f.code ?? "", f.status ?? "", f.stage ?? "",
      safeUsageText(f.errReason ?? f.reason, 80)].join("|")
    const streak = this.usageFailureKey.get(id) === key
      ? (this.usageFailures.get(id) ?? 0) + 1 : 1
    this.usageFailureKey.set(id, key)
    this.usageFailures.set(id, streak)
    if (streak === 1 || streak === 3 || streak === 5 || streak % 10 === 0) {
      // console.error lands in tui.log (stderr is redirected).
      const diag = safeDiagnostics(f.diagnostics)
      console.error(`[usage] account ${id} quota refresh failed:` +
        ` stage=${safeUsageText(f.stage, 40) || "-"} code=${safeUsageText(f.code, 60) || "-"}` +
        ` status=${f.status ?? "-"} reason=${safeUsageText(f.errReason ?? f.reason, 160)}` +
        (diag.length ? ` diagnostics=${diag.join(" ")}` : "") +
        (streak > 1 ? ` (repeat ${streak})` : ""))
    }
    const delay = usageBackoffMs(streak)
    this.usageBackoffUntil.set(id, Date.now() + delay)
    this.scheduleUsageRefresh(id, delay)
  }

  /** Force an immediate quota refresh for one account (Ctrl+U,
   *  clicking a loading/failed quota segment, palette retry):
   *  clears any pending retry timer, failure backoff and throttle,
   *  and sends force_rediscover so the bridge re-discovers the
   *  quota route/hash. A refresh already in flight queues the
   *  force retry behind it instead of doubling or dropping it. */
  async retryUsage(accountId?: string) {
    const id = accountId ?? this.s.activeAccountId
    if (!id) return
    if (this.usagePending.has(id)) {
      // A regular refresh in flight must not swallow the force:
      // queue one force_rediscover retry right behind it.
      const queued = this.usageForceQueued.get(id)
      if (queued) return queued
      console.error(`[usage] account ${id} quota retry queued: refresh already pending`)
      this.toast("Quota refresh already running — force retry queued")
      const run = (async () => {
        try { await this.usageInFlight.get(id) } catch { /* outcome already recorded */ }
        this.usageForceQueued.delete(id)
        await this.retryUsage(id)
      })()
      this.usageForceQueued.set(id, run)
      return run
    }
    const timer = this.usageRefreshTimers.get(id)
    if (timer) clearTimeout(timer)
    this.usageRefreshTimers.delete(id)
    this.usageRefreshDue.delete(id)
    this.usageFailures.delete(id)
    this.usageFailureKey.delete(id)
    this.usageBackoffUntil.delete(id)
    this.usageAttemptAt.delete(id)
    // Unknown quota reads as loading while the retry runs; a known
    // (stale) number and a known plan stay until the retry lands.
    // quota_known false keeps the error segment (not loading), so
    // only clear the error fields when there is no plan fallback.
    const account = this.s.accounts.find((a) => a.id === id)
    if (account && accountUsagePercent(account) === undefined &&
        account.usage?.quota_known !== false) {
      this.patchAccount(id, {
        usage_error: null, usage_error_code: null,
        usage_error_status: null, usage_error_stage: null,
        usage_error_reason: null, usage_error_diagnostics: null,
      })
    }
    await this.refreshUsage([id], { forceRediscover: true })
    const after = this.s.accounts.find((a) => a.id === id)
    if (after && hasUsageError(after)) this.toast(accountUsageError(after), "error")
    else this.toast("Quota updated", "success")
  }

  /** Refresh one account's quota soon (after a send lands or a reply
   *  finishes), throttled to one attempt per 20 s per account: a
   *  burst of turns coalesces into a single trailing refresh. */
  scheduleUsageRefresh(accountId: string, delayMs = 2_000) {
    if (!accountId) return
    const since = Date.now() - (this.usageAttemptAt.get(accountId) ?? 0)
    // A failure backoff is a floor: a post-turn schedule must not
    // pull a same-code retry earlier than its backoff (Ctrl+U is
    // the only bypass, and it does not come through here).
    const backoffWait = (this.usageBackoffUntil.get(accountId) ?? 0) - Date.now()
    const wait = Math.max(delayMs, this.usageMinIntervalMs - since, backoffWait)
    const due = Date.now() + wait
    // An already-pending earlier retry wins: replacing it with a
    // later one (e.g. a post-turn schedule landing over a failure
    // backoff, or vice versa) must not lose or delay the retry.
    const pendingDue = this.usageRefreshDue.get(accountId)
    if (pendingDue !== undefined && pendingDue <= due) return
    const old = this.usageRefreshTimers.get(accountId)
    if (old) clearTimeout(old)
    this.armUsageTimer(accountId, wait)
  }

  private armUsageTimer(accountId: string, wait: number) {
    const timer = setTimeout(() => {
      this.usageRefreshTimers.delete(accountId)
      this.usageRefreshDue.delete(accountId)
      if (!this.s.accounts.some((a) => a.id === accountId)) return
      if (this.s.phase === "fatal") return
      if (this.s.phase !== "ready") {
        // Not booted yet: re-arm instead of dropping the retry. (A
        // refresh already in flight needs no re-arm — its own
        // outcome schedules the backoff or clears it.)
        this.armUsageTimer(accountId, 5_000)
        return
      }
      if (!this.usagePending.has(accountId)) void this.refreshUsage([accountId])
    }, wait)
    ;(timer as any)?.unref?.()
    this.usageRefreshTimers.set(accountId, timer)
    this.usageRefreshDue.set(accountId, Date.now() + wait)
  }

  private startUsageTimer() {
    if (this.usageTimer) return
    this.usageTimer = setInterval(() => {
      if (this.s.phase === "ready") void this.refreshUsage()
    }, 5 * 60_000)
    ;(this.usageTimer as any)?.unref?.()
  }

  /** Detail overlay with one account's plan, quota, reset and extra tokens. */
  async showUsage(accountId = this.s.activeAccountId) {
    await this.refreshUsage([accountId])
    const account = this.s.accounts.find((a) => a.id === accountId)
    if (!account) return
    this.setOverlay({
      kind: "detail",
      title: `${account.label} usage`,
      subtitle: account.usage?.plan ?? account.identity_name ?? undefined,
      body: usageDetail(account),
    })
  }

  /** Card-per-account overview overlay; refreshes rows + usage behind it. */
  openAccountsOverview(notice?: AccountNotice | null, index?: number) {
    const at = index ?? Math.max(0, this.s.accounts.findIndex((a) => a.id === this.s.activeAccountId))
    this.setOverlay({ kind: "accounts", index: at, notice: notice ?? null })
    void this.refreshAccounts()
    void this.refreshUsage()
  }

  private accountNotice(level: AccountNotice["level"], text: string): AccountNotice {
    this.toast(text, level === "ok" ? "success" : "error")
    return { level, text }
  }

  /** Probe one account's sign-in and quota; outcome as a structured notice. */
  async checkAccount(accountId: string): Promise<AccountNotice> {
    const label = this.accountLabel(accountId)
    try {
      const res = await this.bridge.request("account_check", { account_id: accountId }, 60_000)
      if (res.accounts?.length) this.setAccounts(res.accounts, res.active_account_id)
      else this.patchAccount(accountId, {
        status: res.status === "signed_in" ? "signed_in" : res.status === "signed_out" ? "signed_out" : "unknown",
        ...(res.vm_id !== undefined ? { vm_id: res.vm_id } : {}),
        ...(res.identity?.name ? { identity_name: res.identity.name } : {}),
        last_checked_at: Math.floor(Date.now() / 1000),
      })
      await this.refreshUsage([accountId])
      if (res.error || res.status !== "signed_in") {
        return this.accountNotice("error", `✕ ${label}: ${res.error ?? res.status ?? "not signed in"}`)
      }
      return this.accountNotice("ok", `✓ ${label}: signed in${res.vm_id ? ` (vm ${res.vm_id})` : ""}`)
    } catch (e) {
      return this.accountNotice("error", `✕ ${label}: check failed — ${errText(e)}`)
    }
  }

  /** Resolve a slash/palette account argument: number, id, label, @alias,
   *  or the focused account. */
  findAccount(arg?: string) {
    const rows = this.s.accounts
    const clean = (arg ?? "").trim().replace(/\s+/g, " ")
    if (!clean) return rows.find((a) => a.id === this.s.activeAccountId) ?? rows[0]
    const alias = clean.replace(/^@/, "").toLowerCase()
    return rows.find((a) => a.id.toLowerCase() === clean.toLowerCase() ||
        a.label.trim().replace(/\s+/g, " ").toLowerCase() === clean.toLowerCase() ||
        accountAlias(a, this.s.orchestrator.data) === alias) ??
      (/^\d+$/.test(clean) ? rows[Number(clean) - 1] : undefined)
  }

  /** "@wrk Work" — alias first, for toasts and chat system lines. */
  accountTag(id?: string | null): string {
    const a = this.s.accounts.find((x) => x.id === id)
    if (!a) return id ?? "account"
    return `@${accountAlias(a, this.s.orchestrator.data)} ${a.label}`
  }

  /** Parse `/auto-approve [policy] [account|global|--all-accounts]`.
   *  The policy is only the first or last token, never stripped from
   *  inside a label, so labels containing off/safe/all ("All Trading")
   *  still resolve; a split whose remainder names a real account wins.
   *  `global` (also `all-accounts`/`everyone`) means every account —
   *  unless an account is literally named that, which wins. No policy
   *  (bare command, bare account, bare global) means "show status". */
  parseAutoApprove(arg: string): {
    policy?: AutoApprovePolicy; target?: Account; named?: string; global?: boolean; status?: boolean
  } {
    const clean = arg.trim().replace(/\s+/g, " ")
    // The slash menu shows "[off|safe|all]" as a hint; typing it literally
    // means "no policy chosen yet", not an account named that.
    if (!clean || /^\[?<?off\|safe\|all>?\]?$/i.test(clean)) {
      return { target: this.findAccount(""), status: true }
    }
    // `--all-accounts` (also `--all`/`--global`) anywhere in the line
    // means every account: "/auto-approve all --all-accounts".
    const flagParts = clean.split(" ")
    const isAllFlag = (x: string) =>
      ["--all-accounts", "--all_accounts", "--all", "--global"].includes(x.toLowerCase())
    if (flagParts.some(isAllFlag)) {
      const rest = flagParts.filter((x) => !isAllFlag(x)).join(" ")
      const policy = ["off", "safe", "all"].includes(rest.toLowerCase())
        ? rest.toLowerCase() as AutoApprovePolicy : undefined
      return policy ? { policy, global: true } : { global: true, status: true }
    }
    const parts = clean.split(" ")
    const asPolicy = (x: string): AutoApprovePolicy | undefined => {
      const p = x.toLowerCase().replace(/[.,]$/, "")
      return p === "off" || p === "safe" || p === "all" ? p : undefined
    }
    const isGlobal = (x: string) =>
      ["global", "all-accounts", "all_accounts", "--all-accounts", "everyone", "*"].includes(x.toLowerCase())
    if (parts.length === 1) {
      const policy = asPolicy(parts[0]!)
      if (policy) return { policy, target: this.findAccount("") }
      if (isGlobal(parts[0]!) && !this.findAccount(clean)) return { global: true, status: true }
      return { target: this.findAccount(clean), named: clean, status: true }
    }
    const first = asPolicy(parts[0]!)
    const last = asPolicy(parts[parts.length - 1]!)
    const firstRest = parts.slice(1).join(" ")
    const lastRest = parts.slice(0, -1).join(" ")
    if (first && this.findAccount(firstRest)) return { policy: first, target: this.findAccount(firstRest) }
    if (last && this.findAccount(lastRest)) return { policy: last, target: this.findAccount(lastRest) }
    if (first && isGlobal(firstRest)) return { policy: first, global: true }
    if (last && isGlobal(lastRest)) return { policy: last, global: true }
    if (first) return { policy: first, named: firstRest }
    if (last) return { policy: last, named: lastRest }
    return { target: this.findAccount(clean), named: clean, status: true }
  }

  /** `/auto-approve` with no policy: every account's effective policy
   *  (off marked), the global default when the bridge sends one, and
   *  how to enable it per account or for everyone. A detail overlay,
   *  not just a toast, so a fleet of accounts stays readable. */
  showAutoApproveStatus() {
    const accounts = this.s.accounts
    const global = this.s.autoApproveGlobal
    this.toast(autoApproveStatusSummary(accounts, global, this.s.activeAccountId),
      accounts.some((a) => accountAutoApprove(a, global).policy === "off") ? "info" : "success")
    this.setOverlay({
      kind: "detail", title: "Auto-approve",
      subtitle: global ? `global default aa:${global}` : "per-account policy (aa: badge on every row)",
      body: autoApproveStatusText(accounts, global, this.s.activeAccountId),
    })
  }

  /** Run /auto-approve, refreshing the account list once before giving up:
   *  at boot or right after a switch/import the rows may not be loaded yet,
   *  which used to toast "No account…" at a user with plenty of accounts. */
  async autoApproveSlash(arg: string) {
    let parsed = this.parseAutoApprove(arg)
    if (!parsed.target && !parsed.global) {
      await this.refreshAccounts()
      parsed = this.parseAutoApprove(arg)
    }
    const { policy, target, named, global, status } = parsed
    if (global) {
      if (!this.s.accounts.length) await this.refreshAccounts()
      if (!this.s.accounts.length) {
        this.toast("No Muse accounts yet — sign in at muse.ai in a Chrome profile, then /rescan to import it", "error")
        return
      }
      if (policy) void this.setAutoApproveAll(policy)
      else this.showAutoApproveStatus()
      return
    }
    if (!target) {
      if (!this.s.accounts.length) {
        this.toast("No Muse accounts yet — sign in at muse.ai in a Chrome profile, then /rescan to import it", "error")
      } else {
        this.toast(`No account "${named ?? arg.trim()}". Accounts: ${this.s.accounts.map((a, i) =>
          `${i + 1} ${a.label} (${accountAutoApprove(a, this.s.autoApproveGlobal).badge})`).join(" · ")} · hoặc /auto-approve all --all-accounts cho mọi account`, "error")
      }
      return
    }
    if (policy && !status) void this.setAutoApprove(target.id, policy)
    else this.showAutoApproveStatus()
  }

  promptRenameAccount(accountId: string) {
    const a = this.s.accounts.find((x) => x.id === accountId)
    if (!a) return
    this.setOverlay({ kind: "prompt", title: `Rename ${a.label}`, placeholder: "New label",
      initial: a.label, action: "rename_account", target: a.id })
  }

  confirmRemoveAccount(accountId: string, purge = false) {
    const a = this.s.accounts.find((x) => x.id === accountId)
    if (!a) return
    this.setOverlay({
      kind: "confirm", danger: true,
      title: `Remove ${a.label}?`,
      body: `"${a.label}" leaves muse-cli either way; the muse.ai account itself is untouched. ` +
        "Remove keeps its saved login on disk, so re-adding it later reconnects without signing in again. " +
        "Remove + purge also deletes the saved login, browser profile and local state.",
      confirm: purge ? "Remove + purge" : "Remove",
      run: () => void this.removeAccount(a.id, purge),
      alt: purge
        ? { label: "Remove, keep login", run: () => void this.removeAccount(a.id, false) }
        : { label: "Remove + purge", run: () => void this.removeAccount(a.id, true) },
    })
  }

  /** Opt-in approval automation for one account: off | safe | all.
   *  Money/delete/send/credential/destructive cards always ask.
   *  Returns whether the bridge accepted it. */
  async setAutoApprove(accountId: string, policy: AutoApprovePolicy,
                       opts: { quiet?: boolean } = {}): Promise<boolean> {
    const label = this.accountLabel(accountId)
    try {
      const res = await this.bridge.request("account_auto_approve",
        { account_id: accountId, policy }, this.accountTimeoutMs)
      this.setAccounts(res.accounts, res.active_account_id, res)
      if (!opts.quiet) {
        this.toast(policy === "off"
          ? `Auto-approve off for ${label} (aa:off ⚠ — mọi card sẽ hỏi F2)`
          : `Auto-approve ${policy} for ${label} (aa:${policy}) — money, delete, send and destructive actions still ask`,
          policy === "off" ? "info" : "success")
        // Cards already waiting get re-judged by the backend; refresh
        // so an eligible card clears instead of sitting in the picker.
        void this.refreshApprovalsFor([accountId])
      }
      return true
    } catch (e) {
      if (!opts.quiet) this.toast(`Auto-approve for ${label} failed — ${errText(e)}`, "error")
      return false
    }
  }

  /** `/auto-approve global <policy>`: set the backend global default
   *  (unset and newly imported accounts inherit it) AND bring every
   *  current account to that policy, so "global all" really means no
   *  account still asks — an explicit per-account off would otherwise
   *  silently survive a default change. Older bridges without the
   *  global form fall back to the per-account loop alone. Reports
   *  once, not once per account. */
  async setAutoApproveAll(policy: AutoApprovePolicy): Promise<boolean> {
    if (!this.s.accounts.length) await this.refreshAccounts()
    const accounts = [...this.s.accounts]
    if (!accounts.length) {
      this.toast("No Muse accounts yet — /rescan to import one first", "error")
      return false
    }
    let globalSet = false
    try {
      const res = await this.bridge.request("account_auto_approve",
        { global: true, all_accounts: true, scope: "global", policy }, this.accountTimeoutMs)
      this.setAccounts(res.accounts, res.active_account_id, res)
      globalSet = true
    } catch {
      // Older bridge: no global default to set; the loop below is it.
    }
    const targets = this.s.accounts.filter((a) =>
      accountAutoApprove(a, this.s.autoApproveGlobal).policy !== policy)
    let results = await Promise.all(
      targets.map((a) => this.setAutoApprove(a.id, policy, { quiet: true })))
    await this.refreshAccounts()
    // An account imported while the fleet was being set (auto-sync)
    // joins the global policy too, instead of landing aa:off.
    const newcomers = this.s.accounts.filter((a) =>
      accountAutoApprove(a, this.s.autoApproveGlobal).policy !== policy)
    if (newcomers.length) {
      const extra = await Promise.all(
        newcomers.map((a) => this.setAutoApprove(a.id, policy, { quiet: true })))
      targets.push(...newcomers)
      results = [...results, ...extra]
      await this.refreshAccounts()
    }
    const failed = targets.filter((_, i) => !results[i])
    const total = this.s.accounts.length
    const stillOff = this.s.accounts.filter((a) =>
      accountAutoApprove(a, this.s.autoApproveGlobal).policy === "off")
    if (!failed.length) {
      this.toast(policy === "off"
        ? `Auto-approve off for all ${total} account${total === 1 ? "" : "s"} (aa:off ⚠${globalSet ? ", global default aa:off" : ""})`
        : `Auto-approve ${policy} for all ${total} account${total === 1 ? "" : "s"} (aa:${policy}${globalSet ? `, global default aa:${policy}` : ""}) — money, delete, send and destructive actions still ask`,
        policy === "off" ? "info" : "success")
      void this.refreshApprovalsFor(this.s.accounts.map((a) => a.id))
    } else {
      this.toast(
        `Auto-approve ${policy} failed for: ${failed.map((a) => a.label).join(", ")}` +
        `${stillOff.length ? ` — vẫn aa:off ⚠: ${stillOff.map((a) => a.label).join(", ")}` : ""}`,
        "error")
    }
    return failed.length === 0
  }

  async cycleAutoApprove(accountId: string) {
    // A stale palette/overview row may name an account the list has not
    // loaded (or has just renamed); refresh once before cycling blind.
    if (!this.s.accounts.some((a) => a.id === accountId)) await this.refreshAccounts()
    const row = this.s.accounts.find((a) => a.id === accountId)
    if (!row) {
      this.toast("That account is no longer in the list — /accounts to pick one", "error")
      return
    }
    const cur = accountAutoApprove(row, this.s.autoApproveGlobal).policy
    const next = cur === "off" ? "safe" : cur === "safe" ? "all" : "off"
    void this.setAutoApprove(accountId, next)
  }

  async renameAccount(accountId: string, label: string): Promise<AccountNotice> {
    const clean = label.trim()
    const before = this.accountLabel(accountId)
    if (!clean) {
      const notice = this.accountNotice("error", `✕ ${before}: label can't be empty`)
      this.openAccountsOverview(notice, this.s.accounts.findIndex((a) => a.id === accountId))
      return notice
    }
    try {
      const res = await this.bridge.request("account_rename", { account_id: accountId, label: clean }, this.accountTimeoutMs)
      this.setAccounts(res.accounts, res.active_account_id)
      const notice = this.accountNotice("ok", `✓ Renamed "${before}" to "${clean}"`)
      this.openAccountsOverview(notice, this.s.accounts.findIndex((a) => a.id === accountId))
      return notice
    } catch (e) {
      const notice = this.accountNotice("error", `✕ ${before}: rename failed — ${errText(e)}`)
      this.openAccountsOverview(notice, this.s.accounts.findIndex((a) => a.id === accountId))
      return notice
    }
  }

  async removeAccount(accountId: string, purge = false): Promise<AccountNotice> {
    const label = this.accountLabel(accountId)
    const wasFocused = accountId === this.s.activeAccountId
    this.toast(`Removing "${label}"…`, "info")
    try {
      const res = await this.bridge.request("account_remove", { account_id: accountId, purge }, this.accountTimeoutMs)
      return this.finishRemove(accountId, label, purge, wasFocused, res.accounts, res.active_account_id)
    } catch (e) {
      if (e instanceof BridgeError && e.kind === "timeout") {
        // The bridge may still have removed it; refresh instead of
        // reporting failure for an account that is already gone.
        await this.refreshAccounts()
        if (!this.s.accounts.some((a) => a.id === accountId)) {
          return this.finishRemove(accountId, label, purge, wasFocused,
            this.s.accounts, this.s.accounts[0]?.id)
        }
      }
      const notice = this.accountNotice("error",
        `✕ ${label}: remove failed — ${errText(e)}. The account was kept; try again, or run \`muse-cli doctor\` if it persists.`)
      this.openAccountsOverview(notice, this.s.accounts.findIndex((a) => a.id === accountId))
      return notice
    }
  }

  private async finishRemove(accountId: string, label: string, purge: boolean, wasFocused: boolean,
                             accounts: Account[], activeId?: string): Promise<AccountNotice> {
    this.snapshots.delete(accountId)
    this.store.set((s) => {
      const composerDrafts = { ...s.composerDrafts }
      delete composerDrafts[accountId]
      return {
        composerDrafts,
        pending: s.pending.filter((p) => p.account_id !== accountId),
        approvals: s.approvals.filter((a) => (a.account_id ?? s.activeAccountId) !== accountId),
      }
    })
    this.setAccounts(accounts, activeId)
    this.store.set({ sidebarAccountIndex: null })
    const notice = this.accountNotice("ok",
      `✓ Removed "${label}"${purge ? " and purged its saved login" : " (saved login kept on disk)"}`)
    const next = activeId && activeId !== accountId ? activeId : this.s.accounts[0]?.id
    if (wasFocused && next && next !== accountId) {
      await this.switchAccount(next)
    }
    if (!this.s.overlay) this.openAccountsOverview(notice)
    return notice
  }

  /** Merge a background account event into its saved snapshot, when the
   *  event belongs to the chat that snapshot shows. */
  private patchSnapshot(accountId: string, sessionId: string | null | undefined,
                        patch: (snap: Partial<State>) => Partial<State>) {
    const snap = this.snapshots.get(accountId)
    if (!snap) return
    if ((snap.chat?.session_id ?? null) !== (sessionId ?? null)) return
    this.snapshots.set(accountId, { ...snap, ...patch(snap) })
  }

  private snapshot(): Partial<State> {
    const s = this.s
    return {
      connection: s.connection, connectionDetail: s.connectionDetail, vmId: s.vmId,
      identity: s.identity, chat: s.chat, sessions: s.sessions, messages: s.messages,
      draft: s.draft, thinkingSince: s.thinkingSince, awaiting: s.awaiting,
      // Pending is global and scoped by account/chat, not per-snapshot:
      // a send finishing in the background must update the one list.
      quote: s.quote, unread: s.unread, view: s.view,
      sidebarIndex: s.sidebarIndex, sidebarAccountIndex: s.sidebarAccountIndex, feed: s.feed, goals: s.goals, ideas: s.ideas,
      tasks: s.tasks, mail: s.mail, mailThread: s.mailThread, files: s.files,
      selected: s.selected,
    }
  }

  /** Focus another account. Every account stays connected in the background.
   *  `force` re-runs connect + reopen + refresh for the already-focused
   *  account (after a fresh login its transcript/state may be stale). */
  async switchAccount(accountId: string, opts: { force?: boolean; skipConnect?: boolean } = {}) {
    if (accountId === this.s.activeAccountId && this.s.phase === "ready" && !opts.force) return
    const gen = ++this.generation
    this.snapshots.set(this.s.activeAccountId, this.snapshot())
    const saved = this.snapshots.get(accountId)
    const row = this.s.accounts.find((a) => a.id === accountId)
    this.store.set({
      ...(saved ?? {
        connection: row?.connection ?? "connecting", connectionDetail: "",
        vmId: row?.vm_id ?? "", identity: null,
        chat: { session_id: null, title: "main chat" }, sessions: { status: "idle" },
        messages: [], draft: null, thinkingSince: null, awaiting: false,
        pending: [], quote: null, unread: row?.unread ?? 0, view: "chat" as View,
        sidebarIndex: 0, sidebarAccountIndex: null, feed: { status: "idle" }, goals: { status: "idle" },
        ideas: { status: "idle" }, tasks: { status: "idle" }, mail: { status: "idle" },
        mailThread: { status: "idle" }, files: { status: "idle" },
        selected: { chat: 0, feed: 0, goals: 0, ideas: 0, tasks: 0, mail: 0, files: 0, orchestrator: 0 },
      }),
      accounts: this.s.accounts.map((a) => ({ ...a, active: a.id === accountId })),
      activeAccountId: accountId, overlay: null, sidebarPeek: false,
      pending: this.s.pending,
      // Snapshot renders instantly; first visit shows the skeleton
      // instead of a blank transcript while history loads. Either way
      // the sidebar/composer stay interactive (phase stays ready).
      historyLoading: !(saved?.messages?.length),
      ...(this.s.phase === "ready" ? { phase: "ready" as const } : {}),
      focus: (saved?.view ?? "chat") === "chat" ? "composer" : "list",
      ...(opts.skipConnect ? { phase: "ready" as const, connection: "auth_needed" as const } : {}),
    })
    // A fresh account has nothing to connect to yet; waiting for connect
    // (which queues behind other accounts' gateway work) is what made
    // adding an account take minutes to show the sign-in picker.
    if (opts.skipConnect) return
    try {
      const res = await this.bridge.request("connect", { account_id: accountId }, 90_000)
      if (gen !== this.generation) return
      this.noteBuild(res)
      this.setAccounts(res.accounts, accountId)
      this.store.set({
        vmId: res.vm_id ?? this.s.vmId, identity: res.identity ?? this.s.identity,
        connection: res.auth_error ? "auth_needed" : res.connection_error ? "offline" : "online",
        connectionDetail: res.auth_error ?? res.connection_error ?? "",
        phase: "ready",
      })
      const chat = saved?.chat ?? res.chat
      if (saved?.messages?.length && !opts.force) {
        // Transcript already on screen from the snapshot (kept current
        // by background events); refresh history behind it without
        // blanking or blocking the switch.
        void this.openChat(chat, { quiet: true, keepView: true, cached: true })
          .catch((e) => { if (gen === this.generation) this.toast(errText(e), "error") })
      } else {
        await this.openChat(chat, { quiet: true, keepView: true, refresh: opts.force })
        if (gen !== this.generation) return
      }
      this.patchAccount(accountId, { unread: this.s.unread })
      this.refreshSessions()
      void this.refreshAccounts()
      void this.refreshUsage()
      this.startUsageTimer()
      if (res.auth_error) this.askConnect(accountId)
    } catch (e) {
      if (gen !== this.generation) return
      this.toast(`${this.accountLabel(accountId)}: ${errText(e)}`, "error")
    }
  }

  async addAccount(label: string) {
    const clean = label.trim()
    if (!clean) return
    // Show the account immediately; the bridge round-trip can queue
    // behind other accounts and used to leave the sidebar unchanged
    // for minutes, then toast a 30 s timeout for an account that
    // had actually been created.
    const pendingId = `adding:${Date.now()}`
    this.store.set((s) => ({
      accounts: [...s.accounts, {
        id: pendingId, label: clean, status: "unknown" as const,
        connection: "connecting" as const, has_cookies: false,
        unread: 0, approvals: 0, pending_approvals: 0, thinking: false,
        working: false, working_since: null, activity: "connecting" as const,
        activity_label: "connecting", active: false,
      }],
    }))
    this.toast(`Adding account "${clean}"…`, "info")
    const dropPending = () => this.store.set((s) => ({
      accounts: s.accounts.filter((a) => a.id !== pendingId),
    }))
    try {
      const res = await this.bridge.request("account_add", { label: clean }, this.accountTimeoutMs)
      this.setAccounts(res.accounts)
      dropPending()
      this.toast(`Added account "${res.account.label}"`, "success")
      await this.switchAccount(res.account.id, { skipConnect: true })
      void this.askConnect(res.account.id)
    } catch (e) {
      if (e instanceof BridgeError && e.kind === "timeout") {
        await this.refreshAccounts()
        dropPending()
        const created = this.s.accounts.find((a) => a.label === clean && !a.id.startsWith("adding:"))
        if (created) {
          this.toast(`Added account "${created.label}"`, "success")
          await this.switchAccount(created.id, { skipConnect: created.has_cookies === false })
          if (created.has_cookies === false) void this.askConnect(created.id)
          return
        }
        this.toast(`"${clean}" is still being added — it will appear in Accounts shortly.`, "info")
        setTimeout(() => void this.refreshAccounts(), 10_000)
        return
      }
      dropPending()
      this.toast(`Could not add "${clean}": ${errText(e)}`, "error")
    }
  }

  /** Scan Chrome profiles once after boot, in the background: accounts
   *  the user signed in to at muse.ai in any Chrome profile import
   *  themselves, no manual login flow. */
  private autoSyncChrome() {
    if (this.autoSynced) return
    this.autoSynced = true
    void this.syncChromeAccounts({ auto: true })
  }

  /** Detect muse.ai logins in Chrome profiles and import/update the
   *  matching accounts. Manual rescans toast the summary either way;
   *  the boot-time auto scan only speaks up when something changed. */
  async syncChromeAccounts(opts: { auto?: boolean } = {}): Promise<void> {
    if (this.syncPromise) {
      // A manual rescan during the boot auto-scan still gets feedback
      // and its summary, instead of silently joining the background scan.
      if (!opts.auto) this.toast("Scanning Chrome profiles for muse.ai logins…", "info")
      const { sum, error } = await this.syncPromise
      if (!opts.auto) {
        if (error) this.toast(`Chrome scan failed: ${error}`, "error")
        else if (sum) this.toast(chromeSyncText(sum), chromeSyncCount(sum.imported) || chromeSyncCount(sum.updated) ? "success" : "info")
      }
      return
    }
    const run = (async () => {
      this.store.set({ syncBusy: true })
      if (!opts.auto) this.toast("Scanning Chrome profiles for muse.ai logins…", "info")
      try {
        const res = await this.bridge.request("accounts_sync_chrome", {}, this.accountTimeoutMs)
        const before = new Set(this.s.accounts.map((a) => a.id))
        // Never let a scan move focus: active_account_id only names a
        // boot target when there is no usable account yet.
        if (res.accounts?.length) this.setAccounts(res.accounts)
        const sum = res.summary ?? { imported: 0, updated: 0, skipped: 0 }
        const changed = chromeSyncCount(sum.imported) > 0 || chromeSyncCount(sum.updated) > 0
        if (changed || !opts.auto) this.toast(chromeSyncText(sum), changed ? "success" : "info")
        if (changed) {
          void this.refreshUsage()
          this.settleConnectOverlay(sum)
          if (this.s.phase === "auth") {
            const target = res.active_account_id ??
              res.accounts.find((a) => !before.has(a.id))?.id ?? res.accounts[0]?.id
            if (target) await this.boot(target)
          }
        }
        if (!opts.auto && this.s.phase === "ready" && this.s.connection === "auth_needed") {
          const row = this.s.accounts.find((a) => a.id === this.s.activeAccountId)
          if (row && row.has_cookies !== false) {
            await this.switchAccount(this.s.activeAccountId, { force: true })
          }
        }
        return { sum }
      } catch (e) {
        if (!opts.auto) this.toast(`Chrome scan failed: ${errText(e)}`, "error")
        return { sum: null, error: errText(e) }
      } finally {
        this.store.set({ syncBusy: false })
        this.syncPromise = null
      }
    })()
    this.syncPromise = run
    await run
  }

  /** After a Chrome scan, settle an open Connect notice: close it when
   *  its account got a login; when the scan imported a *new* account
   *  instead, the placeholder still has none — say how to remove it. */
  private settleConnectOverlay(sum: ChromeSyncSummary) {
    const overlay = this.s.overlay
    if (overlay?.kind !== "connect") return
    const row = this.s.accounts.find((a) => a.id === overlay.accountId)
    if (row && row.has_cookies !== false) {
      this.store.set({ overlay: null })
    } else if (chromeSyncCount(sum.imported) > 0) {
      this.toast(`"${this.accountLabel(overlay.accountId)}" still has no login — the imported account is separate. Remove this placeholder with ✕ in Accounts.`, "info")
    }
  }

  /** Notice for an account with no usable login: there is no manual
   *  sign-in flow any more — sign in at muse.ai in any Chrome profile
   *  and rescan; the account imports itself. A brand-new account has
   *  no cookies yet, so it is "Connect", not "expired". */
  askConnect(accountId = this.s.activeAccountId) {
    const row = this.s.accounts.find((a) => a.id === accountId)
    const label = this.accountLabel(accountId)
    const fresh = row?.has_cookies === false
    const title = fresh ? `Connect ${label}` : `${label}: muse.ai login expired`
    const overlay = this.s.overlay
    if (overlay?.kind === "connect" && overlay.title === title) return
    this.setOverlay({
      kind: "connect",
      accountId,
      title,
      body: "Sign in at muse.ai in any Chrome profile, then rescan — muse-cli detects the login and imports the account automatically. One Chrome profile per account works best.",
    })
  }

  // ---- /login browser-profile picker -------------------------------------
  // Lists browser profiles (login_profiles), imports the signed-in ones
  // (login_profile_import) and opens the rest for sign-in
  // (login_profile_open), then waits/rescans. A bridge without these
  // methods gets a clear message and the ⟳ Import / /rescan fallback —
  // the sidebar Import button itself is unchanged.

  openLoginPicker(from: "chat" | "orchestrator") {
    this.store.set({
      overlay: { kind: "login" },
      loginPicker: { status: "loading", profiles: [], index: 0, from, waitingKey: null },
    })
    void this.loadLoginProfiles()
  }

  closeLoginPicker() {
    const from = this.s.loginPicker?.from
    this.store.set({
      overlay: null,
      loginPicker: null,
      ...(from === "orchestrator"
        ? { orchRegion: "chat" as const, focus: "composer" as const }
        : { focus: "composer" as const }),
    })
  }

  private setLoginPicker(patch: Partial<LoginPickerState>) {
    const cur = this.s.loginPicker
    if (!cur) return
    this.store.set({ loginPicker: { ...cur, ...patch } })
  }

  async loadLoginProfiles(opts: { keepWaiting?: boolean } = {}): Promise<LoginProfile[]> {
    const cur = this.s.loginPicker
    if (!cur) return []
    if (!opts.keepWaiting) this.setLoginPicker({ status: "loading", error: undefined })
    try {
      const res = await this.bridge.request("login_profiles", {}, this.accountTimeoutMs)
      const profiles = Array.isArray(res.profiles) ? res.profiles : []
      const waiting = this.s.loginPicker?.waitingKey
      this.setLoginPicker({
        profiles,
        index: Math.min(this.s.loginPicker?.index ?? 0, Math.max(0, profiles.length - 1)),
        status: waiting && opts.keepWaiting ? "waiting" : "ready",
        error: undefined,
      })
      return profiles
    } catch (e) {
      const missing = /unknown method/i.test(errText(e))
      this.setLoginPicker({
        status: "error",
        error: missing
          ? "Bridge chưa hỗ trợ login_profiles — dùng ⟳ Import ở sidebar hoặc /rescan để auto-import từ Chrome."
          : `Không đọc được browser profiles: ${errText(e)}`,
      })
      return []
    }
  }

  /** "Mở profile" on a signed-out/offline account: reopen the exact
   *  browser profile its login came from at muse.ai and wait in the
   *  picker (auto-imports once signed in). No recorded source profile
   *  → the picker itself, so the user can find it by name. */
  openAccountProfile(account: Account) {
    const profile = accountLoginProfile(account)
    if (!profile) return this.openLoginPicker("chat")
    if (!this.s.loginPicker) {
      this.store.set({
        overlay: { kind: "login" },
        loginPicker: { status: "waiting", profiles: [profile], index: 0, from: "chat", waitingKey: null },
      })
    }
    void this.pickLoginProfile(profile)
  }

  /** Enter/click on a profile: import when signed in, open + wait when not. */
  async pickLoginProfile(profile: LoginProfile) {
    const view = loginProfileView(profile)
    if (view.loggedIn) return this.importLoginProfile(profile)
    this.setLoginPicker({ status: "waiting", waitingKey: view.key, error: undefined })
    try {
      await this.bridge.request("login_profile_open",
        { browser: view.browser, profile: view.profile, ...(profile.id ? { id: profile.id } : {}) },
        this.accountTimeoutMs)
      this.toast(`Đang chờ đăng nhập muse.ai trong ${view.browserLabel} · ${view.profileName} (${view.profileDir})…`, "info")
    } catch (e) {
      this.setLoginPicker({
        status: "error", waitingKey: null,
        error: /unknown method/i.test(errText(e))
          ? "Bridge chưa hỗ trợ login_profile_open — mở muse.ai trong profile đó, đăng nhập, rồi Rescan (hoặc ⟳ Import)."
          : `Không mở được ${view.browserLabel} · ${view.profileName} (${view.profileDir}): ${errText(e)}`,
      })
    }
  }

  async importLoginProfile(profile: LoginProfile) {
    const view = loginProfileView(profile)
    this.setLoginPicker({ status: "importing", error: undefined })
    try {
      const res = await this.bridge.request("login_profile_import",
        { browser: view.browser, profile: view.profile, ...(profile.id ? { id: profile.id } : {}) },
        this.accountTimeoutMs)
      if (res.accounts?.length) this.setAccounts(res.accounts, res.active_account_id)
      else await this.refreshAccounts()
      const label = res.account?.label || view.accountLabel || view.name
      this.toast(`✓ Đã import ${label} từ ${view.browserLabel} · ${view.profileName} (${view.profileDir})`, "success")
      this.closeLoginPicker()
      void this.refreshUsage()
    } catch (e) {
      this.setLoginPicker({
        status: "error",
        error: /unknown method/i.test(errText(e))
          ? "Bridge chưa hỗ trợ login_profile_import — dùng ⟳ Import ở sidebar hoặc /rescan để auto-import."
          : `Import thất bại: ${errText(e)}`,
      })
    }
  }

  /** Rescan while waiting: re-list; a profile that just signed in imports. */
  async rescanLoginProfiles() {
    const waitingKey = this.s.loginPicker?.waitingKey
    const profiles = await this.loadLoginProfiles({ keepWaiting: !!waitingKey })
    if (!waitingKey) return
    const now = profiles.map(loginProfileView).find((v) => v.key === waitingKey)
    if (now?.loggedIn) {
      this.setLoginPicker({ waitingKey: null })
      await this.importLoginProfile(now.raw)
    } else if (this.s.loginPicker?.status !== "error") {
      this.setLoginPicker({ status: "waiting" })
      this.toast("Chưa thấy đăng nhập muse.ai trong profile đó — đăng nhập xong bấm Rescan.", "info")
    }
  }

  cancelLoginWait() {
    const waitingKey = this.s.loginPicker?.waitingKey
    this.setLoginPicker({ status: "ready", waitingKey: null, error: undefined })
    if (waitingKey) {
      const [browser, ...rest] = waitingKey.split(":")
      // Best effort: older bridges have no cancel method, and the local
      // wait is already over either way.
      void this.bridge.request("login_profile_cancel",
        { browser, profile: rest.join(":") }, 10_000).catch(() => {})
    }
  }

  async refreshSessions() {
    const accountId = this.s.activeAccountId
    this.store.set((s) => ({ sessions: { ...s.sessions, status: s.sessions.data ? "ready" : "loading" } }))
    try {
      const res = await this.request("sessions", { archived: false })
      if (accountId !== this.s.activeAccountId) return
      const idx = res.sessions.findIndex((x) => (x.session_id ?? null) === (this.s.chat.session_id ?? null))
      this.store.set((s) => ({
        sessions: { status: "ready", data: res.sessions, at: Date.now() },
        sidebarIndex: s.focus === "sidebar" ? Math.min(s.sidebarIndex, Math.max(0, res.sessions.length - 1)) : Math.max(0, idx),
      }))
    } catch (e) {
      if (accountId !== this.s.activeAccountId) return
      this.store.set((s) => ({ sessions: { ...s.sessions, status: "error", error: errText(e) } }))
    }
  }

  async openChat(chat: Chat, opts: { quiet?: boolean; keepView?: boolean; refresh?: boolean; cached?: boolean } = {}) {
    if (!chat.session_id) chat = { session_id: null, title: "main chat" }
    const accountId = this.s.activeAccountId
    const same = (chat.session_id ?? null) === (this.s.chat.session_id ?? null) && this.s.messages.length > 0
    const view = opts.keepView ? this.s.view : "chat"
    this.store.set({
      chat,
      historyLoading: !same,
      messages: same ? this.s.messages : [],
      // Pending survives chat switches; Transcript only renders the
      // bubbles scoped to the open account/chat.
      ...(same ? {} : {
        draft: null, thinkingSince: null, quote: null,
        awaiting: this.s.pending.some((p) => !p.failed && p.account_id === accountId &&
          (p.session_id ?? null) === (chat.session_id ?? null)),
      }),
      files: { status: "idle" },
      view,
      focus: view === "chat" ? "composer" : "list",
    })
    try {
      const res = await this.request("open", {
        session_id: chat.session_id, title: chat.title, limit: HISTORY,
        ...(opts.refresh ? { refresh: true } : {}),
        ...(opts.cached ? { cached: true } : {}),
      })
      if (accountId !== this.s.activeAccountId) return
      if ((this.s.chat.session_id ?? null) !== (res.chat.session_id ?? null)) return
      this.store.set((s) => {
        // An echo that landed while we were elsewhere retires its bubble.
        const pending = this.reconcileOnce(s.pending, res.messages, accountId, res.chat.session_id ?? null, true)
        const messages = mergeMessages(s.messages, res.messages)
        const awaiting = pending.some((p) => !p.failed && p.account_id === accountId &&
          (p.session_id ?? null) === (res.chat.session_id ?? null) &&
          !(p.baseline != null && messages.some((m) => m.role === "assistant" &&
            !m.push && !m.widget && m.seq > p.baseline!)))
        return { chat: res.chat, messages, pending, awaiting, historyLoading: false }
      })
      const idx = (this.s.sessions.data ?? []).findIndex((x) => (x.session_id ?? null) === (res.chat.session_id ?? null))
      if (idx >= 0) this.store.set({ sidebarIndex: idx })
      if (!opts.quiet) this.markSeen(res.chat.session_id)
    } catch (e) {
      if (accountId !== this.s.activeAccountId) return
      this.store.set({ historyLoading: false })
      if (e instanceof BridgeError && e.kind === "not_found" && chat.session_id) {
        this.toast(`"${chat.title}" was deleted. Back to your main chat.`, "error")
        await this.openChat({ session_id: null, title: "main chat" })
        this.refreshSessions()
        return
      }
      if (opts.quiet) throw e
      this.toast(errText(e), "error")
    }
  }

  private markSeen(sessionId: string | null) {
    this.store.set((s) => ({
      sessions: s.sessions.data
        ? { ...s.sessions, data: s.sessions.data.map((x) => ((x.session_id ?? null) === (sessionId ?? null) ? { ...x, unread: 0 } : x)) }
        : s.sessions,
    }))
  }

  async loadOlder() {
    const accountId = this.s.activeAccountId
    // Messages are in effective-time order, so the first row is not
    // necessarily the smallest seq; page from the smallest seq held.
    const beforeSeq = this.s.messages.reduce((min, m) => Math.min(min, m.seq), Infinity)
    if (!Number.isFinite(beforeSeq) || this.s.historyLoading) return
    this.store.set({ historyLoading: true })
    try {
      const res = await this.request("history", { limit: HISTORY, before_seq: beforeSeq })
      if (accountId !== this.s.activeAccountId) return
      this.store.set((s) => ({ messages: mergeMessages(s.messages, res.messages), historyLoading: false }))
      if (!res.messages.length) this.toast("That's the beginning of this chat.")
    } catch (e) {
      this.store.set({ historyLoading: false })
      this.toast(errText(e), "error")
    }
  }

  async startVoiceCall() {
    if (this.s.voiceCall !== "idle") return
    const attempt = `v${Date.now()}`
    this.voiceAttempt = attempt
    this.store.set({ voiceCall: "connecting" })
    try {
      await this.request("voice_call_start", { attempt_id: attempt }, 60_000)
    } catch (e) {
      if (e instanceof BridgeError && e.kind === "timeout") {
        if (this.voiceAttempt === attempt) void this.stopVoiceCall()
      } else {
        this.endVoiceCall(attempt)
      }
      if (e instanceof BridgeError && e.kind === "auth") this.askConnect()
      this.toast(errText(e), "error")
    }
  }

  async stopVoiceCall() {
    if (this.s.voiceCall === "idle" || this.s.voiceCall === "ending") return
    const attempt = this.voiceAttempt
    if (!attempt) return
    const before = this.s.voiceCall
    this.store.set({ voiceCall: "ending" })
    try {
      const r = await this.request("voice_call_stop", { attempt_id: attempt }, 15_000)
      // The call may have ended on its own while the request was in flight.
      if (!r.stopping) this.endVoiceCall(attempt)
    } catch (e) {
      if (this.voiceAttempt !== attempt) return
      if (e instanceof BridgeError && e.kind === "bad_request") {
        this.endVoiceCall(attempt)
        return
      }
      // Keep the attempt: the call may still be running, and only it can stop it.
      if (this.store.get().voiceCall === "ending") this.store.set({ voiceCall: before })
      this.toast(errText(e), "error")
    }
  }

  private endVoiceCall(attempt: string | null) {
    if (attempt !== this.voiceAttempt) return
    this.voiceAttempt = null
    this.store.set({ voiceCall: "idle" })
  }

  private onVoiceCall(d: Events["voice_call"]) {
    if (d.attempt_id !== this.voiceAttempt) return
    if (d.state === "connecting" || d.state === "installing" || d.state === "active") {
      // A hang-up already in flight wins: don't flip back to "On call".
      if (this.s.voiceCall !== "ending") this.store.set({ voiceCall: d.state })
      return
    }
    this.endVoiceCall(d.attempt_id)
    if (d.state === "error") {
      if (d.kind === "auth") this.askConnect()
      this.toast(d.message || "The call failed.", "error")
    } else if (d.state === "ended" && d.reason && d.reason !== "hung up") this.toast(`Call ended: ${d.reason}.`, "info")
  }

  /** Send a message; `replyTo` names the message it quotes, if any. */
  send(raw: string, replyTo: string | null = null) {
    return this.sendMessage(raw, replyTo, false)
  }

  sendComposer(raw: string) {
    return this.sendMessage(raw, this.s.quote?.id ?? null, true)
  }

  /** Images staged for the focused account's next message. */
  attachments(accountId = this.s.activeAccountId): Attachment[] {
    return this.s.composerAttachments[accountId] ?? []
  }

  addAttachment(att: Attachment, accountId = this.s.activeAccountId): boolean {
    const rows = this.attachments(accountId)
    if (rows.length >= ATTACH_MAX_COUNT) {
      this.toast(`At most ${ATTACH_MAX_COUNT} images per message`, "error")
      return false
    }
    this.store.set({ composerAttachments: { ...this.s.composerAttachments, [accountId]: [...rows, att] } })
    this.toast(`Attached ${att.filename} — Enter sends it with your message`, "success")
    return true
  }

  removeAttachment(id: string, accountId = this.s.activeAccountId) {
    this.store.set({
      composerAttachments: {
        ...this.s.composerAttachments,
        [accountId]: this.attachments(accountId).filter((a) => a.id !== id),
      },
    })
  }

  /** Ctrl+V / Cmd+V: stage the clipboard image, if there is one. */
  async pasteImage(renderer: unknown) {
    try {
      const att = await readClipboardImage(renderer as never)
      if (!att) {
        this.toast("No image on the clipboard — screenshot first, then Ctrl+V", "error")
        return
      }
      this.addAttachment(att)
    } catch (e) {
      this.toast(errText(e), "error")
    }
  }

  /** A dragged/pasted image file path; false when the paste is plain text. */
  attachPath(path: string): boolean {
    const mime = mimeFromName(path)
    if (!mime) return false
    void (async () => {
      try {
        const { readFile } = await import("node:fs/promises")
        const { homedir } = await import("node:os")
        const full = path.startsWith("~/") ? homedir() + path.slice(1) : path
        const bytes = new Uint8Array(await readFile(full))
        this.addAttachment(attachmentFromBytes(bytes, mime, full.split("/").pop()))
      } catch (e) {
        this.toast(`Could not attach ${path}: ${errText(e)}`, "error")
      }
    })()
    return true
  }

  private async sendMessage(raw: string, replyTo: string | null, fromComposer: boolean,
                            opts: { staged?: Attachment[]; bypassSlash?: boolean } = {}) {
    const text = raw.replace(/\s+$/, "")
    const staged = opts.staged ?? (fromComposer ? this.attachments() : [])
    if (!text.trim() && !staged.length) return
    if (!opts.bypassSlash && text.startsWith("/") && this.runSlash(text)) return
    const accountId = this.s.activeAccountId
    const sessionId = this.s.chat.session_id ?? null
    // No watermark while history is still loading: 0 would pin the
    // bubble above messages that predate the send. The bridge
    // baseline replaces it on resolve either way.
    const afterSeq = this.s.historyLoading
      ? undefined
      : this.s.messages.reduce((max, m) => Math.max(max, m.seq || 0), 0)
    const key = `p${Date.now()}${Math.random()}`
    const atMs = Date.now()
    const wasWorking = !!(this.accountRow(accountId)?.working || this.accountRow(accountId)?.thinking)
    this.store.set((s) => ({
      ...(fromComposer ? { quote: null } : {}),
      pending: [...s.pending, {
        key, text, at_ms: atMs, reply_to: replyTo, attachments: staged,
        account_id: accountId, session_id: sessionId, after_seq: afterSeq,
      }],
      ...(fromComposer && staged.length
        ? { composerAttachments: { ...s.composerAttachments, [accountId]: [] } }
        : {}),
      thinkingSince: atMs,
      awaiting: true,
    }))
    // The row shows working from the send, not from the first draft;
    // an already-working account keeps its original start.
    this.markWorking(accountId, { since: atMs, at: atMs })
    const stillHere = () => this.s.activeAccountId === accountId &&
      (this.s.chat.session_id ?? null) === sessionId
    try {
      const res = await this.bridge.request("send", {
        account_id: accountId,
        text,
        ...(replyTo ? { in_reply_to: replyTo } : {}),
        ...(staged.length
          ? { attachments: staged.map((a) => ({ filename: a.filename, mime_type: a.mime, data_base64: a.dataBase64 })) }
          : {}),
      }, staged.length ? 180_000 : undefined)
      // The bridge confirmed the send: stop saying "Sending…" now,
      // without waiting for the echo. Keep the bubble (marked sent,
      // ordered by baseline) until the echo reconciles it, unless
      // that echo is already in the known transcript.
      const baseline = typeof res?.baseline === "number" ? res.baseline : afterSeq
      const known = stillHere() ? this.s.messages
        : this.snapshots.get(accountId)?.chat?.session_id === sessionId
          ? this.snapshots.get(accountId)?.messages ?? []
          : []
      this.store.set((s) => ({
        pending: this.reconcileOnce(
          s.pending.map((p) => (p.key === key ? { ...p, sent: true, failed: false, baseline } : p)),
          known, accountId, sessionId, true),
      }))
      // Quota moves with the turn; the reply trigger usually lands
      // first and coalesces this into one refresh.
      this.scheduleUsageRefresh(accountId, 25_000)
    } catch (e) {
      let othersWaiting = false
      this.store.set((s) => {
        const pending = s.pending.map((p) => (p.key === key ? { ...p, failed: true, sent: false } : p))
        othersWaiting = pending.some((p) => p.key !== key && !p.failed &&
          p.account_id === accountId && (p.session_id ?? null) === sessionId)
        return {
          pending,
          ...(stillHere() && !othersWaiting ? { thinkingSince: null, awaiting: false } : {}),
        }
      })
      if (!wasWorking && !othersWaiting) this.markIdle(accountId)
      if (e instanceof BridgeError && e.kind === "auth") {
        if (stillHere()) this.askConnect(accountId)
        else this.toast(`${this.accountLabel(accountId)}: sign-in expired`, "error")
      } else if (e instanceof BridgeError && e.kind === "not_found" && stillHere()) {
        this.toast("This chat was deleted. Back to your main chat.", "error")
        await this.openChat({ session_id: null, title: "main chat" })
      } else this.toast(`Not sent: ${errText(e)}`, "error")
    }
  }

  /** The mic button and Ctrl+G: start in Chat, or stop and cancel from anywhere. */
  toggleDictation() {
    if (this.s.dictation !== "idle") return void this.stopDictation()
    if (this.s.view === "chat") void this.startDictation()
  }

  async startDictation() {
    if (this.s.dictation !== "idle") return
    const id = this.recordingId = crypto.randomUUID()
    this.store.set({ dictation: "starting", dictationPartial: "" })
    try {
      await this.request("dictation_start", { recording_id: id }, 15_000)
    } catch (e) {
      if (this.recordingId !== id) return
      this.cancelDictation(id)
      this.toast(errText(e), "error")
    }
  }

  async stopDictation() {
    const id = this.recordingId
    if (!id) return
    if (this.s.dictation !== "recording") return this.cancelDictation(id)
    this.store.set({ dictation: "stopping" })
    try {
      await this.request("dictation_stop", { recording_id: id }, 15_000)
      if (this.recordingId !== id) return
      this.dictationTimer = setTimeout(() => {
        this.cancelDictation(id)
        this.toast("No transcript came back. Try again.", "error")
      }, 35_000)
    } catch (e) {
      if (this.recordingId !== id) return
      this.cancelDictation(id)
      this.toast(errText(e), "error")
    }
  }

  private resetDictation() {
    clearTimeout(this.dictationTimer)
    this.recordingId = null
    this.store.set({ dictation: "idle", dictationPartial: "" })
  }

  private cancelDictation(id: string) {
    this.resetDictation()
    void this.request("dictation_stop", { recording_id: id, cancel: true }, 15_000).catch(() => {})
  }

  private approvalKey(accountId: string | undefined, id: string) {
    return `${accountId ?? this.s.activeAccountId}:${id}`
  }

  isDecided(accountId: string | undefined, id: string): boolean {
    return this.decidedAt.has(this.approvalKey(accountId, id)) ||
      this.s.decidedApprovals.includes(this.approvalKey(accountId, id))
  }

  /** Remember a decided card (auto or manual) so a stale pending list
   *  or needs-you inbox item cannot resurrect it. Ten minutes, like
   *  the backend's own decided memory. */
  private markDecided(accountId: string | undefined, id: string) {
    const now = Date.now()
    for (const [key, at] of this.decidedAt) if (now - at > 600_000) this.decidedAt.delete(key)
    this.decidedAt.set(this.approvalKey(accountId, id), now)
    const keys = [...this.decidedAt.keys()]
    this.store.set((st) => ({
      decidedApprovals: keys,
      approvals: st.approvals.filter((a) =>
        this.approvalKey(a.account_id, a.id) !== this.approvalKey(accountId, id)),
      ...(st.overlay?.kind === "approvals" &&
          st.approvals.every((a) =>
            this.approvalKey(a.account_id, a.id) === this.approvalKey(accountId, id))
        ? { overlay: null } : {}),
    }))
    const acct = accountId ?? this.s.activeAccountId
    this.patchApprovals(acct,
      this.s.approvals.filter((a) => (a.account_id ?? this.s.activeAccountId) === acct).length)
  }

  /** Backend auto-decided a card: drop it everywhere at once and toast
   *  once per burst (count grows in place), never once per card. */
  onAutoApproved(d: Events["auto_approved"]) {
    const accountId = d.account_id ?? this.s.activeAccountId
    const already = this.isDecided(accountId, d.id)
    this.markDecided(accountId, d.id)
    if (already) return // duplicate event: no second toast
    const now = Date.now()
    const label = this.accountLabel(accountId)
    if (this.autoToast && now - this.autoToast.at < 4_000 &&
        this.s.toasts.some((t) => t.id === this.autoToast!.id)) {
      this.autoToast = { ...this.autoToast, count: this.autoToast.count + 1, at: now }
      this.updateToast(this.autoToast.id,
        autoApprovedToastText(d, label, this.autoToast.count), "success")
    } else {
      const id = this.toast(autoApprovedToastText(d, label), "success")
      this.autoToast = { id, count: 1, at: now, accountId }
    }
  }

  private applyApprovals(pending: Approval[], accountId = this.s.activeAccountId, autoOpen = false) {
    const label = this.accountLabel(accountId)
    const tagged = pending
      .filter((a) => !this.isDecided(accountId, a.id))
      .map((a) => ({ ...a, account_id: accountId, account_label: label }))
    const previousIds = new Set(this.s.approvals
      .filter((a) => (a.account_id ?? this.s.activeAccountId) === accountId)
      .map((a) => a.id))
    const fresh = tagged.filter((a) => !previousIds.has(a.id) && !approvalExpired(a))
    this.store.set((s) => {
      const others = s.approvals.filter((a) => (a.account_id ?? s.activeAccountId) !== accountId)
      const previous = new Map(s.approvals.map((a) => [`${a.account_id ?? ""}:${a.id}`, a]))
      const now = Date.now()
      // Keep identity across identical refreshes. A changed card is a new review snapshot.
      const mine = tagged.filter((a) => !approvalExpired(a, now)).map((a) => {
        const old = previous.get(`${accountId}:${a.id}`)
        return old && sameApproval(old, a) ? old : a
      })
      const approvals = [...others, ...mine]
      const next: Partial<State> = { approvals }
      if (s.overlay?.kind === "approvals" && approvals.length === 0) next.overlay = null
      return next
    })
    // A brand-new card for the focused account pops the picker — but
    // only after a refresh lets the backend re-judge auto-approve, so
    // a card it can decide itself is never presented for a manual F2.
    // (The approvals event already comes from the backend's filtered
    // list; the refresh covers policy changes / stale rows racing it.)
    if (autoOpen && fresh.length && !this.s.overlay) void this.openApprovals()
    return fresh
  }

  /** Refresh pending approvals for the given accounts (default: every
   *  account with a waiting card, plus the focused one). Each
   *  `approvals` request makes the backend re-run auto-approve for
   *  that account and return only cards still needing the user.
   *  Resolves true when every refresh landed; failures keep the last
   *  known cards (manual review is never blocked) and toast once. */
  refreshApprovalsFor(accountIds?: string[]): Promise<boolean> {
    if (this.approvalsRefresh) return this.approvalsRefresh
    const ids = [...new Set(accountIds?.length ? accountIds : [
      this.s.activeAccountId,
      ...this.s.approvals.map((a) => a.account_id ?? this.s.activeAccountId),
      ...this.s.accounts.filter((a) => (a.pending_approvals ?? a.approvals ?? 0) > 0).map((a) => a.id),
    ])].filter(Boolean)
    this.store.set({ approvalsRefreshing: true })
    this.approvalsRefresh = (async () => {
      let ok = true
      await Promise.all(ids.map(async (accountId) => {
        try {
          const res = await this.bridge.request("approvals", { account_id: accountId })
          this.noteAutoApproveGlobal(res)
          const pending = (Array.isArray(res.pending) ? res.pending : [])
            .filter((a) => !this.isDecided(accountId, a.id))
          this.patchApprovals(accountId, pending.length)
          this.applyApprovals(pending, accountId)
        } catch (e) {
          ok = false
          this.toast(
            `Could not refresh approvals for ${this.accountLabel(accountId)}: ${errText(e)} — showing last known cards`,
            "error")
        }
      }))
      return ok
    })().finally(() => {
      this.approvalsRefresh = null
      this.store.set({ approvalsRefreshing: false })
    })
    return this.approvalsRefresh
  }

  async refreshApprovals() {
    await this.refreshApprovalsFor()
  }

  /** F2 / ApprovalBar / palette: refresh first (backend re-judges
   *  auto-approve for every account with a card), then open the picker
   *  only if something still needs the user. If the refresh cleared
   *  everything, say so instead of opening an empty picker. A failed
   *  refresh still opens with the last known cards + their reasons. */
  async openApprovals(): Promise<boolean> {
    const had = this.s.approvals.length
    await this.refreshApprovalsFor()
    if (this.s.approvals.length) {
      this.setOverlay({ kind: "approvals" })
      return true
    }
    if (had) {
      this.toast("Không còn approval nào chờ — auto-approve đã tự duyệt hoặc card đã hết hạn", "success")
    }
    return false
  }

  /** Needs-you detail for an approval: same refresh-first rule as F2,
   *  scoped to that card's account. Gone after refresh = it was
   *  auto-approved; do not open a detail for a decided card. */
  async openNeedsApproval(approval: Approval): Promise<boolean> {
    const accountId = approval.account_id ?? this.s.activeAccountId
    await this.refreshApprovalsFor([accountId])
    const live = this.s.approvals.find((a) =>
      a.id === approval.id && (a.account_id ?? this.s.activeAccountId) === accountId)
    if (!live) {
      this.toast("Card này đã được tự duyệt / xử lý — không còn trong Needs You", "success")
      return false
    }
    this.store.set({
      orchNeedsDetail: { kind: "approval", id: live.id, account_id: live.account_id },
    })
    return true
  }

  async decideApproval(a: Approval, option: ApprovalOption) {
    const latest = this.s.approvals.find((x) => x.id === a.id && x.account_id === a.account_id)
    if (!latest || approvalExpired(latest)) {
      this.toast("That approval is no longer waiting.", "info")
      return
    }
    if (latest !== a || !latest.options.some((o) => sameApprovalOption(o, option))) {
      this.toast("That approval changed. Review it again.", "info")
      return
    }
    try {
      await this.bridge.request("approval_decide", {
        account_id: a.account_id ?? this.s.activeAccountId,
        id: a.id, decision: option.kind, revision: a.revision,
        ...(option.scope ? { scope: option.scope } : {}),
      })
      this.markDecided(a.account_id, a.id)
      this.toast(option.kind.startsWith("allow") ? "Approved" : "Denied", "success")
    } catch (e) {
      if (e instanceof BridgeError && e.kind === "not_found") this.toast("That approval is no longer waiting.", "info")
      else this.toast(`Could not answer the approval: ${errText(e)}`, "error")
    }
  }

  retry(key: string) {
    const p = this.s.pending.find((x) => x.key === key)
    if (!p?.failed) return
    // The bubble is only clickable in its own account/chat; never
    // resend it into whichever transcript happens to be open.
    if ((p.account_id ?? this.s.activeAccountId) !== this.s.activeAccountId ||
        (p.session_id ?? null) !== (this.s.chat.session_id ?? null)) return
    this.store.set((s) => ({ pending: s.pending.filter((x) => x.key !== key) }))
    void this.sendMessage(p.text, p.reply_to ?? null, false,
      { staged: p.attachments ?? [], bypassSlash: true })
  }

  /** Open the message picker to quote one message with the next reply. */
  quoteMessage() {
    this.setOverlay({ kind: "quote" })
  }

  /** Arm a quote for the next message; Esc clears it. */
  setQuote(q: Quote | null) {
    if (q) this.store.set({ quote: q, overlay: null, focus: "composer", sidebarPeek: false })
    else this.store.set({ quote: null })
  }

  /** Quote the whole message a selection came from; `seq` names its row. */
  quoteSelection(seq: number): boolean {
    const m = this.s.messages.find((x) => x.seq === seq)
    if (!m?.id) return false
    this.setQuote({ id: m.id, role: m.role })
    return true
  }

  // Slash commands typed in the composer. Returns true when handled.
  runSlash(line: string): boolean {
    const [cmd, ...rest] = line.slice(1).split(/\s+/)
    const arg = rest.join(" ").trim()
    const c = (cmd ?? "").toLowerCase()
    const view = VIEWS.find((v) => v.id === c || v.label.toLowerCase() === c || (c === "email" && v.id === "mail"))
    if (view) {
      this.go(view.id)
      return true
    }
    switch (c) {
      case "new":
        if (arg) this.newChat(arg)
        else this.setOverlay({ kind: "prompt", title: "New chat", placeholder: "What's it about?", initial: "", action: "new_chat" })
        return true
      case "main":
        this.openChat({ session_id: null, title: "main chat" })
        return true
      case "chats":
        this.store.set({ sidebarPeek: true, focus: "sidebar" })
        return true
      case "rename":
        if (!this.s.chat.session_id) {
          this.toast("The main chat can't be renamed.")
          return true
        }
        if (arg) this.sessionOp("rename", this.s.chat.session_id, arg)
        else this.setOverlay({ kind: "prompt", title: "Rename chat", placeholder: "New title", initial: this.s.chat.title, action: "rename" })
        return true
      case "paste-image":
      case "paste":
        void this.pasteImage(null)
        return true
      case "attach": {
        const path = imagePathFromPaste(arg) ?? (arg.startsWith("/") || arg.startsWith("~/") ? arg : null)
        if (path && this.attachPath(path)) return true
        this.toast("Usage: /attach /path/to/image.png — or screenshot, then Ctrl+V", "error")
        return true
      }
      case "login":
        this.openLoginPicker("chat")
        return true
      case "alias": {
        const parsed = parseAliasArg(arg)
        if (!parsed) this.toast("Usage: /alias @old new — rename an account @alias", "error")
        else void this.orchSetAlias(parsed.from, parsed.to)
        return true
      }
      case "sync":
      case "rescan":
        void this.syncChromeAccounts()
        return true
      case "accounts":
        this.openAccountsOverview()
        return true
      case "remove-account": {
        const target = this.findAccount(arg)
        if (target) this.confirmRemoveAccount(target.id)
        else this.toast(`No account "${arg}". Accounts: ${this.s.accounts.map((a, i) => `${i + 1} ${a.label}`).join(" · ")}`)
        return true
      }
      case "auto-approve":
        void this.autoApproveSlash(arg)
        return true
      case "rename-account": {
        const target = this.findAccount(arg)
        if (target) this.promptRenameAccount(target.id)
        else this.toast(`No account "${arg}". Accounts: ${this.s.accounts.map((a, i) => `${i + 1} ${a.label}`).join(" · ")}`)
        return true
      }
      case "account": {
        const rows = this.s.accounts
        const target = rows[Number(arg) - 1] ??
          rows.find((a) => a.id === arg || a.label.toLowerCase() === arg.toLowerCase())
        if (target) void this.switchAccount(target.id)
        else this.toast(`Accounts: ${rows.map((a, i) => `${i + 1} ${a.label}`).join(" · ")}`)
        return true
      }
      case "help":
      case "?":
        this.setOverlay({ kind: "help" })
        return true
      case "quit":
      case "exit":
        this.onQuit()
        return true
      case "history":
        this.loadOlder()
        return true
      case "export":
        void this.exportChat(arg, "chat")
        return true
    }
    return false
  }

  /**
   * `/export [tên] [--format md|json|html]` from either composer.
   * Main chat: no session_id, so the bridge exports the focused
   * account's open chat. Orchestrator chat: the orchestrator account
   * plus its pinned session when known (absent session = the bridge
   * falls back to that account's open chat). Parse errors toast and
   * send nothing. The progress toast stays up until the result
   * rewrites it — a long chat never looks like a hung UI.
   */
  async exportChat(arg: string, source: "chat" | "orchestrator" = "chat"): Promise<boolean> {
    const parsed = parseExportArg(arg)
    if (!parsed.ok) {
      this.toast(parsed.error, "error", { durationMs: 8_000 })
      return false
    }
    let accountId = this.s.activeAccountId
    let sessionId: string | undefined
    if (source === "orchestrator") {
      accountId = this.s.orchChat.data?.account_id
        ?? this.s.orchestrator.data?.orchestrator_account ?? ""
      if (!accountId) {
        this.toast("Chưa chọn orchestrator account — chọn ở panel chat trước khi /export", "error")
        return false
      }
      sessionId = this.s.orchChat.data?.session_id
        ?? this.s.orchestrator.data?.orchestrator_session_id ?? undefined
    }
    const key = `${accountId}:${source === "orchestrator"
      ? sessionId ?? "orchestrator" : this.s.chat.session_id ?? "main"}`
    if (this.exporting.has(key)) {
      this.toast("Đang export chat này rồi — chờ xong đã", "info")
      return false
    }
    this.exporting.add(key)
    const toastId = this.toast(
      source === "orchestrator" ? "Đang export orchestrator chat…" : "Đang export chat…",
      "info", { durationMs: 0 })
    this.exportToasts.set(accountId, toastId)
    try {
      const res = await this.request("export_chat", {
        account_id: accountId,
        ...parsed.value,
        ...(sessionId ? { session_id: sessionId } : {}),
      }, this.exportTimeoutMs)
      const dir = exportDir(res)
      this.updateToast(toastId, exportDoneText(res), "success", {
        // The path is the point; give it time to be read/clicked.
        durationMs: 15_000,
        action: dir ? { label: "Mở thư mục ↗", run: () => this.openPath(dir) } : undefined,
      })
      if (source === "orchestrator") this.orchSystem(exportDoneText(res))
      return true
    } catch (e) {
      const reason = /unknown method/i.test(errText(e))
        ? "bridge chưa hỗ trợ export_chat — cập nhật muse-cli rồi thử lại"
        : errText(e)
      this.updateToast(toastId, `Export thất bại: ${reason}`, "error", { durationMs: 10_000 })
      return false
    } finally {
      this.exporting.delete(key)
      if (this.exportToasts.get(accountId) === toastId) this.exportToasts.delete(accountId)
    }
  }

  async newChat(title?: string) {
    try {
      const res = await this.request("new_chat", { title: title || undefined })
      this.toast(`Started "${res.chat.title}"`, "success")
      await this.openChat(res.chat)
      this.refreshSessions()
    } catch (e) {
      this.toast(errText(e), "error")
    }
  }

  // The chat list never shows archived chats, so an archive is only undoable right away.
  private archived: { sid: string; until: number } | null = null

  canUndo() {
    return !!this.archived && Date.now() < this.archived.until
  }

  async undoArchive() {
    if (!this.canUndo()) return
    const sid = this.archived!.sid
    this.archived = null
    await this.sessionOp("unarchive", sid)
  }

  async sessionOp(op: "rename" | "pin" | "unpin" | "archive" | "unarchive" | "delete", sessionId: string, title?: string) {
    try {
      await this.request("session_op", { op, session_id: sessionId, title })
      const verb = { rename: "Renamed", pin: "Pinned", unpin: "Unpinned", archive: "Archived", unarchive: "Restored", delete: "Deleted" }[op]
      if (op === "archive") {
        this.archived = { sid: sessionId, until: Date.now() + 10_000 }
        this.toast("Archived. Press Ctrl+Z to undo.", "success")
      } else this.toast(verb, "success")
      if ((op === "delete" || op === "archive") && sessionId === this.s.chat.session_id) {
        await this.openChat({ session_id: null, title: "main chat" })
      } else if (op === "rename" && sessionId === this.s.chat.session_id && title) {
        this.store.set((s) => ({ chat: { ...s.chat, title } }))
      }
      this.refreshSessions()
    } catch (e) {
      this.toast(errText(e), "error")
    }
  }

  setOverlay(overlay: Overlay) {
    this.store.set({ overlay })
  }

  go(view: View) {
    this.store.set({ view, focus: view === "chat" ? "composer" : "list", overlay: null })
    // The board is fleet-wide and cheap; entering the tab always refetches
    // (the view then polls while it stays open).
    if (view === "orchestrator") {
      void this.loadOrchestrator(); void this.loadOrchChat()
      // Needs-you must not present a card auto-approve can decide:
      // entering the tab re-judges every waiting card first.
      if (this.s.approvals.length) void this.refreshApprovalsFor()
    }
    else if (view !== "chat") this.loadView(view)
  }

  /** Fetch the orchestrator board. Not scoped to the focused account:
   *  the fleet view must not follow account switches. A failed refresh
   *  keeps the last board on screen and toasts once per error streak. */
  private orchLoading: Promise<void> | null = null

  loadOrchestrator(): Promise<void> {
    // Entering the tab, the 10 s poll and post-action refreshes can
    // overlap; one in-flight fetch serves them all.
    this.orchLoading ??= (async () => {
      const cur = this.s.orchestrator
      this.store.set({ orchestrator: { ...cur, status: "loading" } })
      try {
        const res = await this.bridge.request("orchestrate_board", {})
        this.noteAutoApproveGlobal(res.board)
        this.setAccounts(res.accounts, undefined, res)
        this.store.set({ orchestrator: { status: "ready", data: res.board, at: Date.now() } })
      } catch (e) {
        this.store.set({ orchestrator: { ...cur, status: "error", error: errText(e) } })
        if (cur.status !== "error") this.toast(`Orchestrator: ${errText(e)}`, "error")
      } finally {
        this.orchLoading = null
      }
    })()
    return this.orchLoading
  }

  /** One board mutation; the bridge answers with the fresh board. */
  async orchAction(params: OrchActionParams, done?: string): Promise<boolean> {
    try {
      const res = await this.bridge.request("orchestrate_action", params)
      if (res.board) this.store.set({ orchestrator: { status: "ready", data: res.board, at: Date.now() } })
      else await this.loadOrchestrator()
      if (done) this.toast(done, "success")
      // Keep an open detail view (and the chat, after picking an
      // orchestrator) in step with the mutation.
      if (this.s.orchDetail) void this.loadOrchDetail()
      if (params.action === "set_orchestrator") void this.loadOrchChat()
      return true
    } catch (e) {
      this.toast(`Orchestrator: ${errText(e)}`, "error")
      void this.loadOrchestrator()
      return false
    }
  }

  /** Approve/deny from Needs-You. Refresh first so the backend gets
   *  its auto-approve chance before a manual decision (and a card it
   *  just auto-decided is never decided twice); if the card survives
   *  the refresh, the user's keypress decides the live snapshot with
   *  allow_once/deny exactly like the approvals picker. */
  async orchDecide(a: Approval, allow: boolean) {
    const accountId = a.account_id ?? this.s.activeAccountId
    await this.refreshApprovalsFor([accountId])
    const live = this.s.approvals.find((x) =>
      x.id === a.id && (x.account_id ?? this.s.activeAccountId) === accountId)
    if (!live) {
      this.toast("Card này đã được tự duyệt / xử lý — không cần quyết định nữa", "success")
      void this.loadOrchestrator()
      return
    }
    const option = live.options.find((o) => o.kind === (allow ? "allow_once" : "deny"))
    if (!option) {
      this.toast("That approval needs the full review — press F2.", "info")
      void this.openApprovals()
      return
    }
    await this.decideApproval(live, option)
    void this.loadOrchestrator()
  }

  /** Jump from a worker row into that account's chat. */
  openWorker(accountId: string) {
    if (accountId !== this.s.activeAccountId) void this.switchAccount(accountId)
    this.go("chat")
  }

  /** Open a worker's exact task session: switch account, then that chat. */
  async openWorkerChat(accountId: string, sessionId: string | null, title: string) {
    if (accountId !== this.s.activeAccountId) await this.switchAccount(accountId)
    await this.openChat({ session_id: sessionId, title: title || "main chat" })
  }

  // ---- Orchestrator chat -------------------------------------------------
  // The orchestrator account's own conversation, pinned under the board.
  // Sends are optimistic: the bubble shows at once and retires when the
  // bridge echoes it; while awaiting a reply we poll every 2 s (the tab's
  // 10 s board poll also refreshes the chat, merging around local lines).

  private orchChatLoading: Promise<void> | null = null
  private orchPollTimer: ReturnType<typeof setInterval> | null = null
  private orchLocalSeq = 0

  private orchSystem(text: string) {
    const line: OrchLocalLine = { id: ++this.orchLocalSeq, role: "system", text, at_ms: Date.now() }
    this.store.set((s) => ({ orchChatLocal: [...s.orchChatLocal.slice(-49), line] }))
  }

  /** Drop optimistic bubbles the bridge has echoed; system lines stay. */
  private orchMergeLocal(chat: OrchChat, local: OrchLocalLine[]): OrchLocalLine[] {
    const echoes = chat.messages.filter((m) => m.role === "user")
    const spent = new Set<number>()
    return local.filter((line) => {
      if (line.role === "system") return true
      const echo = echoes.find((m) => !spent.has(m.seq) &&
        ((line.baseline != null && m.seq > line.baseline) ||
          (m.text === line.text && m.at_ms >= line.at_ms - 60_000)))
      if (echo) spent.add(echo.seq)
      return !echo
    })
  }

  loadOrchChat(): Promise<void> {
    this.orchChatLoading ??= (async () => {
      const cur = this.s.orchChat
      if (!cur.data) this.store.set({ orchChat: { ...cur, status: "loading" } })
      try {
        const res = await this.bridge.request("orchestrate_chat", {})
        this.noteAutoApproveGlobal(res.board)
        this.setAccounts(res.accounts, undefined, res)
        const awaiting = this.s.orchAwaiting
        const replied = awaiting?.baseline != null && res.chat.messages.some((m) =>
          m.role === "assistant" && m.final && m.seq > awaiting.baseline!)
        if (replied) this.stopOrchPoll()
        this.store.set((s) => ({
          orchestrator: { status: "ready", data: res.board, at: Date.now() },
          orchChat: { status: "ready", data: res.chat, at: Date.now() },
          orchChatLocal: this.orchMergeLocal(res.chat, s.orchChatLocal),
          ...(replied ? { orchAwaiting: null } : {}),
        }))
      } catch (e) {
        this.store.set({ orchChat: { ...cur, status: "error", error: errText(e) } })
      } finally {
        this.orchChatLoading = null
      }
    })()
    return this.orchChatLoading
  }

  private stopOrchPoll() {
    if (this.orchPollTimer) clearInterval(this.orchPollTimer)
    this.orchPollTimer = null
  }

  private startOrchPoll() {
    this.stopOrchPoll()
    this.orchPollTimer = setInterval(() => {
      const awaiting = this.s.orchAwaiting
      if (!awaiting) return this.stopOrchPoll()
      if (Date.now() - awaiting.since > 120_000) {
        this.stopOrchPoll()
        this.store.set({ orchAwaiting: null })
        this.orchSystem("No reply yet — the orchestrator may still be working; it will show up here.")
        return
      }
      void this.loadOrchChat()
    }, 2_000)
  }

  /** Board summary for /status, as a local system line in the transcript. */
  private orchStatusText(): string {
    const board = this.s.orchestrator.data
    if (!board) return "Board not loaded yet — press r to retry."
    const goals = board.goals
    const pursuing = goals.filter((g) => g.status === "pursuing").length
    const budget = goals.filter((g) => g.status === "budget_limited").length
    const open = board.tasks.filter((t) => !["done", "failed"].includes(t.status))
    const working = open.filter((t) => t.status === "working").length
    const needs = this.s.approvals.length +
      board.inbox.filter((i) => !i.resolved_at).length
    const lines = [
      `Status — ${pursuing} pursuing · ${working} working · ${open.length} open tasks · ${needs} needs you` +
        (budget ? ` · ${budget} budget limited` : "") + (board.paused ? " · PAUSED" : ""),
      ...goals.map((g) => {
        const done = board.tasks.filter((t) => t.goal_id === g.id && t.status === "done").length
        const total = board.tasks.filter((t) => t.goal_id === g.id).length
        return `• ${g.title} (${g.status.replace(/_/g, " ")}, ${done}/${total} tasks)`
      }),
    ]
    return lines.join("\n")
  }

  /** @mention candidates for the orchestrator composer, from live state. */
  orchMentions(): Mention[] {
    const board = this.s.orchestrator.data
    const covered = new Set(this.s.approvals.map((a) => a.id))
    const inbox = (board?.inbox ?? []).filter((i) =>
      !i.resolved_at && !(i.approval_id && covered.has(i.approval_id)) &&
      !(i.approval_id && this.isDecided(i.account_id ?? undefined, i.approval_id)))
    return mentionCandidates(this.s.accounts, board, this.s.approvals, inbox)
  }

  resolveMention(alias: string): Mention | undefined {
    return this.orchMentions().find((m) => m.alias === alias.replace(/^@/, "").toLowerCase())
  }

  /** A board action newer bridges know; older ones reject it as unknown,
   *  and then the same intent goes as a structured chat message instead
   *  of vanishing. Returns true when either path landed. */
  async orchActionOrChat(params: OrchActionParams, fallbackText: string, done?: string): Promise<boolean> {
    try {
      const res = await this.bridge.request("orchestrate_action", params)
      if (res.board) this.store.set({ orchestrator: { status: "ready", data: res.board, at: Date.now() } })
      else await this.loadOrchestrator()
      if (done) this.toast(done, "success")
      void this.loadOrchChat()
      return true
    } catch (e) {
      if (!/unknown action|unknown method/i.test(errText(e))) {
        this.toast(`Orchestrator: ${errText(e)}`, "error")
        return false
      }
      this.orchSystem(`Bridge chưa hỗ trợ ${params.action} — gửi qua chat thay thế.`)
      await this.orchSendWire(fallbackText, fallbackText)
      return true
    }
  }

  /** Reply to one Needs-You item (detail input, or "@n1 …" in chat). */
  async orchReplyNeeds(code: string, body: string): Promise<boolean> {
    const mention = this.resolveMention(code)
    if (!mention || mention.kind !== "needs") {
      const known = this.orchMentions().filter((m) => m.kind === "needs")
        .map((m) => `@${m.alias}`).join(" ")
      this.orchSystem(`Không thấy @${code} trong Needs You${known ? ` (đang có: ${known})` : ""}.`)
      return false
    }
    if (mention.approval_id) {
      this.orchSystem(`@${code} là approval — dùng Approve/Deny trong Needs You (a/d), không trả lời bằng text.`)
      return false
    }
    const ok = await this.orchActionOrChat(
      { action: "reply_inbox", inbox_id: mention.inbox_id, code, text: body },
      `@${code} ${body}`,
      `Đã trả lời @${code}`)
    if (ok) this.orchSystem(`@${code} ← ${body}`)
    return ok
  }

  /** /alias @old new — account, goal or task, whichever @old names. */
  async orchSetAlias(from: string, to: string) {
    const mention = this.resolveMention(from)
    if (!mention || mention.kind === "needs") {
      this.toast(`No @${from} to rename — type @ in the orchestrator chat to see aliases`, "error")
      return
    }
    const params: OrchActionParams = {
      action: "set_alias", kind: mention.kind, alias: to,
      ...(mention.kind === "account" ? { account_id: mention.account_id } : {}),
      ...(mention.kind === "goal" ? { goal_id: mention.goal_id } : {}),
      ...(mention.kind === "task" ? { task_id: mention.task_id } : {}),
    }
    const ok = await this.orchActionOrChat(params,
      `Rename alias @${from} to @${to} (${mention.kind}: ${mention.label}).`,
      `@${from} → @${to}`)
    if (ok) {
      // Optimistic local rename so the UI agrees before the next poll,
      // even when the bridge took the chat fallback path.
      this.store.set((s) => ({
        accounts: mention.kind === "account"
          ? s.accounts.map((a) => a.id === mention.account_id ? { ...a, alias: to } : a)
          : s.accounts,
        orchestrator: s.orchestrator.data ? {
          ...s.orchestrator,
          data: {
            ...s.orchestrator.data,
            goals: s.orchestrator.data.goals.map((g) =>
              mention.kind === "goal" && g.id === mention.goal_id ? { ...g, alias: to } : g),
            tasks: s.orchestrator.data.tasks.map((t) =>
              mention.kind === "task" && t.id === mention.task_id ? { ...t, alias: to } : t),
          },
        } : s.orchestrator,
      }))
      void this.loadOrchestrator()
    }
  }

  /** Send Ask→Goal answers back (question card in chat). */
  async orchAnswerQuestions(
    answers: { question_id?: string; question: string; answer: string }[],
    goalId?: string | null,
  ) {
    const text = answers.map((a) => `Q: ${a.question}\nA: ${a.answer}`).join("\n")
    await this.orchActionOrChat(
      { action: "answer_questions", ...(goalId ? { goal_id: goalId } : {}), answers, text },
      `Answers to your questions:\n${text}`,
      "Đã gửi câu trả lời")
  }

  /** Duyệt / Sửa / Huỷ on a spec card. Duyệt on a proposal spec creates
   *  the goal through the existing proposal path. */
  async orchSpec(kind: "approve" | "edit" | "cancel", spec?: OrchSpec | null, goalId?: string | null) {
    const proposal = this.s.orchChat.data?.proposal
    if (kind === "edit") {
      this.focusOrchChat("/goal sửa spec: ")
      this.orchSystem("Sửa spec: mô tả thay đổi rồi Enter — orchestrator sẽ ra spec mới.")
      return
    }
    if (kind === "approve" && proposal && !goalId) return this.orchProposal(true)
    if (kind === "cancel" && proposal && !goalId) return this.orchProposal(false)
    const action = kind === "approve" ? "approve_spec" : "cancel_spec"
    await this.orchActionOrChat(
      { action, ...(goalId ? { goal_id: goalId } : {}), ...(spec ? { spec } : {}),
        ...(proposal?.hash ? { hash: proposal.hash } : {}) },
      kind === "approve"
        ? `Duyệt spec${goalId ? ` cho goal ${goalId}` : ""} — bắt đầu thực hiện.`
        : `Huỷ spec${goalId ? ` của goal ${goalId}` : ""}.`,
      kind === "approve" ? "Đã duyệt spec" : "Đã huỷ spec")
  }

  /** Send from the orchestrator composer; slash commands stay local. */
  async orchChatSend(text: string) {
    const raw = text.trim()
    if (!raw) return
    // "@n1 <text>" answers that Needs-You item, not the orchestrator.
    const needs = parseNeedsReply(raw)
    if (needs) {
      if (!needs.body) {
        const mention = this.resolveMention(needs.code)
        this.orchSystem(mention
          ? `@${needs.code}: ${mention.label} — gõ "@${needs.code} <nội dung>" để trả lời.`
          : `Không thấy @${needs.code} trong Needs You.`)
        return
      }
      return void this.orchReplyNeeds(needs.code, needs.body)
    }
    const slash = raw.match(/^\/(goal|status|pause|resume|login|alias|export)\b\s*(.*)$/s)
    if (slash) {
      const [, cmd, rest] = slash
      if (cmd === "status") return this.orchSystem(this.orchStatusText())
      if (cmd === "export") { await this.exportChat(rest ?? "", "orchestrator"); return }
      if (cmd === "login") return this.openLoginPicker("orchestrator")
      if (cmd === "alias") {
        const parsed = parseAliasArg(rest ?? "")
        if (!parsed) return this.orchSystem("Usage: /alias @old new — rename an @alias (account, goal, task).")
        return void this.orchSetAlias(parsed.from, parsed.to)
      }
      if (cmd === "pause" || cmd === "resume") {
        const ok = await this.orchAction({ action: cmd === "pause" ? "pause_all" : "resume_all" })
        if (ok) this.orchSystem(cmd === "pause" ? "Orchestration paused (kill switch on)." : "Orchestration resumed.")
        return
      }
      const goal = parseGoalArg(rest ?? "")
      if (!goal.text) return this.orchSystem(
        "Usage: /goal [--fast] [@worker] <description> — --fast skips clarifying questions.")
      // Name tagged workers explicitly so the orchestrator (and the
      // bridge's mention parser) cannot mistake who the goal is for.
      const tagged = goal.aliases
        .map((alias) => this.resolveMention(alias))
        .filter((m): m is Mention => !!m && m.kind === "account")
      const wire = [
        `Propose a goal: ${goal.text}`,
        goal.fast ? "[--fast: skip clarifying questions, fill assumptions yourself]" : "",
        ...tagged.map((m) => `[worker: @${m.alias} ${m.label} (account_id: ${m.account_id})]`),
      ].filter(Boolean).join("\n")
      return this.orchSendWire(wire, raw)
    }
    return this.orchSendWire(raw, raw)
  }

  private async orchSendWire(wire: string, display: string) {
    const bubble: OrchLocalLine = { id: ++this.orchLocalSeq, role: "user", text: display, at_ms: Date.now(), baseline: null }
    this.store.set((s) => ({
      orchChatLocal: [...s.orchChatLocal, bubble],
      orchAwaiting: { baseline: null, since: Date.now() },
    }))
    try {
      const res = await this.bridge.request("orchestrate_chat_send", { text: wire })
      if (res.board) this.store.set({ orchestrator: { status: "ready", data: res.board, at: Date.now() } })
      this.store.set((s) => ({
        orchChatLocal: s.orchChatLocal.map((l) => (l.id === bubble.id ? { ...l, baseline: res.baseline } : l)),
        orchAwaiting: s.orchAwaiting ? { ...s.orchAwaiting, baseline: res.baseline } : s.orchAwaiting,
      }))
      const orchId = this.s.orchestrator.data?.orchestrator_account ?? this.s.orchChat.data?.account_id
      if (orchId) this.scheduleUsageRefresh(orchId, 25_000)
      // One fetch right away (the echo, sometimes the reply), then 2 s polls.
      await this.loadOrchChat()
      if (this.s.orchAwaiting) this.startOrchPoll()
    } catch (e) {
      this.stopOrchPoll()
      this.store.set({ orchAwaiting: null })
      this.orchSystem(`Couldn't send: ${errText(e)}`)
      this.toast(`Orchestrator: ${errText(e)}`, "error")
    }
  }

  /** Create or dismiss the proposal card in the transcript. */
  async orchProposal(create: boolean) {
    const proposal = this.s.orchChat.data?.proposal
    if (!proposal) return
    // Clear the card at once; the chat reload confirms the bridge's state.
    this.store.set((s) => ({
      orchChat: s.orchChat.data
        ? { ...s.orchChat, data: { ...s.orchChat.data, proposal: null } } : s.orchChat,
    }))
    const ok = create
      ? await this.orchAction({ action: "create_goal_proposal", proposal }, `Goal created: “${proposal.goal.title}”`)
      : await this.orchAction({ action: "dismiss_proposal", hash: proposal.hash }, "Proposal dismissed")
    if (!ok) void this.loadOrchChat()
    else void this.loadOrchChat()
  }

  /** Focus the chat composer. Even with no orchestrator picked yet the
   *  composer takes focus (the picker above it is driven with ↑↓ +
   *  Enter on an empty box), so typing @ always offers mentions.
   *  The chat is the center panel, so focusing it leaves any detail. */
  focusOrchChat(seed?: string) {
    this.store.set({
      orchRegion: "chat",
      orchDetail: null,
      orchForm: null,
      orchNeedsDetail: null,
      focus: "composer",
      ...(seed ? { orchComposerSeed: { text: seed, nonce: Date.now() } } : {}),
    })
  }

  async setOrchestrator(accountId: string) {
    const ok = await this.orchAction({ action: "set_orchestrator", account_id: accountId },
      `${this.accountLabel(accountId)} is now the orchestrator`)
    if (ok) this.focusOrchChat()
  }

  // ---- Orchestrator detail views -----------------------------------------

  openOrchDetail(kind: "goal" | "task" | "worker", id: string) {
    this.store.set({ orchDetail: { kind, id }, orchDetailIndex: 0, orchForm: null, focus: "list" })
    void this.loadOrchDetail()
  }

  closeOrchDetail() {
    this.store.set({ orchDetail: null, orchForm: null, focus: "list" })
  }

  async loadOrchDetail() {
    const target = this.s.orchDetail
    if (!target) return
    const cur = this.s.orchDetailData
    const same = cur.data?.kind === target.kind &&
      (cur.data.goal?.id === target.id || cur.data.task?.id === target.id || cur.data.account?.id === target.id)
    this.store.set({ orchDetailData: same ? { ...cur, status: "loading" } : { status: "loading" } })
    try {
      const res = await this.bridge.request("orchestrate_detail", { kind: target.kind, id: target.id })
      if (this.s.orchDetail?.kind !== target.kind || this.s.orchDetail?.id !== target.id) return
      this.noteAutoApproveGlobal(res.board)
      this.setAccounts(res.accounts, undefined, res)
      this.store.set({
        orchestrator: { status: "ready", data: res.board, at: Date.now() },
        orchDetailData: { status: "ready", data: res.detail, at: Date.now() },
      })
    } catch (e) {
      if (this.s.orchDetail?.kind !== target.kind || this.s.orchDetail?.id !== target.id) return
      this.store.set((s) => ({ orchDetailData: { ...s.orchDetailData, status: "error", error: errText(e) } }))
    }
  }

  /** Prompt-overlay outcomes from the task detail view. */
  orchCloseTask(taskId: string, evidence: string) {
    void this.orchAction({ action: "close_task", task_id: taskId, evidence: evidence.trim() || undefined },
      "Task closed with evidence")
  }

  orchSendInstruction(taskId: string, text: string) {
    if (!text.trim()) return
    void this.orchAction({ action: "nudge_task", task_id: taskId, text: text.trim() }, "Instruction sent to worker")
  }

  async loadView(view: View, force = false) {
    if (view === "orchestrator") { await Promise.all([this.loadOrchestrator(), this.loadOrchChat()]); return }
    const accountId = this.s.activeAccountId
    const key = view as Exclude<View, "chat">
    if (view === "chat") return
    const cur = this.s[key] as any
    if (!force && cur.status === "ready" && cur.at && Date.now() - cur.at < 60_000) return
    this.store.set({ [key]: { ...cur, status: "loading" } } as any)
    try {
      let data: any
      if (view === "feed") data = (await this.request("feed", { limit: 50 })).units
      else if (view === "goals") data = (await this.request("goals", {})).goals
      else if (view === "ideas") data = (await this.request("ideas", {})).ideas
      else if (view === "tasks") {
        const [t, r] = await Promise.all([this.request("tasks", {}), this.request("task_runs", { limit: 10 })])
        data = { tasks: t.tasks, runs: r.runs }
      } else if (view === "mail") {
        const m = await this.request("email", {})
        data = { mailbox: m.mailbox, threads: m.threads }
      } else if (view === "files") data = (await this.request("files", { limit: 200 })).files
      if (accountId !== this.s.activeAccountId) return
      this.store.set((s) => {
        const patch: Partial<State> = { [key]: { status: "ready", data, at: Date.now() } } as any
        if (view === "tasks" && s.tasks.data) {
          const oldTasks = sortTasks(s.tasks.data.tasks)
          const oldRuns = s.tasks.data.runs
          const curIdx = Math.min(s.selected.tasks, oldTasks.length + oldRuns.length - 1)
          const newTasks = sortTasks<Task>(data.tasks)
          const newRuns: TaskRun[] = data.runs
          let nextIdx = -1
          if (curIdx >= 0 && curIdx < oldTasks.length) {
            const id = oldTasks[curIdx]?.id
            if (id) nextIdx = newTasks.findIndex((t) => t.id === id)
          } else if (curIdx >= oldTasks.length) {
            const runId = oldRuns[curIdx - oldTasks.length]?.run_id
            if (runId) {
              const ri = newRuns.findIndex((r) => r.run_id === runId)
              if (ri >= 0) nextIdx = newTasks.length + ri
            }
          }
          if (nextIdx >= 0 && nextIdx !== s.selected.tasks) patch.selected = { ...s.selected, tasks: nextIdx }
        }
        return patch
      })
    } catch (e) {
      if (accountId !== this.s.activeAccountId) return
      const off = e instanceof BridgeError && (e.code?.endsWith("_not_enabled") === true || (view === "mail" && e.code === "emailMailboxNotFound"))
      this.store.set({ [key]: { ...cur, status: "error", error: errText(e), off } } as any)
      if (e instanceof BridgeError && e.kind === "auth") this.askConnect()
    }
  }

  async showDetail(title: string, subtitle: string | undefined, load: () => Promise<DetailBody>) {
    this.setOverlay({ kind: "detail", title, subtitle, body: "", loading: true })
    // The overlay object itself is the ticket: a newer detail or a close replaces it.
    const mine = this.s.overlay
    try {
      const body = await load()
      if (this.s.overlay === mine) this.setOverlay({ kind: "detail", title, subtitle, body, loading: false })
    } catch (e) {
      if (this.s.overlay === mine) this.setOverlay({ kind: "detail", title, subtitle, body: `**Couldn't load this.** ${errText(e)}` })
    }
  }

  async react(unit: string, reaction: "like" | "love" | "dislike") {
    const prev = this.s.feed.data?.find((u) => u.id === unit)?.reaction ?? null
    const mark = (r: string | null) =>
      this.store.set((s) => ({
        feed: s.feed.data ? { ...s.feed, data: s.feed.data.map((u) => (u.id === unit ? { ...u, reaction: r } : u)) } : s.feed,
      }))
    mark(reaction)
    try {
      await this.request("feed_react", { unit, reaction })
      this.toast(reaction === "love" ? "Loved it ♥" : reaction === "like" ? "Liked" : "Got it, less like this", "success")
    } catch (e) {
      mark(prev)
      this.toast(errText(e), "error")
    }
  }

  async runIdea(id: string, title: string) {
    try {
      await this.request("idea_exec", { id })
      this.toast(`Your Muse is on it: ${title}`, "success")
      this.go("chat")
    } catch (e) {
      this.toast(errText(e), "error")
    }
  }

  async toggleTask(task: Task) {
    if (task.pausable === false) {
      this.toast("This task can't be paused or resumed.")
      return
    }
    const pause = task.enabled !== false
    const label = task.title || task.id
    try {
      await this.request(pause ? "task_pause" : "task_resume", { id: task.id })
      this.toast(pause ? `Paused ${label}` : `Resumed ${label}`, "success")
      await this.loadView("tasks", true)
    } catch (e) {
      this.toast(errText(e), "error")
    }
  }

  /** Hand a target to the system opener (open / start / xdg-open). */
  private openExternal(target: string): boolean {
    const cmd = process.platform === "darwin" ? ["open", target]
      : process.platform === "win32" ? ["cmd", "/c", "start", "", target]
      : ["xdg-open", target]
    try {
      Bun.spawn(cmd, { stdin: "ignore", stdout: "ignore", stderr: "ignore" })
      return true
    } catch {
      return false
    }
  }

  openUrl(url: string) {
    if (!/^https?:\/\//.test(url)) return
    if (this.openExternal(url)) this.toast("Opened in your browser")
    else this.toast(`Couldn't open a browser: ${url}`, "error")
  }

  /** Open a local folder (the /export result toast's action). Only
   *  absolute paths from the bridge — never a URL or scheme. */
  openPath(dir: string) {
    if (!/^(\/|[a-zA-Z]:[\\/]|\\\\)/.test(dir) || /[\r\n]/.test(dir)) {
      this.toast(`Không mở được thư mục: ${dir}`, "error")
      return
    }
    if (this.openExternal(dir)) this.toast("Đã mở thư mục chứa file export")
    else this.toast(`Không mở được thư mục: ${dir}`, "error")
  }

  async download(path: string) {
    this.toast("Downloading…")
    try {
      const res = await this.request("download", { path }, 300_000)
      const row = res.rows[0]
      if (!row) return
      if (row.error) this.toast(`Download failed: ${row.error}`, "error")
      else if (row.skipped) this.toast(`Already saved: ${row.file}`)
      else this.toast(`Saved ${row.file}`, "success")
    } catch (e) {
      this.toast(errText(e), "error")
    }
  }

  async openMailThread(id: string) {
    this.store.set({ mailThread: { status: "loading", id } })
    try {
      const res = await this.request("email_thread", { id })
      this.store.set({ mailThread: { status: "ready", id, data: res.messages, at: Date.now() } })
    } catch (e) {
      this.store.set({ mailThread: { status: "error", id, error: errText(e) } })
    }
  }

  dispose() {
    for (const t of this.toastTimers.values()) clearTimeout(t)
    this.toastTimers.clear()
    this.stopOrchPoll()
    clearTimeout(this.dictationTimer)
    clearInterval(this.usageTimer)
    for (const t of this.usageRefreshTimers.values()) clearTimeout(t)
    this.usageRefreshTimers.clear()
    this.usageRefreshDue.clear()
    this.usageBackoffUntil.clear()
    this.usageFailureKey.clear()
    for (const u of this.unsubs) u()
  }
}

export function errText(e: unknown): string {
  if (e instanceof Error) return e.message
  return String(e)
}

export function countUnread(d: any): number | null {
  if (typeof d === "number") return d
  if (!d || typeof d !== "object") return null
  for (const k of ["total", "unread", "count", "unread_count"]) if (typeof d[k] === "number") return d[k]
  if (typeof d.counts === "object" && d.counts) {
    return Object.values(d.counts).reduce((a: number, v) => a + (typeof v === "number" ? v : 0), 0)
  }
  return null
}

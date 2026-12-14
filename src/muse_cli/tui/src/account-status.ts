import type { Account, AccountActivity } from "./protocol"

// One place that turns an account row (bridge fields + locally inferred
// thinking/approvals/connection) into what the sidebar, header and
// overview show. Pure functions so the wording is unit-testable.

export type { AccountActivity }

const WORKING_KINDS: ReadonlySet<AccountActivity> = new Set(["working", "tool", "browser"])

export function isWorkingKind(kind: AccountActivity): boolean {
  return WORKING_KINDS.has(kind)
}

/** Braille spinner frames; a working account's status icon cycles
 *  through these instead of sitting on a static dot. */
export const SPINNER_FRAMES = ["⠋", "⠙", "⠹", "⠸", "⠼", "⠴", "⠦", "⠧", "⠇", "⠏"] as const

export function spinnerFrame(tick: number): string {
  const n = SPINNER_FRAMES.length
  return SPINNER_FRAMES[((tick % n) + n) % n]!
}

/** Pending approvals, from either row field the bridge may send. */
export function pendingApprovals(account: Account): number {
  return Math.max(0, account.pending_approvals ?? account.approvals ?? 0)
}

/** The one status an account shows, in the bridge's own priority:
 *  auth/offline/connecting from the connection, then a waiting
 *  approval, then tool/browser, then working, then idle. Plain
 *  thinking (older bridge) reads as working. */
export function accountActivity(account: Account): AccountActivity {
  if (account.connection === "auth_needed" || account.activity === "auth" ||
      (account.status === "signed_out" && account.connection !== "connecting")) return "auth"
  if (account.connection === "offline" || account.activity === "offline") return "offline"
  if (account.connection === "connecting" || account.activity === "connecting") return "connecting"
  if (pendingApprovals(account) > 0 || account.activity === "approval") return "approval"
  if (account.activity === "tool" || account.activity === "browser") return account.activity
  if (account.working || account.thinking || account.activity === "working") return "working"
  if (account.has_cookies === false) return "auth"
  if (account.connection === "online" || account.status === "signed_in" ||
      account.activity === "idle") return "idle"
  return "connecting"
}

/** "45s" / "2m" / "1h05m" / "2d3h" — how long the current work has run. */
export function workingDuration(sinceMs: number | null | undefined, now = Date.now()): string {
  if (!sinceMs || !Number.isFinite(sinceMs)) return ""
  const s = Math.max(0, Math.floor((now - sinceMs) / 1000))
  if (s < 60) return `${s}s`
  const m = Math.floor(s / 60)
  if (m < 60) return `${m}m`
  const h = Math.floor(m / 60)
  // Cap: evidence older than 2h is expired bridge-side, so a longer
  // elapsed is stale data, not a 3-day turn — never display it.
  if (h >= 2) return "2h+"
  return `${h}h${String(m % 60).padStart(2, "0")}m`
}

const BASE_LABEL: Record<AccountActivity, string> = {
  working: "working",
  tool: "running tool",
  browser: "browser task",
  approval: "⚠ approval",
  idle: "idle",
  offline: "offline",
  auth: "sign-in needed",
  connecting: "connecting",
}

// Bridge labels that just restate the kind; anything richer (a tool name,
// "waiting on you") is shown as-is instead of the generic wording.
const GENERIC_LABELS: Record<AccountActivity, string[]> = {
  working: ["working", "thinking", "thinking…"],
  tool: ["tool", "running tool", "using tool"],
  browser: ["browser", "browser task", "browsing"],
  approval: ["approval", "needs approval", "waiting approval", "waiting for approval", "⚠ approval"],
  idle: ["idle", "online"],
  offline: ["offline"],
  auth: ["auth", "sign-in needed", "signed out", "sign in"],
  connecting: ["connecting"],
}

function baseLabel(account: Account, kind: AccountActivity): string {
  const raw = account.activity_label?.trim()
  if (!raw) return BASE_LABEL[kind]
  const lower = raw.toLowerCase()
  if (GENERIC_LABELS[kind].includes(lower)) return BASE_LABEL[kind]
  // A label for a different state than the one we resolved (stale bridge
  // row vs local approval/connection) would contradict the dot; drop it.
  const stale = (Object.keys(GENERIC_LABELS) as AccountActivity[])
    .some((k) => k !== kind && GENERIC_LABELS[k].includes(lower))
  if (stale) return BASE_LABEL[kind]
  return kind === "approval" && !raw.startsWith("⚠") ? `⚠ ${raw}` : raw
}

/** Read-at-a-glance status: "working 2m", "running tool 45s",
 *  "browser task 1m", "⚠ approval", "idle", "offline",
 *  "sign-in needed", "connecting". */
export function accountStatusLabel(account: Account, now = Date.now()): string {
  const kind = accountActivity(account)
  const base = baseLabel(account, kind)
  if (!isWorkingKind(kind)) return base
  const dur = workingDuration(account.working_since, now)
  // A bridge label that already carries its duration stays untouched.
  if (!dur || /\b\d+\s*(s|m|h|d)\b/.test(base)) return base
  return `${base} ${dur}`
}

// One glyph per state for the one-line sidebar row; working kinds
// spin instead (see accountStatusCompact). The full wording stays on
// the overview cards (accountStatusLabel) and in the help overlay.
const COMPACT_ICON: Record<Exclude<AccountActivity, "working" | "tool" | "browser">, string> = {
  approval: "⚠",
  idle: "●",
  offline: "✕",
  auth: "!",
  connecting: "◌",
}

/** Status icon for the sidebar row, replacing the old second status
 *  line: a spinner frame + elapsed time while working ("⠙2m",
 *  "⠹45s" — tool/browser spin too), else "⚠" approval, "●" idle,
 *  "✕" offline, "!" sign-in needed, "◌" connecting. `tick` advances
 *  the spinner; callers tick it only while some account works. */
export function accountStatusCompact(account: Account, now = Date.now(), tick = 0): string {
  const kind = accountActivity(account)
  if (!isWorkingKind(kind)) return COMPACT_ICON[kind as keyof typeof COMPACT_ICON]
  const dur = workingDuration(account.working_since, now)
  return `${spinnerFrame(tick)}${dur}`
}

export type AccountStatusCounts = {
  working: number
  approval: number
  idle: number
  offline: number
  auth: number
  connecting: number
}

export function accountStatusCounts(accounts: Account[]): AccountStatusCounts {
  const counts: AccountStatusCounts = { working: 0, approval: 0, idle: 0, offline: 0, auth: 0, connecting: 0 }
  for (const a of accounts) {
    const kind = accountActivity(a)
    if (isWorkingKind(kind)) counts.working++
    else counts[kind as "approval" | "idle" | "offline" | "auth" | "connecting"]++
  }
  return counts
}

/** Full-word fleet summary for the accounts overview, where there is
 *  room: "2 working · 1 approval · 4 idle" — only non-zero parts,
 *  attention first. All-idle still reads plainly ("4 idle"); no
 *  accounts, "". `short` drops idle/connecting. */
export function accountsStatusSummary(accounts: Account[], opts: { short?: boolean } = {}): string {
  if (!accounts.length) return ""
  const c = accountStatusCounts(accounts)
  const parts: string[] = []
  if (c.working) parts.push(`${c.working} working`)
  if (c.approval) parts.push(`${c.approval} approval${c.approval === 1 ? "" : "s"}`)
  if (c.offline) parts.push(`${c.offline} offline`)
  if (c.auth) parts.push(`${c.auth} sign-in`)
  if (!opts.short && c.connecting) parts.push(`${c.connecting} connecting`)
  if (!opts.short && c.idle) parts.push(`${c.idle} idle`)
  return parts.join(" · ")
}

/** Icon fleet summary for the sidebar/header: "⠋2 · ⚠1 · ●4" —
 *  same counts and order as accountsStatusSummary, one glyph each
 *  (spinner frame for working, ⚠ approval, ✕ offline, ! sign-in,
 *  ◌ connecting, ● idle). `short` (header) drops idle/connecting,
 *  so a quiet fleet shows nothing instead of clutter. */
export function accountsStatusSummaryCompact(
  accounts: Account[],
  opts: { short?: boolean; tick?: number } = {},
): string {
  if (!accounts.length) return ""
  const c = accountStatusCounts(accounts)
  const parts: string[] = []
  if (c.working) parts.push(`${spinnerFrame(opts.tick ?? 0)}${c.working}`)
  if (c.approval) parts.push(`⚠${c.approval}`)
  if (c.offline) parts.push(`✕${c.offline}`)
  if (c.auth) parts.push(`!${c.auth}`)
  if (!opts.short && c.connecting) parts.push(`◌${c.connecting}`)
  if (!opts.short && c.idle) parts.push(`●${c.idle}`)
  return parts.join(" · ")
}

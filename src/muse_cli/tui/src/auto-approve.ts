import type { Account, Approval, OrchInboxItem } from "./protocol"

// Auto-approve display logic, shared by every surface that shows a
// policy or explains why a card still asks. The bridge contract is
// moving (per-account policy today; a global default and an explicit
// reason field may arrive), so every reader here is defensive: unknown
// or absent fields degrade to the per-account policy / a generic
// reason instead of hiding the state — a user who thinks auto-approve
// is on must always be able to see that it is off, and why F2 appeared.

export type AutoApprovePolicy = "off" | "safe" | "all"

export const AUTO_APPROVE_POLICIES: AutoApprovePolicy[] = ["off", "safe", "all"]

/** A policy value off the wire, or undefined for inherit/absent/junk. */
export function parseAutoApprovePolicy(value: unknown): AutoApprovePolicy | undefined {
  if (typeof value !== "string") return undefined
  const v = value.trim().toLowerCase()
  return v === "off" || v === "safe" || v === "all" ? v : undefined
}

/** True when the wire value explicitly says "use the global default". */
function isInherit(value: unknown): boolean {
  return typeof value === "string" &&
    ["inherit", "default", "global", "auto"].includes(value.trim().toLowerCase())
}

const GLOBAL_KEYS = [
  "auto_approve_default",
  "auto_approve_global_default",
  "auto_approve_global",
  "global_auto_approve",
  "global_auto_approve_default",
  "default_auto_approve",
] as const

/**
 * The global default policy, wherever a bridge build chooses to put it:
 * a top-level field on an accounts/connect/board payload, on an account
 * row, or nested under an `auto_approve` object. Undefined = the
 * bridge sends no global default (today's contract).
 */
export function globalAutoApprovePolicy(source: unknown): AutoApprovePolicy | undefined {
  if (!source || typeof source !== "object") return undefined
  const row = source as Record<string, unknown>
  for (const key of GLOBAL_KEYS) {
    const policy = parseAutoApprovePolicy(row[key])
    if (policy) return policy
  }
  const nested = row.auto_approve
  if (nested && typeof nested === "object") {
    const obj = nested as Record<string, unknown>
    for (const key of ["default", "global", "global_default", "policy"]) {
      const policy = parseAutoApprovePolicy(obj[key])
      if (policy) return policy
    }
  }
  // Board payloads may carry it on the board object itself.
  return globalAutoApprovePolicy(row.board) ?? globalAutoApprovePolicy(row.settings)
}

export type AccountPolicy = {
  /** Effective policy the backend will apply to this account's cards. */
  policy: AutoApprovePolicy
  /** The account's own explicit setting, when it has one. */
  explicit?: AutoApprovePolicy
  /** Effective policy came from the global default, not the account. */
  inherited: boolean
  /** Bridge global default, when it sent one. */
  global?: AutoApprovePolicy
  /** Compact badge: "aa:off" / "aa:safe" / "aa:all". */
  badge: string
  /** Badge plus provenance when it matters: "aa:off ⚠ (global: all)". */
  label: string
}

/**
 * One account's effective auto-approve policy. An explicit per-account
 * off/safe/all always wins (and is shown even when a global default
 * disagrees — that mismatch is exactly how "I turned it on but it
 * still asks" happens). Absent/inherit falls back to the global
 * default, then to off.
 */
export function accountAutoApprove(
  account: Account | null | undefined,
  global?: AutoApprovePolicy | null,
): AccountPolicy {
  const row = (account ?? {}) as Record<string, unknown>
  const globalPolicy = global ?? globalAutoApprovePolicy(account) ?? undefined
  // Current bridge: `auto_approve` is the effective policy,
  // `auto_approve_set` the account's own setting (null = unset),
  // `auto_approve_source` "account" | "global_default", and
  // `auto_approve_default` the global default. Older bridges send
  // only `auto_approve` (the explicit policy, absent = off).
  const source = typeof row.auto_approve_source === "string"
    ? row.auto_approve_source : ""
  const hasSetField = "auto_approve_set" in row
  const explicit = hasSetField
    ? parseAutoApprovePolicy(row.auto_approve_set)
    : parseAutoApprovePolicy(row.auto_approve)
  const effective = parseAutoApprovePolicy(row.auto_approve_effective) ??
    parseAutoApprovePolicy(row.effective_auto_approve) ??
    (hasSetField || source ? parseAutoApprovePolicy(row.auto_approve) : undefined)
  const inherited = source === "global_default" ||
    (hasSetField && !explicit) ||
    (!hasSetField && !explicit) ||
    isInherit(row.auto_approve)
  const policy = effective ?? explicit ?? globalPolicy ?? "off"
  const badge = `aa:${policy}`
  const notes: string[] = []
  if (policy === "off") notes.push("⚠ luôn hỏi")
  if (inherited && globalPolicy !== undefined) notes.push("global default")
  else if (policy === "off" && globalPolicy && globalPolicy !== "off")
    notes.push(`global: ${globalPolicy} nhưng account này tắt riêng`)
  return {
    policy,
    explicit,
    inherited,
    global: globalPolicy,
    badge,
    label: notes.length ? `${badge} (${notes.join(" · ")})` : badge,
  }
}

/** "aa:off" etc. for a bare policy value (approval rows, events). */
export function autoApproveBadge(policy: unknown): string {
  return `aa:${parseAutoApprovePolicy(policy) ?? "off"}`
}

type ReasonSource = Partial<Approval> & Partial<OrchInboxItem> & Record<string, unknown>

function firstText(...values: unknown[]): string {
  for (const v of values) if (typeof v === "string" && v.trim()) return v.trim()
  return ""
}

/** Why auto-approve did not decide this card, from the backend's own
 *  reason field under any of its names. "" when it sent none. */
export function backendAutoApproveReason(row: ReasonSource | null | undefined): string {
  if (!row) return ""
  const blocked = row.auto_approve_blocked
  return firstText(
    row.auto_approve_reason,
    row.auto_approve_blocked_reason,
    row.blocked_reason,
    blocked && typeof blocked === "object" ? (blocked as Record<string, unknown>).reason : "",
    typeof blocked === "string" ? blocked : "",
  )
}

function reasonCode(row: ReasonSource): string {
  const blocked = row.auto_approve_blocked
  return firstText(
    row.auto_approve_blocked_code,
    row.auto_approve_code,
    row.blocked_code,
    blocked && typeof blocked === "object" ? (blocked as Record<string, unknown>).code : "",
  ).toLowerCase()
}

const CODE_REASONS: Record<string, string> = {
  policy_off: "auto-approve đang tắt cho account này (aa:off)",
  policy_safe: "aa:safe chỉ tự duyệt card read-only; card này có thể thay đổi dữ liệu",
  allow_always_only: "card chỉ có “always allow”; auto-approve không cấp quyền vĩnh viễn",
  no_allow_once: "card không có lựa chọn allow-once nên auto-approve không tự duyệt được",
  decide_failed: "auto-approve đã thử nhưng quyết định thất bại",
}

/**
 * The reason line shown wherever a card still asks (F2 picker,
 * needs-you list/detail, approval banner/toast). Backend reason wins;
 * otherwise infer from the effective policy + card shape so the card
 * never appears unexplained. Always names the policy and the fix.
 */
export function approvalAutoApproveReason(
  approval: Approval,
  account?: Account | null,
  global?: AutoApprovePolicy | null,
): string {
  const backend = backendAutoApproveReason(approval as ReasonSource)
  const fromAccount = accountAutoApprove(account, global)
  const rowPolicy = parseAutoApprovePolicy(
    (approval as Record<string, unknown>).auto_approve_policy ??
    (approval as Record<string, unknown>).policy)
  const policy = rowPolicy ?? fromAccount.policy
  const who = approval.account_label || account?.label || approval.account_id || ""
  const fix = policy === "off"
    ? `bật: /auto-approve all${who ? ` ${who}` : ""} hoặc /auto-approve all --all-accounts`
    : policy === "safe"
      ? `bật rộng hơn: /auto-approve all${who ? ` ${who}` : ""}`
      : ""
  if (backend) return `${backend} [aa:${policy}]`
  const code = reasonCode(approval as ReasonSource)
  if (code && CODE_REASONS[code]) {
    return `${CODE_REASONS[code]}${fix ? ` — ${fix}` : ""} [aa:${policy}]`
  }
  if (code.startsWith("never")) {
    return `nhóm never-list (${code.replace(/^never_?/, "").replace(/_/g, " ") || "rủi ro cao"}) ` +
      `luôn phải hỏi, kể cả aa:all [aa:${policy}]`
  }
  const risk = firstText(
    (approval as Record<string, unknown>).auto_approve_risk,
    (approval as Record<string, unknown>).risk).toLowerCase()
  if (policy === "off") {
    return `auto-approve đang tắt cho account này — ${fix} [aa:off]`
  }
  if (risk === "never") {
    return `nhóm never-list (tiền/xoá/gửi/credentials/lệnh phá huỷ) luôn phải hỏi, kể cả aa:all [aa:${policy}]`
  }
  if (policy === "safe" && risk && risk !== "safe") {
    return `aa:safe chỉ tự duyệt card read-only; card này không phải read-only — ${fix} [aa:safe]`
  }
  const options = approval.options ?? []
  if (options.length && !options.some((o) => o.kind === "allow_once" || o.kind === "allow")) {
    return `card không có lựa chọn allow-once nên auto-approve không tự duyệt được [aa:${policy}]`
  }
  return `backend chưa tự duyệt card này (aa:${policy}) — kiểm tra /auto-approve; ` +
    `money/delete/send/credentials/destructive luôn phải hỏi`
}

/** Same line for a needs-you inbox item (may have no approval row). */
export function inboxAutoApproveReason(
  item: OrchInboxItem,
  account?: Account | null,
  global?: AutoApprovePolicy | null,
): string {
  const backend = backendAutoApproveReason(item as ReasonSource)
  const policy = accountAutoApprove(account, global).policy
  if (backend) return `${backend} [aa:${policy}]`
  if (item.kind !== "approval" && !item.approval_id) return ""
  const code = reasonCode(item as ReasonSource)
  if (code && CODE_REASONS[code]) return `${CODE_REASONS[code]} [aa:${policy}]`
  if (policy === "off") {
    return `auto-approve đang tắt cho account này — bật: /auto-approve all --all-accounts [aa:off]`
  }
  return `backend chưa tự duyệt card này (aa:${policy}) — money/delete/send/credentials/destructive luôn phải hỏi`
}

/**
 * Every account's policy, for `/auto-approve` with no argument: off
 * accounts first-class and marked, global default when the bridge
 * sends one, and both ways to turn it on.
 */
export function autoApproveStatusText(
  accounts: Account[],
  global?: AutoApprovePolicy | null,
  activeAccountId?: string,
): string {
  const lines: string[] = []
  if (global) lines.push(`Global default (backend): aa:${global} — account chưa đặt riêng sẽ theo mức này`)
  else lines.push("Global default: backend chưa gửi — policy đặt từng account (hoặc bật cho mọi account bằng lệnh global bên dưới).")
  for (const a of accounts) {
    const p = accountAutoApprove(a, global)
    const focused = a.id === activeAccountId ? " (focused)" : ""
    lines.push(`- ${a.label}${focused}: ${p.label}` +
      `${p.inherited ? " [theo global default]" : p.explicit ? " [đặt riêng]" : ""}` +
      `${p.policy === "off" ? " — card nào cũng hỏi F2" : ""}`)
  }
  const off = accounts.filter((a) => accountAutoApprove(a, global).policy === "off")
  if (off.length) lines.push(`⚠ Đang tắt (aa:off): ${off.map((a) => a.label).join(", ")}`)
  lines.push(
    "Bật hết mọi account: /auto-approve all --all-accounts",
    "Bật từng account: /auto-approve all <account>  (safe = chỉ read-only)",
    "Global default + mọi account: /auto-approve global all",
    "Tắt: /auto-approve off <account> · /auto-approve off --all-accounts",
    "Money, delete, send/post, credentials và destructive shell luôn hỏi ở mọi mức.",
  )
  return lines.join("\n")
}

/** One-line summary for the status toast that rides with the detail. */
export function autoApproveStatusSummary(
  accounts: Account[],
  global?: AutoApprovePolicy | null,
  activeAccountId?: string,
): string {
  const focused = accounts.find((a) => a.id === activeAccountId) ?? accounts[0]
  const parts = accounts.map((a) =>
    `${a.label}: ${accountAutoApprove(a, global).badge}` +
    `${accountAutoApprove(a, global).policy === "off" ? " ⚠" : ""}`)
  const head = focused
    ? `Auto-approve for ${focused.label}: ${accountAutoApprove(focused, global).badge}` +
      `${accountAutoApprove(focused, global).policy === "off" ? " ⚠" : ""}`
    : "Auto-approve"
  const rest = parts.filter((p) => !focused || !p.startsWith(`${focused.label}:`))
  return [head, ...rest, global ? `global default aa:${global}` : "",
    "/auto-approve all --all-accounts bật hết"].filter(Boolean).join(" · ")
}

export type AutoApprovedEvent = {
  account_id?: string
  id: string
  action?: string
  title?: string
  risk?: string
  policy?: string
  revision?: number | null
  auto_approve_reason?: string | null
  reason?: string | null
}

/** Toast text for one auto-decision (coalesced by the controller). */
export function autoApprovedToastText(
  event: AutoApprovedEvent,
  accountLabel?: string,
  count = 1,
): string {
  const what = (event.action || event.title || event.id || "approval").trim()
  const who = accountLabel ? ` (${accountLabel})` : ""
  const policy = event.policy ? ` · ${autoApproveBadge(event.policy)}` : ""
  if (count > 1) return `✓ Auto-approved ${count} cards${who} — latest: ${what}${policy}`
  return `✓ Auto-approved: ${what}${who}${policy}`
}

/** The bridge also emits a log line per auto-decision; when the
 *  structured event already toasted, that log must not toast again. */
export function isAutoApprovedLog(text: string): boolean {
  return /^auto-approved\b/i.test(text.trim())
}

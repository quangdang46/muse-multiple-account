import { accountActivity, accountStatusLabel, isWorkingKind, pendingApprovals, spinnerFrame } from "./account-status"
import { accountUsagePercent, meterBar, truncate, width } from "./format"
import { accountAlias, aliasTag } from "./mentions"
import type { Account, OrchestratorBoard } from "./protocol"

// The one-line status strip under the composer: who you are talking
// to, how much quota is left, whether the agent is working, and what
// else needs attention. Pure segment builder so the fitting rules
// (quota > working > reset when narrow) are unit-testable.

export type StatusSegment = {
  key: string
  text: string
  level: "ok" | "warn" | "crit" | "muted" | "stale" | "accent"
  /** Higher survives longer when the line must shrink. */
  priority: number
}

/** Usage older than this (or a failed refresh) reads as stale. The
 *  periodic refresh runs every 5 minutes, so 10 allows one miss. */
export const USAGE_STALE_MS = 10 * 60_000

export function usageStale(account: Account, now = Date.now()): boolean {
  if (!account.usage) return false
  if (account.usage_error) return true
  const checked = account.usage.checked_at
  if (!checked) return false
  const ms = typeof checked === "string" ? Date.parse(checked)
    : checked < 1e12 ? checked * 1000 : checked
  if (!Number.isFinite(ms)) return false
  return now - ms > USAGE_STALE_MS
}

/** "2d 4h" / "5h 12m" / "45m" until the quota resets; "" when the
 *  reset time is unknown or already past (a refresh will tell). */
export function resetIn(resetsAt: number | null | undefined, now = Date.now()): string {
  if (!resetsAt) return ""
  const ms = (resetsAt < 1e12 ? resetsAt * 1000 : resetsAt) - now
  if (ms <= 0) return ""
  const m = Math.floor(ms / 60_000)
  if (m < 60) return `${Math.max(1, m)}m`
  const h = Math.floor(m / 60)
  if (h < 24) return `${h}h ${String(m % 60).padStart(2, "0")}m`
  return `${Math.floor(h / 24)}d ${h % 24}h`
}

function quotaSegment(account: Account, now: number): StatusSegment {
  const pct = accountUsagePercent(account)
  const stale = usageStale(account, now)
  const suffix = stale ? " stale" : ""
  if (pct === null) {
    return { key: "quota", text: `∞ unlimited${suffix}`, level: stale ? "stale" : "ok", priority: 100 }
  }
  if (pct === undefined || !Number.isFinite(pct)) {
    return {
      key: "quota",
      text: account.usage_error ? "quota ?" : "quota …",
      level: "muted", priority: 100,
    }
  }
  const level = stale ? "stale" : pct >= 95 ? "crit" : pct >= 80 ? "warn" : "ok"
  return {
    key: "quota",
    text: `${meterBar(pct, 6)} ${Math.round(pct)}%${suffix}`,
    level, priority: 100,
  }
}

function activitySegment(account: Account, now: number, tick: number): StatusSegment {
  const kind = accountActivity(account)
  const label = accountStatusLabel(account, now)
  if (isWorkingKind(kind)) {
    return { key: "activity", text: `${spinnerFrame(tick)} ${label}`, level: "accent", priority: 90 }
  }
  const icon = { approval: "", idle: "● ", offline: "✕ ", auth: "! ", connecting: "◌ " }[kind as string] ?? ""
  const level = kind === "approval" || kind === "offline" ? "crit"
    : kind === "auth" ? "warn" : "muted"
  return { key: "activity", text: `${icon}${label}`, level, priority: 90 }
}

/** All segments for the focused account, richest first. Fitting to a
 *  width happens in fitStatusSegments. */
export function statusSegments(
  account: Account,
  accounts: Account[],
  board?: OrchestratorBoard | null,
  now = Date.now(),
  tick = 0,
): StatusSegment[] {
  const alias = accountAlias(account, board)
  const tag = aliasTag(alias, account.label)
  const segs: StatusSegment[] = [
    {
      key: "account",
      text: tag ? `${account.label} ${tag}` : account.label,
      level: "accent", priority: 55,
    },
    quotaSegment(account, now),
    activitySegment(account, now, tick),
  ]
  const reset = resetIn(account.usage?.resets_at, now)
  if (reset) segs.push({ key: "reset", text: `reset ${reset}`, level: "muted", priority: 65 })
  if (account.usage?.plan) {
    segs.push({ key: "plan", text: account.usage.plan, level: "muted", priority: 40 })
  }
  const others = accounts.filter((a) => a.id !== account.id)
  const otherUnread = others.reduce((n, a) => n + (a.unread ?? 0), 0)
  const otherApprovals = others.reduce((n, a) => n + pendingApprovals(a), 0)
  if (otherApprovals) {
    segs.push({
      key: "other-approvals",
      text: `⚠${otherApprovals}`,
      level: "crit", priority: 80,
    })
  }
  if (otherUnread) {
    segs.push({
      key: "other-unread",
      text: `✉${otherUnread > 99 ? "99+" : otherUnread}`,
      level: "warn", priority: 50,
    })
  }
  segs.push({
    key: "auto-approve",
    text: `aa:${account.auto_approve ?? "off"}`,
    level: account.auto_approve && account.auto_approve !== "off" ? "warn" : "muted",
    priority: 30,
  })
  return segs
}

const SEP = " · "

/** Shrink to `budget` cells by dropping lowest-priority segments
 *  first (quota and working state go last), then shortening the
 *  account label, then hard-truncating. Display order is kept. */
export function fitStatusSegments(segs: StatusSegment[], budget: number): StatusSegment[] {
  if (budget <= 0) return []
  const total = (list: StatusSegment[]) =>
    list.reduce((n, s) => n + width(s.text), 0) + SEP.length * Math.max(0, list.length - 1)
  let list = [...segs]
  while (list.length > 1 && total(list) > budget) {
    const lowest = Math.min(...list.map((s) => s.priority))
    // Among equals drop the rightmost, so quota (listed early) stays.
    const idx = list.map((s, i) => [s.priority, i] as const)
      .filter(([p]) => p === lowest).at(-1)![1]
    list = list.filter((_, i) => i !== idx)
  }
  if (total(list) > budget) {
    const acct = list.findIndex((s) => s.key === "account")
    if (acct >= 0) {
      const over = total(list) - budget
      const keep = Math.max(4, width(list[acct]!.text) - over)
      list = list.map((s, i) => i === acct ? { ...s, text: truncate(s.text, keep) } : s)
    }
  }
  if (total(list) > budget && list.length === 1) {
    list = [{ ...list[0]!, text: truncate(list[0]!.text, budget) }]
  }
  return list
}

export function statusLineText(segs: StatusSegment[]): string {
  return segs.map((s) => s.text).join(SEP)
}

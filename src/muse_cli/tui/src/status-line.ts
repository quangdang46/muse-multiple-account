import { accountActivity, accountStatusCompact, accountStatusLabel, isWorkingKind, pendingApprovals, spinnerFrame } from "./account-status"
import { accountUsagePercent, hasUsageError, meterBar, truncate, usageErrorShort, width } from "./format"
import { accountAutoApprove, type AutoApprovePolicy } from "./auto-approve"
import { accountAlias } from "./mentions"
import type { Account, OrchestratorBoard } from "./protocol"

// The one-line status strip under the composer: who you are talking
// to, how much quota is left, whether the agent is working, and what
// else needs attention. Pure segment builder so the fitting rules
// (quota > activity > reset > account > approvals when narrow) are
// unit-testable. Every segment carries a short form; fitting shortens
// before it drops, and core segments (quota/activity/reset) drop last.

export type StatusSegment = {
  key: string
  text: string
  /** Intermediate form (quota error keeps its reason, drops the
   *  Ctrl+U hint) tried before `short`. */
  mid?: string
  /** Compact form used before the segment is dropped entirely. */
  short?: string
  level: "ok" | "warn" | "crit" | "muted" | "stale" | "accent"
  /** Higher survives longer when the line must shrink. */
  priority: number
  /** Quota only: known opens the detail on click; loading/error retry. */
  quotaState?: "known" | "loading" | "error"
}

/** Usage older than this (or a failed refresh) reads as stale. The
 *  periodic refresh runs every 5 minutes, so 10 allows one miss. */
export const USAGE_STALE_MS = 10 * 60_000

export function usageStale(account: Account, now = Date.now()): boolean {
  if (hasUsageError(account)) return true
  if (!account.usage) return false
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
    return {
      key: "quota", text: `∞ unlimited${suffix}`, short: "∞",
      level: stale ? "stale" : "ok", priority: 100, quotaState: "known",
    }
  }
  if (pct === undefined || !Number.isFinite(pct)) {
    // Loading and failed are different states: a failure names the
    // short real reason (when the bridge classified it) and the
    // retry key instead of spinning at "…" forever. A known plan
    // with quota_known false is failed/unavailable, not loading —
    // the plan segment beside it carries the fallback. Fitting
    // shortens to bare "quota !" before dropping anything core.
    if (hasUsageError(account)) {
      const reason = usageErrorShort(account)
      return {
        key: "quota",
        text: reason ? `quota ! ${reason} · Ctrl+U` : "quota ! Ctrl+U",
        ...(reason ? { mid: `quota ! ${reason}` } : {}),
        short: "quota !",
        level: "warn", priority: 100, quotaState: "error",
      }
    }
    return {
      key: "quota", text: "quota …", short: "quota …",
      level: "muted", priority: 100, quotaState: "loading",
    }
  }
  const level = stale ? "stale" : pct >= 95 ? "crit" : pct >= 80 ? "warn" : "ok"
  return {
    key: "quota",
    text: `${meterBar(pct, 4)} ${Math.round(pct)}%${suffix}`,
    short: `${Math.round(pct)}%`,
    level, priority: 100, quotaState: "known",
  }
}

function activitySegment(account: Account, now: number, tick: number): StatusSegment {
  const kind = accountActivity(account)
  const label = accountStatusLabel(account, now)
  const short = accountStatusCompact(account, now, tick)
  if (isWorkingKind(kind)) {
    return {
      key: "activity", text: `${spinnerFrame(tick)} ${label}`, short,
      level: "accent", priority: 90,
    }
  }
  const icon = { approval: "", idle: "● ", offline: "✕ ", auth: "! ", connecting: "◌ " }[kind as string] ?? ""
  const level = kind === "approval" || kind === "offline" ? "crit"
    : kind === "auth" ? "warn" : "muted"
  return { key: "activity", text: `${icon}${label}`, short, level, priority: 90 }
}

/** All segments for the focused account, richest first. Fitting to a
 *  width happens in fitStatusSegments. The account segment is just
 *  "@alias" (the label lives in the sidebar/header), or a short label
 *  when the account has no explicit alias. */
export function statusSegments(
  account: Account,
  accounts: Account[],
  board?: OrchestratorBoard | null,
  now = Date.now(),
  tick = 0,
  global?: AutoApprovePolicy | null,
): StatusSegment[] {
  const hasAlias = !!(account.alias || board?.account_aliases?.[account.id])
  const accountText = hasAlias
    ? `@${accountAlias(account, board)}`
    : truncate(account.label || account.id, 12)
  const segs: StatusSegment[] = [
    {
      key: "account", text: accountText, short: truncate(accountText, 8),
      level: "accent", priority: 70,
    },
    quotaSegment(account, now),
    activitySegment(account, now, tick),
  ]
  const reset = resetIn(account.usage?.resets_at, now)
  if (reset) {
    segs.push({
      key: "reset", text: `reset ${reset}`, short: `↻${reset.replace(/ /g, "")}`,
      level: "muted", priority: 80,
    })
  }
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
      level: "crit", priority: 60,
    })
  }
  if (otherUnread) {
    segs.push({
      key: "other-unread",
      text: `✉${otherUnread > 99 ? "99+" : otherUnread}`,
      level: "warn", priority: 50,
    })
  }
  // aa:off is the state that makes F2 appear, so it reads crit (red),
  // not muted; aa:all warn (broad), aa:safe ok. A global default that
  // disagrees with the account is spelled out — that mismatch is how
  // "I turned it on" still asks. Priority stays low: narrow lines
  // drop it before quota/activity, the sidebar badge remains.
  const policy = accountAutoApprove(account, global)
  segs.push({
    key: "auto-approve",
    text: policy.global && policy.global !== policy.policy
      ? `${policy.badge} (global:${policy.global})` : policy.badge,
    short: policy.badge,
    level: policy.policy === "off" ? "crit" : policy.policy === "all" ? "warn" : "ok",
    priority: 30,
  })
  return segs
}

const SEP = " · "

/** Shrink to `budget` cells: first shorten segments (lowest priority
 *  first, quota last), then drop lowest-priority segments — core
 *  quota/activity/reset only drop after everything else — then, if
 *  dropping freed room, restore full forms (highest priority first).
 *  Display order is kept; a lone remaining segment hard-truncates. */
export function fitStatusSegments(segs: StatusSegment[], budget: number): StatusSegment[] {
  if (budget <= 0) return []
  type Item = { seg: StatusSegment; full: string; stage: number }
  let list: Item[] = segs.map((seg) => ({ seg: { ...seg }, full: seg.text, stage: 0 }))
  const total = (items: Item[]) =>
    items.reduce((n, i) => n + width(i.seg.text), 0) + SEP.length * Math.max(0, items.length - 1)
  if (total(list) <= budget) return list.map((i) => i.seg)

  const core = (i: Item) => i.seg.key === "quota" || i.seg.key === "activity" || i.seg.key === "reset"
  // Forms in shrink order: full -> mid -> short. Each pass takes
  // the lowest-priority segment that can still shrink one step, so
  // quota sheds its Ctrl+U hint (mid, reason kept) before the
  // reason itself (short: bare "quota !").
  const forms = (i: Item) => [i.full, i.seg.mid, i.seg.short]
    .filter((x): x is string => !!x)
  const shorten = (items: Item[]) => {
    while (total(list) > budget) {
      const cand = [...items]
        .filter((i) => list.includes(i) && i.stage < forms(i).length - 1 &&
          width(forms(i)[i.stage + 1]!) < width(i.seg.text))
        .sort((a, b) => a.seg.priority - b.seg.priority)[0]
      if (!cand) break
      cand.stage++
      cand.seg = { ...cand.seg, text: forms(cand)[cand.stage]! }
    }
  }
  const dropLowest = (items: Item[]) => {
    const lowest = Math.min(...items.map((i) => i.seg.priority))
    const idx = list.map((i, n) => [i, n] as const)
      .filter(([i]) => items.includes(i) && i.seg.priority === lowest).at(-1)![1]
    list = list.filter((_, n) => n !== idx)
  }
  // Non-core segments shorten, then drop (aa/plan/unread/approvals/
  // account, lowest priority first), before any core segment gives
  // up its full form.
  shorten(list.filter((i) => !core(i)))
  while (total(list) > budget && list.some((i) => !core(i))) {
    dropLowest(list.filter((i) => !core(i)))
  }
  // Core segments shorten (reset, then activity, then quota) before
  // any of them drops; dropping goes reset, activity, quota last.
  shorten(list.filter(core))
  while (list.length > 1 && total(list) > budget) dropLowest(list)
  // Dropping may have freed enough room for a fuller core segment:
  // restore highest priority first, full form before mid.
  for (const item of [...list].sort((a, b) => b.seg.priority - a.seg.priority)) {
    while (item.stage > 0) {
      const fuller = forms(item)[item.stage - 1]!
      if (total(list) - width(item.seg.text) + width(fuller) > budget) break
      item.stage--
      item.seg = { ...item.seg, text: fuller }
    }
  }
  if (total(list) > budget && list.length === 1) {
    list = [{ ...list[0]!, seg: { ...list[0]!.seg, text: truncate(list[0]!.seg.text, budget) } }]
  }
  return list.map((i) => i.seg)
}

export function statusLineText(segs: StatusSegment[]): string {
  return segs.map((s) => s.text).join(SEP)
}

/** Rendered width of a `<Kbd k label dim />` hint. */
export function kbdWidth(key: string, label = ""): number {
  return width(key) + (label ? 1 + width(label) : 0)
}

export type FooterHints = {
  /** Cells left for the status line after padding, gaps and hints. */
  budget: number
  showCall: boolean
  callText: string
  callLabel: boolean
  hangupLabel: boolean
  paletteLabel: string
  showTab: boolean
  tabLabel: boolean
  f1Label: boolean
  approvalsLabel: boolean
}

/** Footer layout for a row `width` cells wide: key hints yield before
 *  the status line does. With a status line shown, below ~130 cells
 *  hint labels hide (phone icon only, bare Ctrl+K / F1 keys) and
 *  below ~100 the call and Tab hints hide entirely, so quota and
 *  activity are never truncated while a hint label remains. The
 *  budget reserves the hints' actual rendered widths, padding and
 *  gaps included. `extraWidths` are contextual hints the caller
 *  already decided to show (send/quote/panel keys). */
export function footerHints(widthCells: number, opts: {
  showStatus: boolean
  chat: boolean
  callActive: boolean
  callEnding?: boolean
  callText: string
  approvals: number
  tabAvailable: boolean
  tabLabelText: string
  gap: number
  extraWidths?: number[]
}): FooterHints {
  const w = widthCells
  const labelled = opts.showStatus ? w >= 130 : w >= 54
  const showCall = opts.callActive || (opts.chat && (!opts.showStatus || w >= 100))
  const hints: FooterHints = {
    budget: 0,
    showCall,
    callText: opts.callActive ? opts.callText : labelled ? "📞 Call Muse" : "📞",
    callLabel: labelled,
    hangupLabel: labelled,
    paletteLabel: w >= 150 ? "Command palette" : labelled ? "Palette" : "",
    showTab: opts.tabAvailable && (!opts.showStatus || w >= 100),
    tabLabel: labelled,
    f1Label: labelled,
    approvalsLabel: labelled,
  }
  if (!opts.showStatus) return hints
  const extra = opts.extraWidths ?? []
  let reserved = 4 // paddingX={2}
  let children = 1 + extra.length + 1 // status + extras + spacer
  reserved += extra.reduce((n, x) => n + x, 0)
  if (showCall) {
    children++
    // Call text + inner gap + Ctrl+T (+ hang-up label while on a call).
    reserved += width(hints.callText) + (opts.callEnding ? 0 : 1 + kbdWidth("Ctrl+T",
      opts.callActive && hints.hangupLabel ? "Hang up" : ""))
  }
  if (opts.approvals) {
    children++
    reserved += kbdWidth("F2", hints.approvalsLabel
      ? `${opts.approvals} approval${opts.approvals === 1 ? "" : "s"}` : "")
  }
  children++ // Ctrl+K
  reserved += kbdWidth("Ctrl+K", hints.paletteLabel)
  if (hints.showTab) {
    children++
    reserved += kbdWidth("Tab", hints.tabLabel ? opts.tabLabelText : "")
  }
  children++ // F1
  reserved += kbdWidth("F1", hints.f1Label ? "Help" : "")
  reserved += opts.gap * Math.max(0, children - 1)
  hints.budget = Math.max(0, w - reserved)
  return hints
}

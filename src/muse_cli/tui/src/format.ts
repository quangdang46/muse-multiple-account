import type { Account, AccountUsage, Message } from "./protocol"

const graphemes = new Intl.Segmenter()

export function width(s: string): number {
  return Bun.stringWidth(s)
}

// Cut to at most n display cells, with an ellipsis on the clipped side.
export function truncate(s: string, n: number, keepEnd = false): string {
  if (n <= 0) return ""
  if (keepEnd) {
    const segments = graphemes.segment(s)
    let start = s.length
    let ellipsisStart = start
    let cells = 0
    while (start > 0) {
      const { segment, index } = segments.containing(start - 1)!
      cells += width(segment)
      if (cells > n) return "…" + s.slice(ellipsisStart)
      start = index
      if (cells < n) ellipsisStart = start
    }
    return s
  }
  if (width(s) <= n) return s
  let out = ""
  for (const ch of s) {
    if (width(out + ch) > n - 1) break
    out += ch
  }
  return out + "…"
}

/** The visible slice around `sel` for a scrolling list. */
export function windowOf<T>(list: T[], sel: number, max: number): { start: number; view: T[] } {
  const start = Math.max(0, Math.min(sel - Math.floor(max / 2), list.length - max))
  return { start, view: list.slice(start, start + max) }
}

export function truncateTitle(s: string, n: number, keepEnd = false): string {
  if (width(s) <= n) return s
  const words = s.split(/\s+/)
  if (keepEnd && words.length > 1) {
    let tail = words.pop()!
    while (words.length > 1 && width(`${words.at(-1)} ${tail}`) <= n / 2) tail = `${words.pop()} ${tail}`
    if (width(tail) < n / 2 + 1) return `${truncateTitle(words.join(" "), n - width(tail) - 2).replace(/…$/, "")}… ${tail}`
  }
  const clipped = truncate(s, n)
  const prefix = clipped.slice(0, -1)
  if (/\s/.test(s[prefix.length] ?? "")) return `${prefix.trimEnd()}…`
  return prefix.replace(/\s+\S*$/, "").trimEnd() + "…"
}

export function padEnd(s: string, n: number): string {
  const w = width(s)
  return w >= n ? s : s + " ".repeat(n - w)
}

/** The first line with visible text, trimmed; "" when there is none. */
export function firstLine(s: string): string {
  let at = 0
  while (at <= s.length) {
    const nl = s.indexOf("\n", at)
    const end = nl < 0 ? s.length : nl
    const line = s.slice(at, end).trim()
    if (line) return line
    if (nl < 0) break
    at = nl + 1
  }
  return ""
}

export function quotePreview(m?: Message): string {
  if (!m) return ""
  const file = m.files[0]
  return firstLine(m.text) || (file ? firstLine(file.label ?? "") || fileName(file.path) : "")
}

export function oneLine(s: string): string {
  return s
    .replace(/[`*_#>]+/g, "")
    .replace(/\[([^\]]+)\]\([^)]+\)/g, "$1")
    .replace(/\s+/g, " ")
    .trim()
}

export function host(url: string): string {
  try {
    return new URL(url).host.replace(/^www\./, "")
  } catch {
    return url
  }
}

export function clock(ms: number): string {
  if (!ms) return ""
  const d = new Date(ms)
  return d.toLocaleTimeString([], { hour: "numeric", minute: "2-digit" })
}

export function dayLabel(ms: number, now = Date.now()): string {
  const d = new Date(ms)
  const today = new Date(now)
  const start = (x: Date) => new Date(x.getFullYear(), x.getMonth(), x.getDate()).getTime()
  const diff = Math.round((start(today) - start(d)) / 86_400_000)
  if (diff === 0) return "Today"
  if (diff === 1) return "Yesterday"
  if (diff < 7) return d.toLocaleDateString([], { weekday: "long" })
  return d.toLocaleDateString([], { month: "short", day: "numeric", year: d.getFullYear() === today.getFullYear() ? undefined : "numeric" })
}

export function ago(ms: number, now = Date.now()): string {
  if (!ms) return ""
  const s = Math.max(0, Math.round((now - ms) / 1000))
  if (s < 45) return "now"
  const m = Math.round(s / 60)
  if (m < 60) return `${m}m`
  const h = Math.round(m / 60)
  if (h < 24) return `${h}h`
  const d = Math.round(h / 24)
  if (d < 7) return `${d}d`
  const w = Math.round(d / 7)
  if (w < 5) return `${w}w`
  return new Date(ms).toLocaleDateString([], { month: "short", day: "numeric" })
}

// Server dates arrive as "2026-11-08 12:09" (local) or ISO. Unknown shapes pass through.
export function parseDate(s?: string | null): number | null {
  if (!s) return null
  const m = /^(\d{4}-\d{2}-\d{2})(?:[ T](\d{2}:\d{2}(?::\d{2})?)(.*))?$/.exec(s.trim())
  if (!m) return null
  const ms = new Date(`${m[1]}T${m[2] ?? "00:00"}${m[3] ?? ""}`).getTime()
  return Number.isNaN(ms) ? null : ms
}

// "9:00 AM" today, "Tomorrow 9:00 AM", "Nov 9, 9:00 AM"; short drops the time off today.
export function when(s?: string | null, now = Date.now(), short = false): string {
  const ms = parseDate(s)
  if (ms === null) return s ?? ""
  const d = new Date(ms)
  const today = new Date(now)
  const start = (x: Date) => new Date(x.getFullYear(), x.getMonth(), x.getDate()).getTime()
  const diff = Math.round((start(d) - start(today)) / 86_400_000)
  const time = /\d{2}:\d{2}/.test(s!) ? clock(ms) : ""
  if (diff === 0) return time || "Today"
  const name =
    diff === 1 ? "Tomorrow"
    : diff === -1 ? "Yesterday"
    : d.toLocaleDateString([], { month: "short", day: "numeric", year: d.getFullYear() === today.getFullYear() ? undefined : "numeric" })
  return short || !time ? name : `${name}, ${time}`
}

const UNIT: Record<string, string> = { s: "second", m: "minute", h: "hour", d: "day", w: "week" }

function wallClock(hms: string): string {
  const m = /^(\d{1,2}):(\d{2})/.exec(hms)
  return m ? clock(new Date(2000, 0, 1, +m[1]!, +m[2]!).getTime()) : ""
}

// Task schedule keys: "interval@6h", "daily@08:39:00", "runonce@2026-10-15T10:00:00".
export function cadence(key?: string | null, now = Date.now()): string {
  if (!key) return ""
  const at = key.indexOf("@")
  const kind = at < 0 ? key : key.slice(0, at)
  const arg = at < 0 ? "" : key.slice(at + 1)
  if (kind === "interval") {
    const m = /^(\d+)([smhdw])$/.exec(arg)
    if (m && UNIT[m[2]!]) return +m[1]! === 1 ? `Every ${UNIT[m[2]!]}` : `Every ${m[1]} ${UNIT[m[2]!]}s`
  }
  if (kind === "daily" && wallClock(arg)) return `Daily at ${wallClock(arg)}`
  if (kind === "runonce") {
    const d = when(arg, now)
    return d && d !== arg ? `Once, ${d}` : "Once"
  }
  return key
}

// "New York time" when a task runs on another clock than this machine's.
export function zone(tz?: string | null): string {
  if (!tz || tz === "UTC") return ""
  const local = Intl.DateTimeFormat().resolvedOptions().timeZone
  if (tz === local) return ""
  return `${(tz.split("/").pop() ?? tz).replace(/_/g, " ")} time`
}

export function plural(n: number, word: string): string {
  return `${n} ${word}${n === 1 ? "" : "s"}`
}

export function bytes(n?: number): string {
  if (!n && n !== 0) return ""
  if (n < 1024) return `${n} B`
  if (n < 1024 * 1024) return `${(n / 1024).toFixed(0)} KB`
  return `${(n / 1024 / 1024).toFixed(1)} MB`
}

export function fileName(path: string): string {
  let clean = path.split("?")[0] ?? path
  try {
    clean = decodeURIComponent(clean)
  } catch {
    // A stray % is not an escape; show the path as it is.
  }
  clean = clean.replace(/\/+$/, "")
  return clean.slice(clean.lastIndexOf("/") + 1) || "file"
}

// Subsequence match with bonuses for word starts and adjacency. -1 = no match.
export function fuzzyScore(query: string, target: string): number {
  const q = query.toLowerCase().trim()
  if (!q) return 0
  const t = target.toLowerCase()
  if (t.includes(q)) return 1000 - t.indexOf(q) * 2 - t.length * 0.1
  let score = 0
  let ti = 0
  let prev = -2
  for (const ch of q) {
    if (ch === " ") continue
    const found = t.indexOf(ch, ti)
    if (found < 0) return -1
    score += found === prev + 1 ? 8 : 1
    if (found === 0 || /[\s\-_/]/.test(t[found - 1] ?? "")) score += 6
    prev = found
    ti = found + 1
  }
  return score - t.length * 0.05
}

// Running tasks first, soonest next; then paused ones in server order.
export function sortTasks<T extends { enabled?: boolean; next_run?: string | null }>(tasks: T[]): T[] {
  const next = (t: T) => (t.enabled === false ? Infinity : parseDate(t.next_run) ?? Number.MAX_SAFE_INTEGER)
  return tasks
    .map((t, i) => ({ t, i }))
    .sort((a, b) => next(a.t) - next(b.t) || a.i - b.i)
    .map((x) => x.t)
}

/** "28%" for a quota badge, "∞" when unlimited, "" when unknown. */
export function usageBadge(usage?: AccountUsage | null): string {
  if (!usage || usage.quota_known === false) return ""
  if (usage.percent_used === null) return "∞"
  if (usage.percent_used === undefined) return ""
  return `${Math.round(usage.percent_used)}%`
}

export function usageLevel(usage?: AccountUsage | null): "ok" | "warn" | "crit" | "unlimited" | "unknown" {
  if (!usage || usage.quota_known === false) return "unknown"
  const pct = usage.percent_used
  if (pct === null) return "unlimited"
  if (pct === undefined) return "unknown"
  if (pct >= 95) return "crit"
  if (pct >= 80) return "warn"
  return "ok"
}

/** One-line plan/reset summary under the focused account, "" when unknown. */
export function usageSummary(usage?: AccountUsage | null): string {
  if (!usage) return ""
  const parts: string[] = []
  if (usage.plan) parts.push(usage.plan)
  if (usage.percent_used === null && usage.quota_known !== false) parts.push("unlimited")
  else if (usage.period_label && typeof usage.percent_used === "number") parts.push(`${Math.round(usage.percent_used)}% ${usage.period_label}`)
  if (usage.resets_at) parts.push(`resets ${dayLabel(usage.resets_at * 1000)}`)
  return parts.join(" · ")
}

/** Turn a raw backend/gateway error into one readable line with the
 *  next step. Raw payloads (JSON bodies, stack-ish text) never reach
 *  the card: a gateway 400 reads as "phiên đăng nhập có thể đã hết
 *  hiệu lực — mở profile đăng nhập lại rồi Rescan", not a blob.
 *  `context` = "connection" (offline/auth) or "usage". */
export function humanizeError(
  raw: string | null | undefined,
  context: "connection" | "usage" = "connection",
  code?: string | null, status?: number | null,
): string {
  let text = (raw ?? "").trim()
  const original = text
  let http = typeof status === "number" && status > 0 ? status : undefined
  let errCode = (code ?? "").trim()
  // Pull message/code/status out of a JSON payload instead of showing it.
  const jsonStart = text.indexOf("{")
  if (jsonStart >= 0) {
    try {
      const body = JSON.parse(text.slice(jsonStart))
      const err = (body && typeof body === "object" && "error" in body) ? body.error : body
      if (err && typeof err === "object") {
        if (typeof err.message === "string" && err.message.trim()) text = err.message.trim()
        if (!errCode && typeof err.code === "string") errCode = err.code
        if (!http && typeof err.status === "number") http = err.status
      }
    } catch { /* not JSON: fall through to pattern matching */ }
  }
  if (!http) {
    const m = original.match(/\b(?:gateway|http|status|error)?\s*[:#]?\s*(400|401|403|404|408|409|429|500|502|503|504)\b/i)
      ?? text.match(/\b(400|401|403|404|408|409|429|500|502|503|504)\b/)
    if (m) http = Number(m[1])
  }
  const low = `${original} ${text} ${errCode}`.toLowerCase()
  const usage = context === "usage"
  const relogin = "mở profile để đăng nhập lại rồi Rescan"
  if (/no cookies|no login|not connected|signed[ _-]?out|unauthenticated|unauthorized|invalid.*(cookie|session|token)|session.*(expired|invalid)|login.*expired|auth/.test(low) || http === 401 || http === 403) {
    return usage
      ? `Không đọc được usage: phiên đăng nhập hết hiệu lực — ${relogin}`
      : `Phiên đăng nhập hết hiệu lực${http ? ` (${http})` : ""} — ${relogin}`
  }
  if (http === 400) {
    return usage
      ? `Không đọc được usage: gateway từ chối yêu cầu (400), phiên đăng nhập có thể đã hết hiệu lực — ${relogin}`
      : `Gateway từ chối yêu cầu (400) — phiên đăng nhập có thể đã hết hiệu lực; ${relogin}`
  }
  if (http === 429 || /rate.?limit|too many/.test(low)) {
    return usage
      ? "Không đọc được usage: bị giới hạn tần suất (429) — chờ một lát rồi Ctrl+U thử lại"
      : "Bị giới hạn tần suất (429) — chờ một lát, app sẽ tự thử lại"
  }
  if ((http && http >= 500) || /gateway|upstream|bad gateway|service unavailable/.test(low)) {
    return usage
      ? `Không đọc được usage: máy chủ/gateway lỗi${http ? ` (${http})` : ""} — Ctrl+U thử lại sau`
      : `Máy chủ/gateway đang lỗi${http ? ` (${http})` : ""} — app sẽ tự thử lại; nếu kéo dài, ${relogin}`
  }
  if (/timed? ?out|timeout|econnreset|econnrefused|enotfound|network|offline|fetch failed|socket|dns/.test(low)) {
    return usage
      ? "Không đọc được usage: lỗi mạng/timeout — kiểm tra kết nối rồi Ctrl+U thử lại"
      : "Lỗi mạng/timeout khi kết nối — kiểm tra mạng; app sẽ tự thử lại"
  }
  if (!text) {
    return usage
      ? "Usage chưa khả dụng — Ctrl+U để thử lại, hoặc mở profile đăng nhập lại rồi Rescan"
      : `Không kết nối được — ${relogin}`
  }
  // Short, human backend message: keep it, capped. Anything long or
  // payload-shaped collapses to the generic line.
  const clean = text.replace(/\s+/g, " ").trim()
  if (clean.length <= 140 && !/[{}<>]/.test(clean)) {
    return usage ? `Không đọc được usage: ${clean}` : clean
  }
  return usage
    ? `Usage chưa khả dụng${http ? ` (${http})` : ""} — Ctrl+U thử lại, hoặc ${relogin}`
    : `Không kết nối được${http ? ` (${http})` : ""} — ${relogin}`
}

/** Human usage-error line for an account row ("" when none). */
export function accountUsageError(account: Account): string {
  if (!account.usage_error && !account.usage_error_code && !account.usage_error_status) return ""
  return humanizeError(account.usage_error, "usage",
    account.usage_error_code, account.usage_error_status)
}

/** Markdown body for the per-account usage detail overlay. */
export function usageDetail(account: Account): string {
  const u = account.usage
  if (!u) {
    return account.usage_error
      ? `Usage is unavailable for **${account.label}** right now.\n\n${accountUsageError(account)}`
      : `Usage for **${account.label}** hasn't loaded yet.`
  }
  const lines: string[] = []
  if (u.plan) lines.push(`**Plan:** ${u.plan}${u.is_paid === false ? " (free)" : ""}`)
  if (u.percent_used === null && u.quota_known !== false) lines.push("**Quota:** unlimited")
  else if (u.percent_used === null || u.percent_used === undefined) lines.push("**Quota:** unknown (not loaded yet)")
  else lines.push(`**Quota used:** ${Math.round(u.percent_used)}%${u.period_label ? ` (${u.period_label})` : ""}`)
  if (u.quota_status) lines.push(`**Status:** ${u.quota_status}`)
  if (u.resets_at) {
    const d = new Date(u.resets_at * 1000)
    lines.push(`**Resets:** ${dayLabel(u.resets_at * 1000)}, ${clock(u.resets_at * 1000)} (${d.toLocaleDateString()})`)
  }
  if (u.extra_tokens_left_label) lines.push(`**Extra tokens:** ${u.extra_tokens_left_label}`)
  else if (u.extra_tokens_balance !== null && u.extra_tokens_balance !== undefined) {
    lines.push(`**Extra tokens:** ${u.extra_tokens_balance.toLocaleString()}${u.extra_tokens_total ? ` of ${u.extra_tokens_total.toLocaleString()}` : ""} left`)
  }
  if (account.usage_error) lines.push(`\n_Last refresh failed: ${accountUsageError(account)}_`)
  return lines.join("\n\n") || `No usage details for **${account.label}**.`
}

/** Quota percent from either the usage object or the flat row field. */
export function accountUsagePercent(account: Account): number | null | undefined {
  // percent_used null means unlimited — `??` would erase that into
  // the flat field, so presence wins over nullishness here.
  if (account.usage && account.usage.quota_known === false) return undefined
  if (account.usage && account.usage.percent_used !== undefined) return account.usage.percent_used
  return account.usage_percent
}

/** Status pill for an account card: label + severity for coloring. */
export function accountPill(account: Account): { label: string; level: "ok" | "warn" | "crit" | "muted" } {
  if (account.has_cookies === false) return { label: "not connected", level: "crit" }
  switch (account.connection) {
    case "online": return { label: "online", level: "ok" }
    case "auth_needed": return { label: "signed out", level: "crit" }
    case "offline": return { label: "offline", level: "warn" }
    case "connecting": return { label: "connecting", level: "muted" }
  }
  if (account.status === "signed_in") return { label: "online", level: "ok" }
  if (account.status === "signed_out") return { label: "signed out", level: "crit" }
  return { label: "unknown", level: "muted" }
}

/** "██████░░░░" quota bar; null percent (unlimited) fills the bar. */
export function meterBar(percent: number | null | undefined, cells = 18): string {
  if (percent === null) return "█".repeat(cells)
  if (percent === undefined || !Number.isFinite(percent)) return "░".repeat(cells)
  const filled = Math.max(0, Math.min(cells, Math.round((percent / 100) * cells)))
  return "█".repeat(filled) + "░".repeat(cells - filled)
}

/** Parse an ISO string / epoch-seconds / epoch-ms timestamp to ms; null if absent. */
export function timestampMs(value: string | number | null | undefined): number | null {
  if (value == null || value === "") return null
  const ms = typeof value === "number" ? (value < 1e12 ? value * 1000 : value) : Date.parse(value)
  return Number.isFinite(ms) && ms > 0 ? ms : null
}

/** "2h ago" / "never" for last-used / last-checked fields. */
export function whenAgo(value: string | number | null | undefined, now = Date.now()): string {
  const ms = timestampMs(value)
  if (ms === null) return "never"
  const label = ago(ms, now)
  return label === "now" ? "just now" : `${label} ago`
}

/** Cookie-expiry line for a card, with warn (<7 days) / crit (expired, none) levels. */
export function cookieExpiry(account: Account, now = Date.now()): { text: string; level: "ok" | "warn" | "crit" | "muted" } {
  if (account.has_cookies === false) return { text: "no login saved — connect this account", level: "crit" }
  const ms = timestampMs(account.cookie_expires_at)
  if (ms === null) return { text: "login expiry unknown", level: "muted" }
  const days = Math.floor((ms - now) / 86_400_000)
  const date = new Date(ms).toLocaleDateString([], { month: "short", day: "numeric", year: "numeric" })
  if (ms <= now) return { text: `login expired ${date} — sign in again`, level: "crit" }
  if (days < 7) return { text: `login expires in ${Math.max(0, days)}d (${date}) — sign in again soon`, level: "warn" }
  return { text: `login expires ${date}`, level: "ok" }
}

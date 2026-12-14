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

/** One-line plan/reset summary under the focused account, "" when unknown.
 *  A known plan with quota_known false reads "Plus · quota
 *  unavailable" — a settled fallback, never "loading". */
export function usageSummary(usage?: AccountUsage | null): string {
  if (!usage) return ""
  const parts: string[] = []
  if (usage.plan) parts.push(usage.plan)
  if (usage.quota_known === false) parts.push("quota unavailable")
  else if (usage.percent_used === null) parts.push("unlimited")
  else if (usage.period_label && typeof usage.percent_used === "number") parts.push(`${Math.round(usage.percent_used)}% ${usage.period_label}`)
  if (usage.resets_at) parts.push(`resets ${dayLabel(usage.resets_at * 1000)}`)
  return parts.join(" · ")
}

/** One-line, credential-free form of a backend error/reason string,
 *  safe for tui.log and the screen: whitespace collapsed, secret-
 *  shaped `key=value` pairs and long token/hash blobs redacted,
 *  length capped. The bridge already sends safe diagnostics; this
 *  is the belt to that suspenders. */
export function safeUsageText(raw: string | null | undefined, max = 200): string {
  let text = (raw ?? "").replace(/\s+/g, " ").trim()
  text = text
    .replace(/\bBearer\s+\S+/gi, "Bearer [redacted]")
    .replace(/\b(hatch_sess|cookie|authorization|token|password|secret|api[_-]?key|credential)\s*[:=]\s*[^\s,;]+/gi,
      "$1=[redacted]")
    .replace(/\b[A-Za-z0-9+/=_-]{48,}\b/g, "[redacted]")
  return text.length > max ? `${text.slice(0, max - 1)}…` : text
}

const SECRET_KEY = /token|cookie|secret|password|authorization|credential|api[_-]?key|hatch_sess/i

/** Flatten bridge diagnostics to safe `key=value` pairs: flat
 *  primitives, string lists (cookie *names*, payload keys) joined,
 *  attempt records summarized to count + last outcome;
 *  credential-shaped keys dropped, values passed through
 *  safeUsageText. Most useful keys first, capped so a chatty
 *  bridge cannot flood the detail or tui.log. */
export function safeDiagnostics(
  diag: Account["usage_error_diagnostics"],
): string[] {
  if (!diag) return []
  const out: string[] = []
  const push = (s: string) => { if (s && out.length < 10) out.push(s) }
  if (Array.isArray(diag)) {
    for (const item of diag) {
      if (typeof item === "string" && !SECRET_KEY.test(item)) push(safeUsageText(item, 100))
    }
    return out
  }
  const priority = ["action_source", "action_id_prefix", "cache_invalidated",
    "discovery_attempted", "discovery_status", "discovery_code",
    "chunks_scanned", "attempts", "force_rediscover", "has_hatch_sess",
    "cookie_count", "cookie_names", "response_kind", "payload_keys",
    "subscription_keys", "usage_keys"]
  const keys = [...priority.filter((k) => k in diag),
    ...Object.keys(diag).filter((k) => !priority.includes(k))]
  for (const key of keys) {
    const value = diag[key]
    // Cookie *names*/count and has_hatch_sess are the bridge's safe
    // diagnostics (never values); every other credential-shaped
    // key is dropped.
    const safeCookieKey = key === "cookie_names" || key === "cookie_count" ||
      key === "has_hatch_sess"
    if (!/^[A-Za-z0-9_.-]{1,40}$/.test(key) ||
        (!safeCookieKey && SECRET_KEY.test(key))) continue
    if (value === null || value === undefined) continue
    if (key === "attempts" && Array.isArray(value)) {
      const last = value.at(-1) as Record<string, unknown> | undefined
      const outcome = last && typeof last === "object"
        ? safeUsageText(String(last.outcome ?? last.status ?? ""), 40) : ""
      push(`attempts=${value.length}${outcome ? ` last=${outcome}` : ""}`)
      continue
    }
    if (Array.isArray(value)) {
      const items = value.filter((x): x is string =>
        typeof x === "string" && /^[A-Za-z0-9_.-]{1,64}$/.test(x))
      if (items.length) push(`${key}=${items.slice(0, 12).join(",")}`)
      continue
    }
    if (typeof value === "object") continue
    push(`${key}=${safeUsageText(String(value), 80)}`)
  }
  return out
}

/** The structured quota-error fields for an account, wherever the
 *  bridge put them: the account row's usage_error_*, the row's own
 *  error_stage/error_reason/diagnostics, or nested in `usage`. */
export function usageErrorFields(account: Account): {
  error: string | null; code: string | null; status: number | null
  stage: string | null; reason: string | null
  diagnostics: Account["usage_error_diagnostics"]
} {
  const u = account.usage
  return {
    error: account.usage_error ?? u?.error ?? null,
    code: account.usage_error_code ?? u?.error_code ?? null,
    status: account.usage_error_status ?? u?.error_status ?? null,
    stage: account.usage_error_stage ?? account.error_stage ?? u?.error_stage ?? null,
    reason: account.usage_error_reason ?? account.error_reason ?? u?.error_reason ?? null,
    diagnostics: account.usage_error_diagnostics ?? account.diagnostics ?? u?.diagnostics ?? null,
  }
}

/** True when quota is in a settled failed/unknown state (any error
 *  field, or quota_known false) rather than still loading. */
export function hasUsageError(account: Account): boolean {
  const f = usageErrorFields(account)
  return !!(f.error || f.code || f.status || f.stage || f.reason ||
    account.usage?.quota_known === false)
}

/** Short real reason for the status line: "409 hash", "auth",
 *  "parse", "timeout", "429 rate", … "" when nothing specific is
 *  known (the segment then stays plain "quota ! Ctrl+U"). Stage
 *  wins over code, code over the free-text reason/error; only the
 *  mapped word (plus status for hash/discovery/gateway/rate) is
 *  shown, never raw backend text. */
export function usageErrorShort(account: Account): string {
  const f = usageErrorFields(account)
  const stage = (f.stage ?? "").toLowerCase()
  const code = (f.code ?? "").toLowerCase()
  const text = `${f.reason ?? ""} ${f.error ?? ""}`.toLowerCase()
  const status = typeof f.status === "number" && f.status > 0 && f.status !== 200 ? f.status : undefined
  const word = (w: string, withStatus = false) =>
    withStatus && status ? `${status} ${w}` : w
  const inStageCode = (re: RegExp) => re.test(stage) || re.test(code)
  if (inStageCode(/hash|stale[_ -]?action|action[_ -]?not[_ -]?found/) ||
      /hash (mismatch|changed|stale|conflict)|action id may be stale/.test(text) ||
      status === 409 || status === 410 ||
      (code === "http_bad_request" && (status === 400 || status === 422)))
    return word("hash", true)
  if (inStageCode(/auth|login|session|cookie|unauthor|forbidden/) ||
      status === 401 || status === 403 ||
      /session (expired|invalid)|login expired|unauthenticated|unauthorized|no cookies/.test(text))
    return "auth"
  if (inStageCode(/parse|decode|schema|shape|invalid[_ -]?payload/) ||
      /could not parse|parse error|invalid (json|payload|response)/.test(text)) return "parse"
  if (inStageCode(/timeout|timed[_ -]?out|deadline/) || /timed? ?out|deadline exceeded/.test(text))
    return "timeout"
  if (status === 429 || inStageCode(/rate|throttl|too[_ -]?many/) || /rate.?limit|too many/.test(text))
    return word("rate", true)
  if (inStageCode(/discover|route|method|not[_ -]?found/) || status === 404)
    return word("discovery", true)
  if (status === 409) return word("hash", true)
  if (inStageCode(/network|connection|dns|socket|offline/) ||
      /network|econnreset|econnrefused|enotfound|fetch failed|offline/.test(text)) return "network"
  if (inStageCode(/gateway|upstream/) || (status !== undefined && status >= 500))
    return word("gateway", true)
  if (status === 400) return "auth"
  if (inStageCode(/plan|subscription|entitlement/)) return "plan"
  if (status) return String(status)
  // A short, plain reason word ("quota unknown" says nothing new).
  const reason = safeUsageText(f.reason, 24).toLowerCase()
  if (/^[a-z][a-z -]{1,15}$/.test(reason) && !/unknown|unavailable|failed|error/.test(reason))
    return reason
  return ""
}

/** The concrete next step for a failed quota, by failure kind. */
export function usageNextStep(account: Account): string {
  const short = usageErrorShort(account)
  if (short === "auth")
    return "Mở profile để đăng nhập lại rồi Rescan, sau đó Ctrl+U để thử lại."
  if (short.endsWith("hash") || short.endsWith("discovery"))
    return "Ctrl+U để force rediscover route/hash quota."
  if (short === "parse")
    return "Ctrl+U thử lại; nếu lặp lại, cập nhật app (stage/code đã ghi trong tui.log)."
  if (short.endsWith("rate"))
    return "Chờ một lát rồi Ctrl+U thử lại."
  return "Ctrl+U để thử lại (force rediscover)."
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
  stage?: string | null, reason?: string | null,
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
  const stageLow = (stage ?? "").toLowerCase()
  const reasonText = safeUsageText(reason, 140)
  const low = `${original} ${text} ${errCode} ${stageLow} ${reasonText}`.toLowerCase()
  const usage = context === "usage"
  const relogin = "mở profile để đăng nhập lại rồi Rescan"
  // Stage/code are the bridge's own classification and outrank the
  // free text: a hash/discovery failure (409) is fixed by Ctrl+U
  // force-rediscovering, not by re-login, whatever the body said.
  if (usage && http !== 401 && http !== 403 &&
      (/hash/.test(stageLow) ||
       /hash|stale[_ -]?action|action[_ -]?not[_ -]?found|discovery[_ -]?failed/.test(errCode.toLowerCase()) ||
       http === 409 || http === 410)) {
    return `Không đọc được usage: route/hash quota đã đổi${http ? ` (${http})` : ""} — Ctrl+U để force rediscover`
  }
  if (usage && (/parse|decode|schema/.test(stageLow) || /parse|decode/.test(errCode.toLowerCase()))) {
    return "Không đọc được usage: dữ liệu quota không đọc được (parse) — Ctrl+U thử lại; nếu lặp lại, cập nhật app"
  }
  if (stageLow === "cookies" || /^missing_/.test(errCode.toLowerCase()) ||
      /no cookies|no login|not connected|signed[ _-]?out|unauthenticated|unauthorized|invalid.*(cookie|session|token)|session.*(expired|invalid)|login.*expired|auth/.test(low) || http === 401 || http === 403) {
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
  if (/timeout|timed[_ -]?out|deadline/.test(stageLow) || /timed? ?out|deadline exceeded/.test(low)) {
    return usage
      ? "Không đọc được usage: lỗi mạng/timeout — kiểm tra kết nối rồi Ctrl+U thử lại"
      : "Lỗi mạng/timeout khi kết nối — kiểm tra mạng; app sẽ tự thử lại"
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
  if (!text && !reasonText) {
    return usage
      ? "Usage chưa khả dụng — Ctrl+U để thử lại, hoặc mở profile đăng nhập lại rồi Rescan"
      : `Không kết nối được — ${relogin}`
  }
  // Short, human backend message: keep it, capped and redacted.
  // Anything long or payload-shaped collapses to the generic line.
  const clean = safeUsageText(text || reasonText, 200)
  if (clean.length <= 140 && !/[{}<>]/.test(clean)) {
    return usage ? `Không đọc được usage: ${clean}` : clean
  }
  return usage
    ? `Usage chưa khả dụng${http ? ` (${http})` : ""} — Ctrl+U thử lại, hoặc ${relogin}`
    : `Không kết nối được${http ? ` (${http})` : ""} — ${relogin}`
}

/** Human usage-error line for an account row ("" when none). */
export function accountUsageError(account: Account): string {
  if (!hasUsageError(account)) return ""
  const f = usageErrorFields(account)
  return humanizeError(f.error ?? f.reason, "usage", f.code, f.status, f.stage, f.reason)
}

/** Markdown body for the per-account usage detail overlay. A known
 *  plan/identity with an unknown quota is a settled fallback —
 *  plan + "quota unavailable" + reason + next step — never
 *  "loading"; a known (stale) number stays, with the failure noted
 *  under it instead of replacing it. */
export function usageDetail(account: Account): string {
  const u = account.usage
  const failed = hasUsageError(account)
  const identity = [account.identity_name ?? u?.identity_name,
    account.login_email || account.identity_email || u?.identity_email]
    .filter((x, i, xs) => x && xs.indexOf(x) === i).join(" · ")
  if (!u && !failed) {
    return identity
      ? `**Identity:** ${identity}\n\nUsage for **${account.label}** hasn't loaded yet.`
      : `Usage for **${account.label}** hasn't loaded yet.`
  }
  const lines: string[] = []
  if (u?.plan) lines.push(`**Plan:** ${u.plan}${u.is_paid === false ? " (free)" : ""}`)
  if (identity) lines.push(`**Identity:** ${identity}`)
  const pct = accountUsagePercent(account)
  if (pct === null) lines.push("**Quota:** unlimited")
  else if (typeof pct === "number" && Number.isFinite(pct)) {
    lines.push(`**Quota used:** ${Math.round(pct)}%${u?.period_label ? ` (${u.period_label})` : ""}` +
      (failed ? " (stale — last known)" : ""))
  } else if (failed || u?.quota_known === false) {
    lines.push("**Quota:** unavailable")
  } else {
    lines.push("**Quota:** unknown (not loaded yet)")
  }
  if (u?.quota_status && u.quota_known !== false) lines.push(`**Status:** ${u.quota_status}`)
  if (u?.resets_at && pct !== undefined) {
    const d = new Date(u.resets_at * 1000)
    lines.push(`**Resets:** ${dayLabel(u.resets_at * 1000)}, ${clock(u.resets_at * 1000)} (${d.toLocaleDateString()})`)
  }
  if (u?.extra_tokens_left_label) lines.push(`**Extra tokens:** ${u.extra_tokens_left_label}`)
  else if (u?.extra_tokens_balance !== null && u?.extra_tokens_balance !== undefined) {
    lines.push(`**Extra tokens:** ${u.extra_tokens_balance.toLocaleString()}${u.extra_tokens_total ? ` of ${u.extra_tokens_total.toLocaleString()}` : ""} left`)
  }
  if (failed) {
    const f = usageErrorFields(account)
    const meta = [
      f.stage ? `stage=${safeUsageText(f.stage, 40)}` : "",
      f.code ? `code=${safeUsageText(f.code, 60)}` : "",
      f.status ? `status=${f.status}` : "",
      ...safeDiagnostics(f.diagnostics),
    ].filter(Boolean).join(" · ")
    if (pct === undefined) {
      lines.push(`**Reason:** ${accountUsageError(account)}`)
      if (meta) lines.push(`**Diagnostics:** ${meta}`)
      lines.push(`**Next step:** ${usageNextStep(account)}`)
    } else {
      lines.push(`_Last refresh failed: ${accountUsageError(account)}_`)
      if (meta) lines.push(`**Diagnostics:** ${meta}`)
      lines.push(`**Next step:** ${usageNextStep(account)}`)
    }
  }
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

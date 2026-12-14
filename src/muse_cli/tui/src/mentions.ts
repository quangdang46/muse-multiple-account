import { accountActivity } from "./account-status"
import {
  accountAutoApprove, approvalAutoApproveReason, inboxAutoApproveReason,
  type AutoApprovePolicy,
} from "./auto-approve"
import { fuzzyScore, oneLine, humanizeError } from "./format"
import type {
  Account, Approval, LoginProfile, OrchAssumption, OrchGoal, OrchInboxItem,
  OrchQuestion, OrchSpec, OrchTask, OrchestratorBoard,
} from "./protocol"

// @mention plumbing shared by the orchestrator composer, the Needs-You
// panel and the transcript highlight. Everything here is defensive: the
// bridge may not send alias/code/spec fields yet, so aliases derive from
// labels and Needs-You codes from list position until it does.

export type MentionKind = "account" | "goal" | "task" | "needs"

export type Mention = {
  kind: MentionKind
  /** Without the @ ("wrk", "ship", "n1"). */
  alias: string
  label: string
  detail: string
  account_id?: string
  goal_id?: string
  task_id?: string
  inbox_id?: string
  approval_id?: string
}

const normAlias = (s: string) => s.trim().replace(/^@+/, "").toLowerCase()

/** Short alias stem from a label: initials for multi-word labels
 *  ("Ship Q3 report" → "sqr"), else the first word clipped. */
export function aliasBase(label: string, fallback = "x"): string {
  const words = label.toLowerCase().replace(/[^a-z0-9\s-]/g, " ").split(/[\s-]+/).filter(Boolean)
  if (!words.length) return fallback
  const stem = words.length > 1
    ? words.map((w) => w[0]!).join("").slice(0, 6)
    : words[0]!.slice(0, 8)
  return /^[a-z]/.test(stem) ? stem : `a${stem}`.slice(0, 8)
}

function unique(base: string, taken: Set<string>): string {
  let alias = base
  for (let n = 2; taken.has(alias) || /^n\d+$/.test(alias); n++) alias = `${base}${n}`
  taken.add(alias)
  return alias
}

/** The alias an account answers to: bridge alias, board map, else derived. */
export function accountAlias(a: Account, board?: OrchestratorBoard | null): string {
  const given = a.alias || board?.account_aliases?.[a.id]
  return given ? normAlias(given) : aliasBase(a.label || a.id, a.id)
}

export function goalAlias(g: OrchGoal, index = 0): string {
  return g.alias ? normAlias(g.alias) : aliasBase(g.title, `g${index + 1}`)
}

export function taskAlias(t: OrchTask, index = 0): string {
  return t.alias ? normAlias(t.alias) : aliasBase(t.title, `t${index + 1}`)
}

/** Show "@alias" next to a name only when it adds information: a bridge
 *  alias that is not just the slug of a short label. */
export function aliasTag(alias: string, label: string): string {
  if (!alias) return ""
  if (alias === label.trim().toLowerCase() && label.trim().length <= 14) return ""
  return `@${alias}`
}

/** Needs-You codes in display order. A bridge code ("n3") wins and its
 *  number is skipped for position-derived codes, so @n1 never means two
 *  different items on screen. Keys: approval id / inbox id. */
export function needsCodes(
  approvals: Approval[], inbox: OrchInboxItem[],
): Map<string, string> {
  const codes = new Map<string, string>()
  const taken = new Set<string>()
  for (const row of [...approvals, ...inbox]) {
    const code = row.code ? normAlias(row.code) : ""
    if (/^n\d+$/.test(code) && !taken.has(code)) {
      codes.set(row.id, code)
      taken.add(code)
    }
  }
  let next = 1
  for (const row of [...approvals, ...inbox]) {
    if (codes.has(row.id)) continue
    while (taken.has(`n${next}`)) next++
    codes.set(row.id, `n${next}`)
    taken.add(`n${next}`)
    next++
  }
  return codes
}

/** Every @mention a composer can complete, in the order the menu shows
 *  them for an empty query: accounts first (what @ usually means), then
 *  needs-you, goals, tasks. Aliases are unique across kinds. */
export function mentionCandidates(
  accounts: Account[], board: OrchestratorBoard | null | undefined,
  approvals: Approval[], inbox: OrchInboxItem[],
  global?: AutoApprovePolicy | null,
): Mention[] {
  const out: Mention[] = []
  const taken = new Set<string>()
  const codes = needsCodes(approvals, inbox)
  for (const a of accounts) {
    const alias = unique(accountAlias(a, board), taken)
    out.push({
      kind: "account", alias, account_id: a.id, label: a.label,
      detail: accountActivity(a).replace(/_/g, " ") +
        (board?.orchestrator_account === a.id ? " · orchestrator" : "") +
        ` · ${accountAutoApprove(a, global).label}`,
    })
  }
  for (const a of approvals) {
    const code = codes.get(a.id)!
    taken.add(code)
    out.push({
      kind: "needs", alias: code, approval_id: a.id, account_id: a.account_id,
      label: oneLine(a.action || a.title),
      detail: `approval · ${a.account_label ?? a.account_id ?? ""} · Không tự duyệt: ${
        approvalAutoApproveReason(a, accounts.find((x) => x.id === a.account_id), global)}`.trim(),
    })
  }
  for (const item of inbox) {
    const code = codes.get(item.id)!
    taken.add(code)
    out.push({
      kind: "needs", alias: code, inbox_id: item.id,
      goal_id: item.goal_id ?? undefined, task_id: item.task_id ?? undefined,
      account_id: item.account_id ?? undefined,
      label: oneLine(item.title || item.text),
      detail: item.kind.replace(/_/g, " ") +
        (inboxAutoApproveReason(item, accounts.find((x) => x.id === item.account_id), global)
          ? ` · Không tự duyệt: ${inboxAutoApproveReason(item, accounts.find((x) => x.id === item.account_id), global)}`
          : ""),
    })
  }
  ;(board?.goals ?? []).forEach((g, i) => {
    out.push({
      kind: "goal", alias: unique(goalAlias(g, i), taken), goal_id: g.id,
      label: g.title, detail: `goal · ${g.status.replace(/_/g, " ")}`,
    })
  })
  ;(board?.tasks ?? []).forEach((t, i) => {
    if (t.status === "done" || t.status === "failed") return
    const goal = board?.goals.find((g) => g.id === t.goal_id)
    out.push({
      kind: "task", alias: unique(taskAlias(t, i), taken), task_id: t.id,
      goal_id: t.goal_id, account_id: t.account_id ?? undefined,
      label: t.title,
      detail: `task · ${t.status.replace(/_/g, " ")}${goal ? ` · ${oneLine(goal.title)}` : ""}`,
    })
  })
  return out
}

/** Filter/rank candidates for the partial @token being typed. */
export function mentionMatches(candidates: Mention[], query: string): Mention[] {
  const q = normAlias(query)
  if (!q) return candidates
  return candidates
    .map((m, i) => {
      const alias = m.alias
      const score = alias === q ? 4000
        : alias.startsWith(q) ? 3000 - alias.length
        : alias.includes(q) ? 2000 - alias.indexOf(q) * 10
        : Math.max(fuzzyScore(q, m.label), fuzzyScore(q, alias))
      return { m, i, score }
    })
    .filter((x) => x.score >= 0)
    .sort((a, b) => b.score - a.score || a.i - b.i)
    .map((x) => x.m)
}

export type MentionToken = { query: string; start: number; end: number }

/** The @token ending at the cursor, if one is being typed there. Any
 *  position counts — start of text, after whitespace or opening
 *  punctuation, mid-message with text after the cursor — so typing @
 *  always offers suggestions, not only at the very end. */
export function mentionToken(text: string, cursor = text.length): MentionToken | null {
  const at = Math.max(0, Math.min(cursor, text.length))
  const m = text.slice(0, at).match(/(^|[\s([{<"':;,])@([a-zA-Z0-9_-]*)$/)
  if (!m) return null
  return { query: m[2]!, start: at - m[2]!.length - 1, end: at }
}

/** Replace the @token with "@alias", keeping the text after the cursor.
 *  A separating space is added unless one (or closing punctuation)
 *  already follows. Returns the new text and cursor position. */
export function applyMention(
  text: string, token: MentionToken, alias: string,
): { text: string; cursor: number } {
  const suffix = text.slice(token.end)
  const space = suffix && !/^[\s)\]}>"'.,;:!?]/.test(suffix) ? " " : suffix ? "" : " "
  const inserted = `@${alias}${space}`
  return {
    text: text.slice(0, token.start) + inserted + suffix,
    cursor: token.start + inserted.length,
  }
}

/** All @aliases mentioned in a text, in order, deduped. */
export function mentionedAliases(text: string): string[] {
  const out: string[] = []
  for (const m of text.matchAll(/(^|\s)@([a-zA-Z][a-zA-Z0-9_-]*)/g)) {
    const alias = normAlias(m[2]!)
    if (!out.includes(alias)) out.push(alias)
  }
  return out
}

/** "@n1 <text>" at the start of an orchestrator message: a Needs-You reply. */
export function parseNeedsReply(text: string): { code: string; body: string } | null {
  const m = text.trim().match(/^@(n\d+)\b\s*([\s\S]*)$/)
  if (!m) return null
  return { code: m[1]!.toLowerCase(), body: m[2]!.trim() }
}

/** Split a /goal argument into --fast, mentioned workers and the ask. */
export function parseGoalArg(arg: string): { fast: boolean; aliases: string[]; text: string } {
  const fast = /(^|\s)--fast\b/.test(arg)
  const text = arg.replace(/(^|\s)--fast\b/g, " ").replace(/\s+/g, " ").trim()
  return { fast, aliases: mentionedAliases(text), text }
}

/** "/alias @old new" → { from: "old", to: "new" } (new validated loosely;
 *  the bridge is the authority and rejects reserved/duplicate aliases). */
export function parseAliasArg(arg: string): { from: string; to: string } | null {
  const m = arg.trim().match(/^@?([a-zA-Z][a-zA-Z0-9_-]*)\s+@?([a-zA-Z][a-zA-Z0-9_-]*)$/)
  if (!m) return null
  return { from: normAlias(m[1]!), to: normAlias(m[2]!) }
}

export type TextSegment = { text: string; mention?: string }

/** Split transcript text into plain/mention segments for highlighting.
 *  Only known aliases highlight, so an email-ish @ in prose stays plain. */
export function mentionSegments(text: string, known: Set<string>): TextSegment[] {
  if (!known.size) return [{ text }]
  const out: TextSegment[] = []
  let last = 0
  for (const m of text.matchAll(/(^|\s)@([a-zA-Z][a-zA-Z0-9_-]*)/g)) {
    const alias = normAlias(m[2]!)
    if (!known.has(alias)) continue
    const at = m.index! + m[1]!.length
    if (at > last) out.push({ text: text.slice(last, at) })
    out.push({ text: `@${m[2]}`, mention: alias })
    last = at + m[2]!.length + 1
  }
  if (last < text.length) out.push({ text: text.slice(last) })
  return out.length ? out : [{ text }]
}

// ---- Ask→Goal spec/questions normalization -------------------------------

const asList = (v: string[] | string | null | undefined): string[] =>
  Array.isArray(v) ? v.map((x) => String(x).trim()).filter(Boolean)
    : typeof v === "string" && v.trim() ? [v.trim()] : []

export type SpecView = {
  objective: string
  scopeIn: string[]
  scopeOut: string[]
  criteria: string[]
  constraints: string[]
  assumptionsUser: string[]
  assumptionsAi: string[]
  openQuestions: string[]
  fast: boolean
  status: string
}

export function specView(spec: OrchSpec | null | undefined): SpecView | null {
  if (!spec) return null
  const assumptionsUser: string[] = [...asList(spec.assumptions_user)]
  const assumptionsAi: string[] = [...asList(spec.assumptions_ai)]
  for (const a of spec.assumptions ?? []) {
    const text = typeof a === "string" ? a : a?.text ?? ""
    if (!text.trim()) continue
    const source = typeof a === "string" ? "" : a?.source ?? ""
    if (source === "user") assumptionsUser.push(text.trim())
    else assumptionsAi.push(text.trim())
  }
  const view: SpecView = {
    objective: (spec.objective ?? "").trim(),
    scopeIn: asList(spec.scope_in ?? spec.in_scope),
    scopeOut: asList(spec.scope_out ?? spec.out_scope),
    criteria: [
      ...asList(spec.acceptance_criteria ?? spec.criteria),
      ...(spec.done_criteria?.trim() ? [spec.done_criteria.trim()] : []),
    ],
    constraints: asList(spec.constraints),
    assumptionsUser, assumptionsAi,
    openQuestions: asList(spec.open_questions),
    fast: !!spec.fast,
    status: spec.status ?? "draft",
  }
  const empty = !view.objective && !view.scopeIn.length && !view.scopeOut.length &&
    !view.criteria.length && !view.constraints.length &&
    !view.assumptionsUser.length && !view.assumptionsAi.length && !view.openQuestions.length
  return empty ? null : view
}

export type QuestionView = {
  id: string
  question: string
  options: { label: string; recommended: boolean }[]
  allowCustom: boolean
  answer: string
}

export function questionViews(questions: OrchQuestion[] | null | undefined): QuestionView[] {
  return (questions ?? []).slice(0, 4).flatMap((q, i) => {
    const question = (q?.question || q?.text || "").trim()
    if (!question) return []
    const options = (q.options ?? []).flatMap((o) => {
      const label = typeof o === "string" ? o : o?.label || o?.value || ""
      return label.trim()
        ? [{ label: label.trim(), recommended: typeof o === "object" && !!o?.recommended }]
        : []
    })
    if (q.recommended != null && options.length) {
      const at = typeof q.recommended === "number" ? q.recommended
        : options.findIndex((o) => o.label.toLowerCase() === String(q.recommended).toLowerCase())
      if (options[at]) options[at] = { ...options[at]!, recommended: true }
    }
    return [{
      id: q.id || `q${i + 1}`, question, options,
      allowCustom: q.allow_custom !== false,
      answer: (q.answer ?? "").trim(),
    }]
  })
}

// ---- /login profiles ------------------------------------------------------

export type LoginProfileView = {
  key: string
  /** Bridge browser id ("chrome") — what import/open send back. */
  browser: string
  /** Display browser name ("Chrome"). */
  browserLabel: string
  /** Profile directory ("Profile 3") — what import/open send back. */
  profile: string
  profileDir: string
  /** Name the user gave the profile in the browser ("Trading Age"). */
  profileName: string
  name: string
  loggedIn: boolean
  /** "signed_in" | "signed_out" | "unknown" | bridge's own word. */
  loginState: string
  /** Why the profile cannot be read/imported; "" when it can. */
  error: string
  accountId: string
  accountLabel: string
  accountAlias: string
  identityName: string
  identityEmail: string
  email: string
  raw: LoginProfile
}

const BROWSER_LABELS: Record<string, string> = {
  chrome: "Chrome", chromium: "Chromium", brave: "Brave", edge: "Edge",
  "microsoft-edge": "Edge", arc: "Arc", firefox: "Firefox",
  safari: "Safari", vivaldi: "Vivaldi", opera: "Opera", dia: "Dia",
  dedicated: "Dedicated window",
}

/** "chrome" → "Chrome"; a label the bridge already spelled out
 *  ("Google Chrome") passes through untouched. */
export function browserLabel(browser: string | null | undefined, label?: string | null): string {
  const given = (label ?? "").trim()
  if (given) return given
  const id = (browser ?? "").trim()
  if (!id) return ""
  return BROWSER_LABELS[id.toLowerCase()] ??
    (/\s/.test(id) || /[A-Z]/.test(id) ? id : id[0]!.toUpperCase() + id.slice(1))
}

export function loginProfileView(p: LoginProfile): LoginProfileView {
  const browser = String(p.browser ?? "browser")
  const profileDir = String(p.profile ?? p.profile_dir ?? p.name ?? p.label ?? "Default")
  const profileName = (p.profile_name || p.name || p.label || profileDir).trim()
  const loginState = (p.login_state ?? "").trim().toLowerCase() ||
    ((p.logged_in ?? p.has_login ?? p.signed_in) ? "signed_in" : "signed_out")
  const email = (p.identity_email || p.email || "").trim()
  return {
    key: `${browser}:${profileDir}`,
    browser,
    browserLabel: browserLabel(browser, p.browser_label),
    profile: profileDir,
    profileDir,
    profileName,
    name: profileName,
    loggedIn: loginState === "signed_in" ||
      !!(p.logged_in ?? p.has_login ?? p.signed_in),
    loginState,
    error: (p.error || p.probe_error || "").trim(),
    accountId: p.account_id || "",
    accountLabel: p.account_label || "",
    accountAlias: p.account_alias ? normAlias(p.account_alias) : "",
    identityName: (p.identity_name || "").trim(),
    identityEmail: email,
    email,
    raw: p,
  }
}

/** Where an account's login lives, spelled out so the user can find
 *  the exact profile in their browser: "Chrome · Trading Age
 *  (Profile 3)". "" when the bridge recorded no source profile. */
export function accountSourceLabel(a: Account): string {
  const browser = browserLabel(a.login_browser, a.login_browser_label)
  const name = (a.login_profile_name ?? "").trim()
  const dir = (a.login_profile ?? "").trim()
  const profile = name && dir && name !== dir ? `${name} (${dir})` : name || dir
  return [browser, profile].filter(Boolean).join(" · ")
}

/** The account cannot connect as-is (signed out / offline): it needs
 *  its browser profile reopened, not just a retry. Connecting and
 *  working/idle accounts are fine; approval is not a login problem. */
export function accountNeedsLogin(a: Account): boolean {
  const kind = accountActivity(a)
  return kind === "auth" || kind === "offline"
}

/** Why the account is stuck, humanized (never a raw gateway payload);
 *  "" only when the bridge gave no error at all. */
export function accountErrorReason(a: Account): string {
  const raw = a.login_error || a.error || a.connection_error || a.connection_detail || ""
  if (!raw.trim() && !a.error_code && !a.error_status) return ""
  return humanizeError(raw, "connection", a.error_code, a.error_status)
}

/** The account's source profile as a picker row, for reopening it via
 *  login_profile_open; null when no source was recorded. Never marked
 *  signed in: reopening is for sign-in, even if a stale cookie exists. */
export function accountLoginProfile(a: Account): LoginProfile | null {
  const browser = (a.login_browser ?? "").trim()
  const profile = (a.login_profile ?? "").trim()
  if (!browser || !profile) return null
  return {
    browser,
    browser_label: a.login_browser_label ?? browserLabel(browser),
    profile,
    profile_dir: profile,
    profile_name: a.login_profile_name ?? null,
    logged_in: false,
    login_state: "signed_out",
    account_id: a.id,
    account_label: a.label,
    account_alias: a.alias ?? null,
    identity_name: a.identity_name ?? null,
    identity_email: a.login_email ?? a.identity_email ?? null,
  }
}

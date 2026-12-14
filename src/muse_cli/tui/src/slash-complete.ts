import { accountAutoApprove, type AutoApprovePolicy } from "./auto-approve"
import { exportFormatFromName, parseExportArg } from "./export-chat"
import { fuzzyScore } from "./format"
import type { Account, ExportFormat } from "./protocol"

export const SLASH = [
  { cmd: "/new", args: "[title]", desc: "Start a new side chat" },
  { cmd: "/main", args: "", desc: "Back to your main chat" },
  { cmd: "/chats", args: "", desc: "Browse your chats" },
  { cmd: "/rename", args: "[title]", desc: "Rename this chat" },
  { cmd: "/feed", args: "", desc: "Your daily feed" },
  { cmd: "/goals", args: "", desc: "Your goals" },
  { cmd: "/ideas", args: "", desc: "Idea cards" },
  { cmd: "/tasks", args: "", desc: "Scheduled tasks" },
  { cmd: "/mail", args: "", desc: "Muse Mail inbox" },
  { cmd: "/files", args: "", desc: "Files in this chat" },
  { cmd: "/export", args: "[tên] [--format md|json|html]", desc: "Export this chat to a file" },
  { cmd: "/orchestrator", args: "", desc: "Fleet goals, workers, needs-you (Ctrl+O)" },
  { cmd: "/history", args: "", desc: "Load older messages" },
  { cmd: "/account", args: "[name|number]", desc: "Switch account" },
  { cmd: "/accounts", args: "", desc: "Accounts overview" },
  { cmd: "/rename-account", args: "[name|number]", desc: "Rename an account" },
  { cmd: "/remove-account", args: "[name|number]", desc: "Remove an account" },
  { cmd: "/auto-approve", args: "[off|safe|all] [account|global]", desc: "Auto-approve: no arg = every account's aa: policy" },
  { cmd: "/login", args: "", desc: "Pick a browser profile to sign in / import" },
  { cmd: "/alias", args: "@old new", desc: "Rename an account @alias" },
  { cmd: "/rescan", args: "", desc: "Auto-import accounts from Chrome profiles" },
  { cmd: "/paste-image", args: "", desc: "Attach the clipboard image (Ctrl+V)" },
  { cmd: "/attach", args: "<path>", desc: "Attach an image file" },
  { cmd: "/help", args: "", desc: "Keys and commands" },
  { cmd: "/quit", args: "", desc: "Leave muse-cli" },
]

export type SlashSuggestion = {
  key: string
  label: string
  args?: string
  desc: string
  /** Full composer text to fill when this row is picked. */
  insert: string
  /** Enter runs it at once (a complete no-argument command) instead of filling. */
  submit?: boolean
}

const POLICIES = [
  { policy: "off", desc: "Always ask before permissions" },
  { policy: "safe", desc: "Auto-approve read-only actions" },
  { policy: "all", desc: "Auto-approve except money, delete, send, destructive" },
] as const

type Policy = (typeof POLICIES)[number]["policy"]

const norm = (s: string) => s.trim().replace(/\s+/g, " ")
const isPolicy = (s: string): s is Policy => POLICIES.some((p) => p.policy === s.toLowerCase())

function accountValue(account: Account, accounts: Account[]): string {
  const dup = accounts.filter((a) => norm(a.label).toLowerCase() === norm(account.label).toLowerCase()).length > 1
  return dup ? account.id : norm(account.label)
}

function exactAccount(query: string, accounts: Account[]): Account | undefined {
  const q = norm(query).toLowerCase()
  if (!q) return undefined
  return accounts.find((a) => a.id.toLowerCase() === q || norm(a.label).toLowerCase() === q)
}

function accountSuggestions(
  query: string,
  accounts: Account[],
  activeAccountId: string,
  insert: (value: string, account: Account) => string,
  extra?: (account: Account) => string,
): SlashSuggestion[] {
  if (exactAccount(query, accounts)) return []
  const q = norm(query)
  return accounts
    .map((account, i) => {
      // Single tokens match by prefix/substring only: loose subsequence
      // matching would offer "Research" for the policy prefix "sa".
      const score = !q ? 0
        : q.includes(" ") ? Math.max(fuzzyScore(q, account.label), fuzzyScore(q, account.id))
        : [account.label, account.id].reduce((best, s) => {
            const t = s.toLowerCase()
            const at = t.indexOf(q.toLowerCase())
            return at < 0 ? best : Math.max(best, 1000 - at * 10 - t.length)
          }, -1)
      return { account, i, score }
    })
    .filter((x) => x.score >= 0)
    .sort((a, b) => {
      if (!q) {
        const focused = Number(b.account.id === activeAccountId) - Number(a.account.id === activeAccountId)
        if (focused) return focused
      }
      return b.score - a.score || a.i - b.i
    })
    .map(({ account }) => {
      const focused = account.id === activeAccountId
      const bits = [account.id, focused ? "● focused" : "", extra?.(account) ?? ""].filter(Boolean)
      return {
        key: `account:${account.id}`,
        label: account.label,
        desc: bits.join(" · "),
        insert: insert(accountValue(account, accounts), account),
      }
    })
}

function policySuggestions(
  query: string,
  accounts: Account[],
  activeAccountId: string,
  insert: (policy: Policy) => string,
  global?: AutoApprovePolicy | null,
  targetLabel?: string,
): SlashSuggestion[] {
  const focused = accounts.find((a) => a.id === activeAccountId)
  const current = focused ? accountAutoApprove(focused, global) : null
  return POLICIES
    .filter((p) => !query || p.policy.startsWith(query.toLowerCase()))
    .map((p) => ({
      key: `policy:${p.policy}`,
      label: p.policy,
      desc: [
        p.desc,
        targetLabel ? `for ${targetLabel}` : focused ? `for ${focused.label} (now ${current!.badge}${current!.policy === "off" ? " ⚠" : ""})` : "",
        current?.policy === p.policy && !targetLabel ? "current" : "",
        global ? `global default aa:${global}` : "",
      ].filter(Boolean).join(" · "),
      insert: insert(p.policy),
    }))
}

/** "aa:off ⚠" / "aa:all" for an account suggestion row. */
function policyDesc(account: Account, global?: AutoApprovePolicy | null): string {
  const p = accountAutoApprove(account, global)
  return p.policy === "off" ? `${p.badge} ⚠ luôn hỏi` : p.label
}

function globalSuggestion(
  accounts: Account[],
  global: AutoApprovePolicy | null | undefined,
  insert: string,
): SlashSuggestion {
  const off = accounts.filter((a) => accountAutoApprove(a, global).policy === "off")
  return {
    key: "global",
    label: "global",
    desc: `mọi account (${accounts.length})${off.length ? ` · ⚠ aa:off: ${off.map((a) => a.label).join(", ")}` : ""}` +
      `${global ? ` · global default aa:${global}` : ""}`,
    insert,
  }
}

/** "--all-accounts" row: the exact fleet command, off accounts named. */
function allAccountsSuggestion(
  accounts: Account[], global: AutoApprovePolicy | null | undefined, insert: string,
): SlashSuggestion {
  const off = accounts.filter((a) => accountAutoApprove(a, global).policy === "off")
  return {
    key: "--all-accounts",
    label: "--all-accounts",
    desc: `áp dụng cho mọi account (${accounts.length})` +
      `${off.length ? ` · ⚠ aa:off: ${off.map((a) => a.label).join(", ")}` : ""}` +
      `${global ? ` · global default aa:${global}` : ""}`,
    insert,
  }
}

function autoApproveSuggestions(
  restRaw: string, accounts: Account[], activeAccountId: string,
  global?: AutoApprovePolicy | null,
): SlashSuggestion[] {
  const trailing = /\s$/.test(restRaw)
  const rest = norm(restRaw)
  const isGlobalWord = (x: string) =>
    ["global", "all-accounts", "everyone"].includes(x.toLowerCase())
  const byPolicy = (policy: Policy, query: string) => isGlobalWord(query) ? [] : [
    ...(!query || "--all-accounts".startsWith(query.toLowerCase()) || query.startsWith("-")
      ? [allAccountsSuggestion(accounts, global, `/auto-approve ${policy} --all-accounts`)] : []),
    ...(!query || "global".startsWith(query.toLowerCase())
      ? [globalSuggestion(accounts, global, `/auto-approve ${policy} global`)] : []),
    ...accountSuggestions(query, accounts, activeAccountId,
      (value) => `/auto-approve ${policy} ${value}`,
      (a) => policyDesc(a, global)),
  ]
  const byAccount = (account: Account, query: string) =>
    policySuggestions(query, accounts, activeAccountId,
      (policy) => `/auto-approve ${accountValue(account, accounts)} ${policy}`,
      global, `${account.label} (now ${policyDesc(account, global)})`)
  const byGlobal = (query: string) => isPolicy(query) ? [] :
    policySuggestions(query, accounts, activeAccountId,
      (policy) => `/auto-approve global ${policy}`, global, "mọi account")
  const byAllFlag = (query: string) => isPolicy(query) ? [] :
    policySuggestions(query, accounts, activeAccountId,
      (policy) => `/auto-approve ${policy} --all-accounts`, global, "mọi account (--all-accounts)")

  if (!rest) {
    // Policies for the focused account first (Enter/arrows as before),
    // then global, then each account with its aa: badge — nobody has
    // to guess which account is still aa:off.
    return [
      ...policySuggestions("", accounts, activeAccountId, (p) => `/auto-approve ${p}`, global),
      allAccountsSuggestion(accounts, global, "/auto-approve all --all-accounts"),
      globalSuggestion(accounts, global, "/auto-approve global "),
      ...accountSuggestions("", accounts, activeAccountId,
        (value) => `/auto-approve ${value} `, (a) => policyDesc(a, global)),
    ]
  }

  if (trailing) {
    if (isPolicy(rest)) return byPolicy(rest.toLowerCase() as Policy, "")
    if (rest.toLowerCase() === "--all-accounts") return byAllFlag("")
    if (isGlobalWord(rest)) return byGlobal("")
    const account = exactAccount(rest, accounts)
    if (account) return byAccount(account, "")
    const parts = rest.split(" ")
    // "/auto-approve all Personal " / "/auto-approve Personal all " are complete.
    if (isPolicy(parts[0]!) && (exactAccount(parts.slice(1).join(" "), accounts) || isGlobalWord(parts.slice(1).join(" ")) || parts.slice(1).join(" ").toLowerCase() === "--all-accounts")) return []
    if (isPolicy(parts[parts.length - 1]!) && (exactAccount(parts.slice(0, -1).join(" "), accounts) || isGlobalWord(parts.slice(0, -1).join(" ")) || parts.slice(0, -1).join(" ").toLowerCase() === "--all-accounts")) return []
    // A half-typed label ("All " on the way to "All Trading") still completes.
    return accountSuggestions(rest, accounts, activeAccountId,
      (value) => `/auto-approve ${value} `, (a) => policyDesc(a, global))
  }

  if (isPolicy(rest)) return [] // complete for the focused account; Enter runs it
  if (rest.toLowerCase() === "--all-accounts") return byAllFlag("")
  if (isGlobalWord(rest)) return byGlobal("")
  const account = exactAccount(rest, accounts)
  if (account) return byAccount(account, "")

  const parts = rest.split(" ")
  if (parts.length > 1) {
    if (isPolicy(parts[0]!) && parts.slice(1).join(" ").toLowerCase() === "--all-accounts") return []
    if (parts[0]!.toLowerCase() === "--all-accounts" && isPolicy(parts[1]!)) return []
    if (isPolicy(parts[0]!)) return byPolicy(parts[0]!.toLowerCase() as Policy, parts.slice(1).join(" "))
    if (parts[0]!.toLowerCase() === "--all-accounts") return byAllFlag(parts.slice(1).join(" "))
    if (isGlobalWord(parts[0]!)) return byGlobal(parts.slice(1).join(" "))
    if (isPolicy(parts[0]!) && parts.slice(1).join(" ").toLowerCase() === "--all-accounts") return []
    if (parts[0]!.toLowerCase() === "--all-accounts" && isPolicy(parts[1]!)) return []
    const prefix = exactAccount(parts.slice(0, -1).join(" "), accounts)
    if (prefix && isPolicy(parts[parts.length - 1]!)) return []
    if (prefix) return byAccount(prefix, parts[parts.length - 1]!)
    return accountSuggestions(rest, accounts, activeAccountId,
      (value) => `/auto-approve ${value} `, (a) => policyDesc(a, global))
  }

  // One partial token could be a policy, "global", or an account name.
  return [
    ...policySuggestions(rest, accounts, activeAccountId, (p) => `/auto-approve ${p}`, global),
    ...("--all-accounts".startsWith(rest.toLowerCase()) || rest.startsWith("-")
      ? [allAccountsSuggestion(accounts, global, "/auto-approve all --all-accounts")] : []),
    ...("global".startsWith(rest.toLowerCase())
      ? [globalSuggestion(accounts, global, "/auto-approve global ")] : []),
    ...accountSuggestions(rest, accounts, activeAccountId,
      (value) => `/auto-approve ${value} `, (a) => policyDesc(a, global)),
  ]
}

function attachSuggestions(restRaw: string): SlashSuggestion[] {
  const rest = norm(restRaw)
  // Once a path is being typed (or dropped), get out of the way.
  if (/^[/~.]/.test(rest) || rest.includes("/")) return []
  const rows: SlashSuggestion[] = [
    {
      key: "attach:paste",
      label: "Paste clipboard image",
      args: "Ctrl+V",
      desc: "Attach the screenshot on your clipboard",
      insert: "/paste-image",
    },
    {
      key: "attach:path",
      label: "Image file path",
      args: "<path>",
      desc: "Type or drop a path, e.g. /attach ~/shot.png",
      insert: "/attach ",
    },
  ]
  if (!rest) return rows
  return rows.filter((r) => fuzzyScore(rest, `${r.label} ${r.args ?? ""} ${r.desc}`) >= 0)
}

const EXPORT_FORMAT_ROWS: { format: ExportFormat; desc: string }[] = [
  { format: "md", desc: "Markdown — dễ đọc, dán vào docs/notes" },
  { format: "json", desc: "JSON — dữ liệu thô cho script" },
  { format: "html", desc: "HTML — mở bằng browser" },
]

/** `/export ` argument suggestions, shared by both composers: run it
 *  bare, pick a format, or start from an example name. A complete
 *  command (name, name.ext, --format value) gets no menu, so Enter
 *  runs it; a half-typed name gets none either, like /attach paths. */
export function exportSuggestions(restRaw: string): SlashSuggestion[] {
  const trailing = /\s$/.test(restRaw)
  const rest = norm(restRaw)
  const runRow = (insert: string, desc: string): SlashSuggestion =>
    ({ key: "export:run", label: "Export ngay", desc, insert, submit: true })
  const formatRows = (prefix: string, query = ""): SlashSuggestion[] =>
    EXPORT_FORMAT_ROWS
      .filter((r) => !query || r.format.startsWith(query.toLowerCase()))
      .map((r) => ({
        key: `export:format:${r.format}`,
        label: `--format ${r.format}`,
        desc: r.desc,
        insert: prefix ? `/export ${prefix} --format ${r.format}` : `/export --format ${r.format}`,
      }))
  // The already-typed part a format row can still follow: nothing, or
  // one bare name token (a name.ext already implies its format).
  const prefixOk = (prefix: string) =>
    !prefix || (!prefix.includes(" ") && !prefix.startsWith("-") && !exportFormatFromName(prefix))

  if (!rest) {
    return [
      runRow("/export", "Chạy ngay — tên + format mặc định, backend tự sinh"),
      ...formatRows(""),
      { key: "export:example:md", label: "my-chat.md",
        desc: "Ví dụ tên — đuôi .md tự suy format, sửa tên tuỳ ý", insert: "/export my-chat.md" },
      { key: "export:example:json", label: "my-chat.json",
        desc: "Ví dụ tên — đuôi .json tự suy format JSON", insert: "/export my-chat.json" },
    ]
  }

  const tokens = rest.split(" ")
  const last = tokens[tokens.length - 1]!
  const head = tokens.slice(0, -1).join(" ")

  // "/export [--format] " / "/export report --format " — pick the value.
  if (trailing && (last === "--format" || last === "--format="))
    return prefixOk(head) ? formatRows(head) : []
  // "/export --format j" — filter values; an exact value is complete.
  if (!trailing && tokens.length >= 2 && tokens[tokens.length - 2] === "--format") {
    const prefix = tokens.slice(0, -2).join(" ")
    const exact = EXPORT_FORMAT_ROWS.some((r) => r.format === last.toLowerCase())
    return !exact && prefixOk(prefix) ? formatRows(prefix, last) : []
  }
  // "/export --format=j" — same, normalized on pick.
  if (!trailing && last.startsWith("--format=")) {
    const value = last.slice("--format=".length)
    const exact = EXPORT_FORMAT_ROWS.some((r) => r.format === value.toLowerCase())
    return !exact && prefixOk(head) ? formatRows(head, value) : []
  }
  // "/export --" / "/export report --f" — the flag itself.
  if (!trailing && last.startsWith("-"))
    return "--format".startsWith(last) && prefixOk(head) ? formatRows(head) : []

  if (trailing) {
    const parsed = parseExportArg(rest)
    if (!parsed.ok) return []
    // "/export report " — run with the default format, or pick one.
    if (parsed.value.name && !parsed.value.format)
      return [runRow(`/export ${rest}`, "Export với tên này, format mặc định"), ...formatRows(rest)]
    // "/export --format json " — run bare, or add a name.
    if (!parsed.value.name && parsed.value.format)
      return [
        runRow(`/export ${rest}`, `Export ${parsed.value.format} ngay, tên tự sinh`),
        { key: "export:example:name", label: "my-chat",
          desc: "Ví dụ tên file — sửa tuỳ ý", insert: `/export ${rest} my-chat` },
      ]
  }
  return []
}

/** Suggestions for the composer text: commands first, then each command's
 *  arguments, so nobody has to remember policies or account names. */
export function slashSuggestions(
  text: string, accounts: Account[], activeAccountId: string,
  global?: AutoApprovePolicy | null,
): SlashSuggestion[] {
  if (!text.startsWith("/") || text.includes("\n")) return []

  if (/^\/\S*$/.test(text)) {
    const q = text.slice(1)
    return SLASH
      .map((c) => ({ c, score: q ? fuzzyScore(q, c.cmd.slice(1)) : 0 }))
      .filter((x) => x.score >= 0)
      .sort((a, b) => b.score - a.score)
      .map(({ c }) => ({
        key: `cmd:${c.cmd}`,
        label: c.cmd,
        args: c.args || undefined,
        desc: c.desc,
        insert: c.cmd + (c.args ? " " : ""),
        submit: !c.args,
      }))
  }

  const m = text.match(/^\/([a-z][a-z-]*)\s+(.*)$/s)
  if (!m) return []
  const cmd = m[1]!.toLowerCase()
  const rest = m[2]!

  if (cmd === "auto-approve") return autoApproveSuggestions(rest, accounts, activeAccountId, global)
  if (cmd === "account" || cmd === "remove-account" || cmd === "rename-account") {
    return accountSuggestions(norm(rest), accounts, activeAccountId,
      (value) => `/${cmd} ${value}`, (a) => policyDesc(a, global))
  }
  if (cmd === "attach") return attachSuggestions(rest)
  if (cmd === "export") return exportSuggestions(rest)
  return []
}

/** Orchestrator chat commands: /goal asks for a proposal, the rest are
 *  handled locally by the controller (board summary, kill switch). */
export const ORCH_SLASH = [
  { cmd: "/goal", args: "[--fast] [@worker] <description>", desc: "Propose a goal (--fast skips questions)" },
  { cmd: "/status", args: "", desc: "Board summary, right here in chat" },
  { cmd: "/login", args: "", desc: "Pick a browser profile to sign in / import" },
  { cmd: "/alias", args: "@old new", desc: "Rename an @alias (account, goal, task)" },
  { cmd: "/export", args: "[tên] [--format md|json|html]", desc: "Export the orchestrator chat to a file" },
  { cmd: "/pause", args: "", desc: "Pause all orchestration (kill switch)" },
  { cmd: "/resume", args: "", desc: "Resume orchestration" },
]

/** Suggestions for the orchestrator composer, same shape as slashSuggestions. */
export function orchSlashSuggestions(text: string): SlashSuggestion[] {
  if (!text.startsWith("/") || text.includes("\n")) return []
  if (!/^\/\S*$/.test(text)) {
    // Arguments are free text and get out of the way — except /export,
    // whose format/name suggestions match the main composer's.
    const m = text.match(/^\/export\s+(.*)$/s)
    return m ? exportSuggestions(m[1]!) : []
  }
  const q = text.slice(1)
  return ORCH_SLASH
    .map((c) => ({ c, score: q ? fuzzyScore(q, c.cmd.slice(1)) : 0 }))
    .filter((x) => x.score >= 0)
    .sort((a, b) => b.score - a.score)
    .map(({ c }) => ({
      key: `orch:${c.cmd}`,
      label: c.cmd,
      args: c.args || undefined,
      desc: c.desc,
      insert: c.cmd + (c.args ? " " : ""),
      submit: !c.args,
    }))
}

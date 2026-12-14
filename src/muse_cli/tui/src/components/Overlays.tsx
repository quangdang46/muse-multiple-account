import { TextAttributes, type BoxRenderable, type InputRenderable, type ScrollBoxRenderable } from "@opentui/core"
import { useKeyboard, useRenderer } from "@opentui/react"
import { useLayoutEffect, useMemo, useRef, useState, type ReactNode } from "react"
import { copyText } from "../clipboard"
import { accountActivity, accountStatusLabel, accountsStatusSummary, isWorkingKind, pendingApprovals } from "../account-status"
import { accountAutoApprove, approvalAutoApproveReason } from "../auto-approve"
import { approvalExpired, sameApprovalOption, type Controller } from "../controller"
import { useApp, useDims, useNow, useRenderBlock, useS, useSyntaxStyle, useTick } from "../context"
import type { Account, Approval, ApprovalOption } from "../protocol"
import { accountPill, accountUsageError, accountUsagePercent, clock, cookieExpiry, fuzzyScore, hasUsageError, meterBar, plural, quotePreview, truncate, usageBadge, usageErrorShort, usageLevel, whenAgo, width, windowOf } from "../format"
import { accountAlias, accountErrorReason, accountNeedsLogin, accountSourceLabel } from "../mentions"
import { SIDEBAR_MIN, VIEWS, sidebarVisible, type AccountNotice, type DetailBody, type State } from "../store"
import { theme } from "../theme"
import { Kbd, spinner } from "./common"
import { TaskHistory } from "./Panels"

type Cmd = { id: string; group: string; icon?: string; label: string; hint?: string; run: () => void }

export function paletteCommands(ctl: Controller, s: State, width = 120): Cmd[] {
  const shown = sidebarVisible(s, width)
  const cmds: Cmd[] = []
  VIEWS.forEach((v, i) => cmds.push({ id: `go-${v.id}`, group: "Go to", icon: v.icon, label: v.label, hint: `Alt+${i + 1}`, run: () => ctl.go(v.id) }))
  const sid = s.chat.session_id
  cmds.push(
    { id: "new", group: "Actions", label: "New chat", hint: "Ctrl+N", run: () => ctl.setOverlay({ kind: "prompt", title: "New chat", placeholder: "What's it about?", initial: "", action: "new_chat" }) },
    { id: "main", group: "Actions", label: "Back to main chat", run: () => ctl.openChat({ session_id: null, title: "main chat" }) },
    { id: "copy", group: "Actions", label: "Copy a message…", hint: "drag to copy", run: () => ctl.setOverlay({ kind: "copy" }) },
  )
  if (width >= SIDEBAR_MIN) {
    cmds.push({ id: "browse-chats", group: "Actions", label: "Browse all chats", run: () => ctl.store.set({ sidebarPeek: true, focus: "sidebar" }) })
  }
  if (s.view === "chat") {
    cmds.push({ id: "quote", group: "Actions", label: "Quote a message…", hint: "Ctrl+R", run: () => ctl.quoteMessage() })
  }
  if (s.dictation !== "idle") {
    cmds.push({ id: "dictate-stop", group: "Actions", label: s.dictation === "recording" ? "Stop dictation" : "Cancel dictation", hint: "Ctrl+G", run: () => ctl.toggleDictation() })
  } else if (s.view === "chat") {
    cmds.push({ id: "dictate", group: "Actions", label: "Dictate a message", hint: "Ctrl+G", run: () => ctl.toggleDictation() })
  }
  if (s.voiceCall === "connecting" || s.voiceCall === "installing" || s.voiceCall === "active") {
    cmds.push({ id: "hang-up", group: "Actions", label: "Hang up", hint: "Ctrl+T", run: () => void ctl.stopVoiceCall() })
  } else if (s.voiceCall === "idle" && s.view === "chat") {
    cmds.push({ id: "call", group: "Actions", label: "Call Muse", hint: "Ctrl+T", run: () => void ctl.startVoiceCall() })
  }
  if (sid) {
    const cur = s.sessions.data?.find((x) => x.session_id === sid)
    cmds.push(
      { id: "rename", group: "Actions", label: "Rename this chat", run: () => ctl.setOverlay({ kind: "prompt", title: "Rename chat", placeholder: "New title", initial: s.chat.title, action: "rename" }) },
      { id: "pin", group: "Actions", label: cur?.pinned ? "Unpin this chat" : "Pin this chat", run: () => ctl.sessionOp(cur?.pinned ? "unpin" : "pin", sid) },
      {
        id: "archive",
        group: "Actions",
        label: "Archive this chat",
        run: () => ctl.setOverlay({ kind: "confirm", title: "Archive this chat?", body: `“${s.chat.title}” moves out of your list. Ctrl+Z right after brings it back; later, restore it on muse.ai.`, confirm: "Archive", run: () => ctl.sessionOp("archive", sid) }),
      },
      {
        id: "delete",
        group: "Actions",
        label: "Delete this chat",
        run: () => ctl.setOverlay({ kind: "confirm", title: "Delete this chat?", body: `“${s.chat.title}” and its messages are deleted for good.`, confirm: "Delete", danger: true, run: () => ctl.sessionOp("delete", sid) }),
      },
    )
  }
  cmds.push(
    { id: "older", group: "Actions", label: "Load older messages", run: () => (ctl.go("chat"), ctl.loadOlder()) },
    { id: "export-chat", group: "Actions",
      label: s.view === "orchestrator" ? "Export orchestrator chat to a file" : "Export this chat to a file",
      hint: "/export [tên] [--format md|json|html]",
      run: () => void ctl.exportChat("", s.view === "orchestrator" ? "orchestrator" : "chat") },
    { id: "sidebar", group: "Actions", label: shown ? "Hide the chat list" : "Show the chat list", hint: "Ctrl+B", run: () => ctl.store.set({ sidebarOpen: !shown, sidebarPeek: false }) },
    { id: "refresh", group: "Actions", label: "Refresh chats", run: () => ctl.refreshSessions() },
    { id: "retry-quota", group: "Actions", label: "Retry quota refresh", hint: "Ctrl+U", run: () => void ctl.retryUsage() },
    { id: "rescan-chrome", group: "Accounts", icon: "⟳", label: "Rescan Chrome profiles (auto-import accounts)", run: () => void ctl.syncChromeAccounts() },
    { id: "login-profiles", group: "Accounts", icon: "◉", label: "Login: pick a browser profile (/login)", run: () => ctl.openLoginPicker(s.view === "orchestrator" ? "orchestrator" : "chat") },
    { id: "help", group: "Actions", label: "Keys and commands", hint: "F1", run: () => ctl.setOverlay({ kind: "help" }) },
    { id: "quit", group: "Actions", label: "Quit", hint: "Ctrl+Q", run: () => ctl.onQuit() },
  )
  cmds.push({ id: "accounts-overview", group: "Accounts", icon: "▦", label: "Accounts overview",
    hint: `${s.accounts.length} account${s.accounts.length === 1 ? "" : "s"}`,
    run: () => ctl.openAccountsOverview() })
  s.accounts.forEach((a, i) => {
    const badges = [a.approvals ? `${a.approvals} approval${a.approvals > 1 ? "s" : ""}` : "",
      a.unread ? `${a.unread} new` : "", a.connection === "auth_needed" ? "sign in" : ""]
      .filter(Boolean).join(" · ")
    cmds.push({
      id: `account-${a.id}`, group: "Accounts", icon: a.id === s.activeAccountId ? "●" : "○",
      label: a.id === s.activeAccountId ? `${a.label} (current)` : `Switch to ${a.label}`,
      hint: badges || `Ctrl+${i + 1}`,
      run: () => void ctl.switchAccount(a.id),
    })
  })
  s.accounts.forEach((a) => {
    const badge = usageBadge(a.usage)
    cmds.push({
      id: `usage-${a.id}`, group: "Accounts", icon: "◔",
      label: `Usage: ${a.label}${badge ? ` — ${badge}` : ""}`,
      hint: a.usage?.plan
        ? (hasUsageError(a) && accountUsagePercent(a) === undefined
          ? `${a.usage.plan} · quota unavailable${usageErrorShort(a) ? ` (${usageErrorShort(a)})` : ""}`
          : a.usage.plan)
        : (hasUsageError(a) ? "quota unavailable" : undefined),
      run: () => void ctl.showUsage(a.id),
    })
  })
  cmds.push({
    id: "auto-approve-status", group: "Accounts", icon: "✓",
    label: `Auto-approve status: ${s.accounts.map((a) =>
      `${a.label} ${accountAutoApprove(a, s.autoApproveGlobal).badge}`).join(" · ") || "no accounts"}` +
      `${s.autoApproveGlobal ? ` · global default aa:${s.autoApproveGlobal}` : ""}`,
    hint: "/auto-approve",
    run: () => ctl.showAutoApproveStatus(),
  })
  for (const policy of ["all", "safe", "off"] as const) {
    cmds.push({
      id: `auto-approve-global-${policy}`, group: "Accounts", icon: "✓",
      label: `Auto-approve ${policy} --all-accounts (mọi account)`,
      hint: policy === "off" ? "aa:off ⚠ mọi card hỏi" : "money/delete/send always ask",
      run: () => void ctl.setAutoApproveAll(policy),
    })
  }
  if (s.approvals.length) cmds.push({
    id: "approvals-review", group: "Actions", icon: "⚠",
    label: `Review approvals (${s.approvals.length}) — refreshes auto-approve first`,
    hint: "F2",
    run: () => void ctl.openApprovals(),
  })
  s.accounts.forEach((a) => {
    const policy = accountAutoApprove(a, s.autoApproveGlobal)
    cmds.push({
      id: `rename-account-${a.id}`, group: "Accounts", icon: "✎",
      label: `Rename account: ${a.label}`, hint: "r in /accounts",
      run: () => ctl.promptRenameAccount(a.id),
    })
    cmds.push({
      id: `auto-approve-${a.id}`, group: "Accounts", icon: "✓",
      label: `Auto-approve: ${a.label} — ${policy.policy} (cycle off→safe→all)`,
      hint: policy.policy === "off" ? "aa:off ⚠ luôn hỏi F2" : "money/delete/send always ask",
      run: () => ctl.cycleAutoApprove(a.id),
    })
    if (policy.policy !== "off") cmds.push({
      id: `auto-approve-off-${a.id}`, group: "Accounts", icon: "✕",
      label: `Turn auto-approve off: ${a.label}`,
      run: () => void ctl.setAutoApprove(a.id, "off"),
    })
    cmds.push({
      id: `remove-account-${a.id}`, group: "Accounts", icon: "✕",
      label: `Remove account: ${a.label}`, hint: "x in /accounts",
      run: () => ctl.confirmRemoveAccount(a.id),
    })
  })
  cmds.push({ id: "add-account", group: "Accounts", label: "Add account…",
    run: () => ctl.setOverlay({ kind: "prompt", title: "Add account", placeholder: "Label, e.g. work", initial: "", action: "add_account" }) })
  for (const x of s.sessions.data ?? []) {
    const main = !x.session_id
    cmds.push({
      id: `chat-${x.session_id ?? "main"}`,
      group: "Chats",
      icon: main ? "⌂" : x.pinned ? "★" : "▱",
      label: main ? "Main chat" : x.title || "Untitled chat",
      hint: x.unread ? `${x.unread} new` : undefined,
      run: () => ctl.openChat({ session_id: x.session_id, title: x.title }),
    })
  }
  return cmds
}

// The one place a modal's width is clamped, so rows can size their text by it.
function modalWidth(width: number, dims: { width: number }): number {
  return Math.min(width, dims.width - 4)
}

// Both list pickers show a centred window of at most 12 rows.
function listWindow<T>(list: T[], sel: number, dims: { height: number }): { sel: number; start: number; view: T[] } {
  const max = Math.max(1, Math.min(12, dims.height - Math.floor(dims.height * 0.12) - 12))
  const at = Math.max(0, Math.min(sel, list.length - 1))
  return { sel: at, ...windowOf(list, at, max) }
}

// ↑↓ / Ctrl+P Ctrl+N move, Enter picks; Esc is handled by the app.
function useListKeys(length: number, sel: number, move: (i: number) => void, pick: (i: number) => void) {
  useKeyboard((key) => {
    if (key.name === "up" || (key.ctrl && key.name === "p")) {
      move(Math.max(0, sel - 1))
      key.preventDefault()
    } else if (key.name === "down" || (key.ctrl && key.name === "n")) {
      move(Math.max(0, Math.min(length - 1, sel + 1)))
      key.preventDefault()
    } else if (key.name === "return") {
      key.preventDefault()
      pick(sel)
    }
  })
}

function Modal(props: { width: number; title?: string; children: ReactNode; borderColor?: string; top?: number }) {
  const dims = useDims()
  const w = modalWidth(props.width, dims)
  return (
    <box position="absolute" left={0} top={0} width="100%" height="100%" alignItems="center" zIndex={50}>
      <box height={props.top ?? Math.max(1, Math.floor(dims.height * 0.12))} />
      <box
        width={w}
        border
        borderStyle="rounded"
        borderColor={props.borderColor ?? theme.divider}
        backgroundColor={theme.card}
        flexDirection="column"
        paddingX={2}
      >
        {props.title ? (
          <box height={2} paddingTop={1} flexShrink={0}>
            <text fg={theme.text} attributes={TextAttributes.BOLD} wrapMode="none" selectable={false}>
              {truncate(props.title, w - 6)}
            </text>
          </box>
        ) : null}
        {props.children}
      </box>
    </box>
  )
}

export function Palette(props: { query: string }) {
  const { ctl } = useApp()
  const sessions = useS((x) => x.sessions)
  const accounts = useS((x) => x.accounts)
  const chat = useS((x) => x.chat)
  const sidebarOpen = useS((x) => x.sidebarOpen)
  const space = useS((x) => x.view)
  const [q, setQ] = useState(props.query)
  const [idx, setIdx] = useState(0)
  const dims = useDims()
  const all = useMemo(() => paletteCommands(ctl, ctl.store.get(), dims.width), [ctl, sessions, accounts, chat, sidebarOpen, space, dims.width])
  const list = useMemo(() => {
    if (!q.trim()) return all
    return all
      .map((c) => ({ c, score: fuzzyScore(q, c.label + " " + c.group) }))
      .filter((x) => x.score >= 0)
      .sort((a, b) => b.score - a.score)
      .map((x) => x.c)
  }, [q, all])
  const { sel, start, view } = listWindow(list, idx, dims)
  useListKeys(list.length, sel, setIdx, (i) => {
    ctl.setOverlay(null)
    list[i]?.run()
  })

  const w = modalWidth(62, dims)
  return (
    <Modal width={62} title="Command palette">
      <box flexDirection="row" height={1} paddingX={1} backgroundColor={theme.bg}>
        <text fg={theme.link} flexShrink={0}>{"Search  "}</text>
        <input
          focused
          value={props.query}
          placeholder=" Chats, spaces and actions"
          placeholderColor={theme.textFaint}
          textColor="#FFFFFF"
          focusedTextColor="#FFFFFF"
          backgroundColor={theme.bg}
          focusedBackgroundColor={theme.bg}
          cursorColor={theme.text}
          cursorStyle={{ style: "block", blinking: false }}
          onInput={(v) => {
            setQ(v)
            setIdx(0)
          }}
          flexGrow={1}
        />
      </box>
      <box height={1} />
      {view.map((c, i) => {
        const on = start + i === sel
        const prev = start + i > 0 ? list[start + i - 1] : undefined
        const header = !q.trim() && c.group !== prev?.group
        const hint = c.hint ?? (q.trim() ? c.group : "")
        return (
          <box key={c.id} flexDirection="column">
            {header ? (
              <text fg={theme.textMuted} attributes={TextAttributes.BOLD}>
                {c.group.toUpperCase()}
              </text>
            ) : null}
            <box
              flexDirection="row"
              height={1}
              backgroundColor={on ? theme.selection : undefined}
              onMouseDown={() => {
                ctl.setOverlay(null)
                c.run()
              }}
            >
              <text fg={theme.link} flexShrink={0}>{on ? "› " : "  "}</text>
              {c.icon ? <text fg={theme.textMuted} flexShrink={0}>{`${c.icon} `}</text> : null}
              <text fg={on ? theme.text : theme.textSoft} attributes={on ? TextAttributes.BOLD : 0} wrapMode="none">
                {truncate(c.label, w - 12 - width(hint))}
              </text>
              <box flexGrow={1} />
              <text fg={on ? theme.textSoft : theme.textFaint} flexShrink={0}>{hint}</text>
              <text>{" "}</text>
            </box>
          </box>
        )
      })}
      {!list.length ? <text fg={theme.textMuted}>Nothing matches. Try another word.</text> : null}
      <box flexDirection="row" gap={1} marginTop={1}>
        <Kbd k="↑↓" label="Move" dim />
        {list.length ? <Kbd k="↵" label={list[sel]?.group === "Actions" ? "Run" : "Open"} dim /> : null}
        <box flexGrow={1} />
        <Kbd k="Esc" label="Close" dim />
      </box>
    </Modal>
  )
}

export function CopyMode() {
  const { ctl } = useApp()
  const renderer = useRenderer()
  const messages = useS((s) => s.messages)
  const items = useMemo(() => messages.filter((m) => m.text.trim()), [messages])
  // Follow the newest message until the user moves the picker.
  const [pickedSeq, setPickedSeq] = useState<number | null>(null)
  const dims = useDims()
  const max = Math.max(1, Math.min(12, dims.height - Math.floor(dims.height * 0.12) - 12))
  const last = Math.max(0, items.length - 1)
  const sel = pickedSeq === null ? last : items.findIndex((m) => m.seq === pickedSeq)
  const start = Math.max(0, Math.min((sel < 0 ? last : sel) - Math.floor(max / 2), items.length - max))
  const view = items.slice(start, start + max)
  const w = modalWidth(78, dims)

  const copy = (m: (typeof items)[number]) => {
    ctl.setOverlay(null)
    void copyText(renderer, m.text).then((ok) =>
      ctl.toast(ok ? `Copied ${m.role === "user" ? "your message" : "Muse's reply"}` : "This terminal can't set the clipboard", ok ? "success" : "error"))
  }

  useKeyboard((key) => {
    if (!items.length) return
    const up = key.name === "up" || (key.ctrl && key.name === "p")
    const down = key.name === "down" || (key.ctrl && key.name === "n")
    if (up || down) {
      const next = sel < 0 ? last : Math.max(0, Math.min(last, sel + (up ? -1 : 1)))
      if (next !== sel) setPickedSeq(items[next]!.seq)
      key.preventDefault()
    } else if (key.name === "return") {
      key.preventDefault()
      const m = items[sel]
      if (m) copy(m)
    }
  })

  return (
    <Modal width={78} title="Copy text">
      <text fg={theme.textMuted} selectable={false}>Pick a message; Enter or click copies its text, Markdown included.</text>
      <box height={1} />
      {view.map((m, i) => {
        const on = start + i === sel
        const first = m.text.split("\n").find((l) => l.trim()) ?? ""
        return (
          <box
            key={m.seq}
            flexDirection="row"
            height={1}
            backgroundColor={on ? theme.selection : undefined}
            onMouseDown={() => copy(m)}
          >
            <text fg={theme.link} flexShrink={0} selectable={false}>{on ? "› " : "  "}</text>
            <text fg={theme.textMuted} flexShrink={0} selectable={false}>{m.role === "user" ? "You  " : "Muse "}</text>
            <text fg={on ? theme.text : theme.textSoft} attributes={on ? TextAttributes.BOLD : 0} wrapMode="none" flexShrink={1} selectable={false}>
              {truncate(first.trim(), Math.max(1, w - 26))}
            </text>
            <box flexGrow={1} />
            <text fg={theme.textFaint} flexShrink={0} selectable={false}>{clock(m.at_ms)}</text>
            <text>{" "}</text>
          </box>
        )
      })}
      {!items.length ? <text fg={theme.textMuted}>No messages to copy yet.</text> : null}
      <box flexDirection="row" gap={1} marginTop={1}>
        <Kbd k="↑↓" label="Move" dim />
        <Kbd k="↵" label="Copy" dim />
        <box flexGrow={1} />
        <Kbd k="Esc" label="Close" dim />
      </box>
    </Modal>
  )
}

// Picks a message to quote with the next reply; Enter arms the quote and
// returns to the composer, Esc cancels.
export function QuoteMode() {
  const { ctl } = useApp()
  const renderer = useRenderer()
  const messages = useS((s) => s.messages)
  // Only what a row shows: the picker never needs the full message bodies.
  const items = useMemo(
    () => messages.map((m) => ({ seq: m.seq, id: m.id, role: m.role, at_ms: m.at_ms, first: quotePreview(m) }))
      .filter((m) => m.id && m.first),
    [messages],
  )
  // Follow the newest message until the user moves the picker.
  const [picked, setPicked] = useState<number | null>(null)
  const dims = useDims()
  const { sel, start, view } = listWindow(items, picked ?? items.length - 1, dims)

  const quote = (m: (typeof items)[number]) => {
    ctl.setQuote({ id: m.id, role: m.role })
    renderer.clearSelection()
  }
  useListKeys(items.length, sel, setPicked, (i) => {
    const m = items[i]
    if (m) quote(m)
  })

  const w = modalWidth(78, dims)
  return (
    <Modal width={78} title="Quote a message">
      <text fg={theme.textMuted} selectable={false}>Pick a message to quote with your next reply.</text>
      <box height={1} />
      {view.map((m, i) => {
        const on = start + i === sel
        return (
          <box
            key={m.seq}
            flexDirection="row"
            height={1}
            backgroundColor={on ? theme.selection : undefined}
            onMouseDown={() => quote(m)}
          >
            <text fg={theme.link} flexShrink={0} selectable={false}>{on ? "› " : "  "}</text>
            <text fg={theme.textMuted} flexShrink={0} selectable={false}>{m.role === "user" ? "You  " : "Muse "}</text>
            <text fg={on ? theme.text : theme.textSoft} attributes={on ? TextAttributes.BOLD : 0} wrapMode="none" flexShrink={1} selectable={false}>
              {truncate(m.first, Math.max(1, w - 26))}
            </text>
            <box flexGrow={1} />
            <text fg={theme.textFaint} flexShrink={0} selectable={false}>{clock(m.at_ms)}</text>
            <text>{" "}</text>
          </box>
        )
      })}
      {!items.length ? <text fg={theme.textMuted}>No messages to quote yet.</text> : null}
      <box flexDirection="row" gap={1} marginTop={1}>
        <Kbd k="↑↓" label="Move" dim />
        <Kbd k="↵" label="Quote" dim />
        <box flexGrow={1} />
        <Kbd k="Esc" label="Cancel" dim />
      </box>
    </Modal>
  )
}

export function ApprovalBar(props: { width: number; inset: number }) {
  const { ctl } = useApp()
  const approvals = useS((s) => s.approvals)
  const accounts = useS((s) => s.accounts)
  const global = useS((s) => s.autoApproveGlobal)
  const refreshing = useS((s) => s.approvalsRefreshing)
  if (!approvals.length) return null
  const a = approvals[0]!
  const account = accounts.find((x) => x.id === a.account_id)
  const reason = approvalAutoApproveReason(a, account, global)
  return (
    <box
      flexDirection="column"
      marginX={props.inset}
      marginBottom={1}
      paddingX={1}
      backgroundColor={theme.card}
      border={["left"]}
      borderStyle="heavy"
      borderColor={theme.yellow}
      onMouseDown={() => void ctl.openApprovals()}
    >
      <box flexDirection="row" alignItems="center" gap={1}>
        <text fg={theme.yellow} attributes={TextAttributes.BOLD} selectable={false}>⚠</text>
        <text fg={theme.text} attributes={TextAttributes.BOLD} selectable={false}>
          {approvals.length === 1 ? "Approval needed" : `${plural(approvals.length, "approval")} waiting`}
        </text>
        <text fg={theme.textSoft} selectable={false} wrapMode="none" flexShrink={1}>
          {truncate(a.account_label ? `${a.account_label}: ${a.action}` : a.action, Math.max(8, props.width - 42))}
        </text>
        <box flexGrow={1} />
        <Kbd k="F2" label={refreshing ? "Checking…" : "Review"} dim />
      </box>
      <text fg={theme.yellow} selectable={false} wrapMode="none" flexShrink={1}>
        {truncate(`Không tự duyệt: ${reason}`, Math.max(16, props.width - props.inset * 2 - 4))}
      </text>
    </box>
  )
}

export function Approvals() {
  const { ctl } = useApp()
  const approvals = useS((s) => s.approvals)
  const accounts = useS((s) => s.accounts)
  const global = useS((s) => s.autoApproveGlobal)
  const refreshing = useS((s) => s.approvalsRefreshing)
  const renderer = useRenderer()
  const dims = useDims()
  const now = useNow(1000)
  const scroll = useRef<ScrollBoxRenderable>(null)
  const [selectedId, setSelectedId] = useState<string | null>(null)
  const [choice, setChoice] = useState<{ approval: Approval; option: ApprovalOption } | null>(null)
  const [busy, setBusy] = useState(false)
  const sending = useRef(false)
  const max = Math.max(1, Math.min(3, dims.height - 30))
  const current = approvals.find((a) => a.id === selectedId) ?? approvals[0]
  const sel = current ? approvals.indexOf(current) : 0
  const { start, view } = windowOf(approvals, sel, max)
  const modalWidth = Math.min(84, dims.width - 4)
  const innerWidth = modalWidth - 6
  const optionLabels = current?.options.map((o) =>
    [o.label || o.kind, o.scope ? `(${o.scope})` : ""].filter(Boolean).join(" ").replace(/\s+/g, " ").trim()) ?? []
  const expired = current ? approvalExpired(current, now) : false
  const canReview = dims.height >= 9 && innerWidth >= 22
  // The top inset, borders, title, and three sections' spacing/labels take 10 rows.
  const available = dims.height - 10 - view.length
  const canChoose = canReview && !expired && optionLabels.length > 0 && optionLabels.length < available &&
    optionLabels.every((label) => label && width(label) + 4 <= innerWidth)
  const detailHeight = Math.max(0, Math.min(22, available - (canChoose ? optionLabels.length : 0)))
  const chosen = current && canChoose && choice?.approval === current
    ? current.options.findIndex((o) => sameApprovalOption(o, choice.option)) : -1
  if (choice && chosen < 0) setChoice(null)
  const labelWidth = current?.details.length
    ? Math.min(20, Math.max(8, ...current.details.map((d) => width(d.label))) + 2)
    : 10

  useLayoutEffect(() => { scroll.current?.scrollTo(0) }, [current])

  const decide = async (a: Approval, option: ApprovalOption) => {
    if (sending.current || approvalExpired(a)) return
    sending.current = true
    setBusy(true)
    try {
      await ctl.decideApproval(a, option)
    } finally {
      sending.current = false
      setBusy(false)
    }
  }

  useKeyboard((key) => {
    if (key.name === "r") {
      key.preventDefault()
      void ctl.refreshApprovals()
      return
    }
    if (!current) return
    if (key.name === "up" || (key.ctrl && key.name === "p")) {
      const id = approvals[Math.max(0, sel - 1)]!.id
      if (id !== current.id) setChoice(null)
      setSelectedId(id)
      key.preventDefault()
    } else if (key.name === "down" || (key.ctrl && key.name === "n")) {
      const id = approvals[Math.min(approvals.length - 1, sel + 1)]!.id
      if (id !== current.id) setChoice(null)
      setSelectedId(id)
      key.preventDefault()
    } else if (["pageup", "pagedown", "home", "end"].includes(key.name)) {
      const box = scroll.current
      if (box) {
        if (key.name === "home" || key.name === "end") box.scrollTo(key.name === "home" ? 0 : box.scrollHeight)
        else box.scrollBy((key.name === "pageup" ? -1 : 1) * Math.max(1, box.viewport.height - 1))
      }
      key.preventDefault()
    } else if (["left", "right", "return"].includes(key.name)) {
      key.preventDefault()
      // A resize can arrive before React has painted the new layout.
      if (!canChoose || approvalExpired(current) || renderer.width !== dims.width || renderer.height !== dims.height) return
      if (key.name === "return") {
        if (chosen >= 0) void decide(current, current.options[chosen]!)
      } else {
        const count = current.options.length
        const delta = key.name === "right" ? 1 : -1
        const base = chosen >= 0 ? chosen : delta === 1 ? -1 : 0
        setChoice({ approval: current, option: current.options[(base + delta + count) % count]! })
      }
    }
  })

  if (!canReview) {
    return <Modal width={84} top={1}><text fg={theme.textMuted}>Resize to review approvals.</text></Modal>
  }
  return (
    <Modal width={84} top={1} title="Approvals">
      {view.map((a, i) => {
        const on = start + i === sel
        const left = a.expires_at_ms && a.expires_at_ms > 0 ? Math.max(0, a.expires_at_ms - now) : null
        const when = left === null ? "" : left > 0 ? `${Math.ceil(left / 60000)}m left` : "expired"
        return (
          <box key={a.id} flexDirection="row" height={1} flexShrink={0} paddingX={1} backgroundColor={on ? theme.selection : undefined}>
            <text fg={on ? "#FFFFFF" : theme.yellow} selectable={false}>{on ? "› " : "  "}</text>
            <text fg={on ? "#FFFFFF" : theme.text} attributes={TextAttributes.BOLD} wrapMode="none" flexShrink={1} selectable={false}>
              {truncate(a.account_label ? `${a.account_label}: ${a.action}` : a.action, modalWidth - 26)}
            </text>
            <box flexGrow={1} />
            <text fg={accountAutoApprove(accounts.find((x) => x.id === a.account_id), global).policy === "off"
                ? theme.red : theme.textMuted}
              attributes={TextAttributes.BOLD} wrapMode="none" selectable={false}>
              {`${accountAutoApprove(accounts.find((x) => x.id === a.account_id), global).badge}  `}
              {a.session_id ? `${truncate(a.session_id, 10)}  ` : ""}{when}
            </text>
          </box>
        )
      })}
      {current && detailHeight > 0 ? (
        <scrollbox ref={scroll} marginTop={1} height={detailHeight} flexShrink={0}
          contentOptions={{ flexDirection: "column", gap: 1, paddingX: 1 }}
          verticalScrollbarOptions={{ trackOptions: { foregroundColor: theme.hover, backgroundColor: theme.card } }}>
          <text fg={theme.text} attributes={TextAttributes.BOLD} wrapMode="word" selectable={false}>{current.title}</text>
          {current.summary && current.summary !== current.title ? (
            <text fg={theme.textSoft} wrapMode="word" selectable={false}>{current.summary}</text>
          ) : null}
          <text fg={theme.yellow} attributes={TextAttributes.BOLD} wrapMode="word" selectable={false}>
            {`⚠ Không tự duyệt: ${approvalAutoApproveReason(
              current, accounts.find((x) => x.id === current.account_id), global)}`}
          </text>
          {current.details.length ? (
            <box flexDirection="column">
              {current.details.map((d, i) => (
                <box key={`${d.label}-${i}`} flexDirection="row" gap={1}>
                  <text fg={theme.textMuted} width={labelWidth} wrapMode="word" flexShrink={0} selectable={false}>{d.label}</text>
                  <text fg={theme.text} wrapMode="word" flexShrink={1} selectable={false}>{d.value}</text>
                </box>
              ))}
            </box>
          ) : null}
        </scrollbox>
      ) : null}
      <text marginTop={1} height={1} flexShrink={0} fg={theme.textMuted} wrapMode="none" selectable={false}>
        {!current ? "No approvals waiting." : expired ? "This approval has expired." : !optionLabels.length
          ? "No decisions were offered." : !canChoose ? "Resize to show all choices." : "←/→ Choose an option, Enter to send"}
      </text>
      {canChoose ? optionLabels.map((label, i) => {
        const on = i === chosen
        return (
          <text key={i} height={1} flexShrink={0} wrapMode="none" selectable={false}
            fg={on ? "#FFFFFF" : theme.link} bg={on ? theme.selection : undefined} attributes={TextAttributes.BOLD}>
            {on ? `‹ ${label} ›` : `  ${label}`}
          </text>
        )
      }) : null}
      <text marginTop={1} height={1} flexShrink={0} fg={theme.textMuted} wrapMode="none" selectable={false}>
        {busy ? "Sending…" : refreshing
          ? "Đang kiểm tra auto-approve với backend…"
          : truncate("↑/↓ Approval · PgUp/PgDn Details · r Refresh (re-checks auto-approve) · Esc Close", innerWidth)}
      </text>
    </Modal>
  )
}

export function Prompt(props: { title: string; placeholder: string; initial: string; action: "new_chat" | "rename" | "add_account" | "rename_account" | "orch_close_task" | "orch_send_instruction"; target?: string }) {
  const { ctl } = useApp()
  const chat = useS((s) => s.chat)
  const ref = useRef<InputRenderable>(null)
  const submit = (v: string) => {
    ctl.setOverlay(null)
    const target = props.target ?? chat.session_id
    if (props.action === "add_account") { if (v.trim()) void ctl.addAccount(v.trim()) }
    else if (props.action === "rename_account" && target) void ctl.renameAccount(target, v)
    else if (props.action === "new_chat") ctl.newChat(v.trim())
    else if (props.action === "rename" && target && v.trim() && v.trim() !== props.initial) ctl.sessionOp("rename", target, v.trim())
    else if (props.action === "orch_close_task" && target) ctl.orchCloseTask(target, v)
    else if (props.action === "orch_send_instruction" && target) ctl.orchSendInstruction(target, v)
  }
  return (
    <Modal width={60} title={props.title}>
      <box height={1} />
      <box border borderStyle="rounded" borderColor={theme.metaBlue} backgroundColor={theme.raised} paddingX={1} height={3}>
        <input
          ref={ref}
          focused
          value={props.initial}
          placeholder={props.placeholder}
          placeholderColor={theme.textMuted}
          textColor="#FFFFFF"
          focusedTextColor="#FFFFFF"
          backgroundColor={theme.raised}
          focusedBackgroundColor={theme.raised}
          cursorColor={theme.metaBlue}
          onSubmit={(v) => submit(String(v ?? ref.current?.value ?? ""))}
        />
      </box>
      <box flexDirection="row" gap={2} marginBottom={0}>
        <Kbd k="↵" label={props.action === "new_chat" ? "start chat" : props.action === "add_account" ? "add account" : props.action === "rename_account" ? "rename account" : props.action === "orch_close_task" ? "close task" : props.action === "orch_send_instruction" ? "send to worker" : "save"} dim />
        <Kbd k="esc" label="cancel" dim />
        {props.action === "new_chat" ? <text fg={theme.textFaint}>a title is optional</text> : null}
      </box>
    </Modal>
  )
}

export function Confirm(props: { title: string; body: string; confirm: string; danger?: boolean; run: () => void;
                                alt?: { label: string; run: () => void } }) {
  const { ctl } = useApp()
  useKeyboard((key) => {
    if (key.name === "return" || key.name === "y") {
      key.preventDefault()
      ctl.setOverlay(null)
      props.run()
    } else if (key.name === "p" && props.alt) {
      key.preventDefault()
      ctl.setOverlay(null)
      props.alt.run()
    } else if (key.name === "n") {
      ctl.setOverlay(null)
    }
  })
  const color = props.danger ? theme.red : theme.metaBlue
  return (
    <Modal width={58} title={props.title} borderColor={color} top={8}>
      <box height={1} />
      <text fg={theme.text} wrapMode="word">
        {props.body}
      </text>
      <box height={1} />
      <box flexDirection="row" gap={2}>
        <box onMouseDown={() => (ctl.setOverlay(null), props.run())}>
          <text>
            <span fg={theme.bg} bg={color}>{` ↵ ${props.confirm} `}</span>
          </text>
        </box>
        {props.alt ? (
          <box onMouseDown={() => (ctl.setOverlay(null), props.alt!.run())}>
            <text>
              <span fg={theme.red} bg={theme.raised}>{` p ${props.alt.label} `}</span>
            </text>
          </box>
        ) : null}
        <box onMouseDown={() => ctl.setOverlay(null)}>
          <text>
            <span fg={theme.text} bg={theme.raised}>{" esc Cancel "}</span>
          </text>
        </box>
      </box>
    </Modal>
  )
}

/** Connect notice: no manual sign-in flow — sign in at muse.ai in any
 *  Chrome profile, then rescan and the account imports itself. */
export function ConnectPrompt(props: { accountId: string; title: string; body: string }) {
  const { ctl } = useApp()
  const busy = useS((st) => st.syncBusy)
  const options = [
    { label: busy ? "Scanning Chrome profiles…" : "Rescan Chrome profiles",
      hint: "auto-import muse.ai logins",
      run: () => { if (!busy) void ctl.syncChromeAccounts() } },
  ]
  useListKeys(options.length, 0, () => {}, (i) => options[i]?.run())
  return (
    <Modal width={62} title={props.title} top={8}>
      <box height={1} />
      <text fg={theme.text} wrapMode="word">{props.body}</text>
      <box height={1} />
      {options.map((o) => (
        <box key={o.label} flexDirection="row" height={1}
          backgroundColor={theme.selection}
          onMouseDown={() => o.run()}>
          <text fg={theme.link} flexShrink={0}>{"› "}</text>
          <text fg={theme.text} attributes={TextAttributes.BOLD} wrapMode="none">{o.label}</text>
          <box flexGrow={1} />
          <text fg={theme.textFaint} flexShrink={0}>{o.hint}</text>
          <text>{" "}</text>
        </box>
      ))}
      <box flexDirection="row" gap={2} marginTop={1}>
        <Kbd k="↵" label="Rescan" dim />
        <Kbd k="esc" label="Cancel" dim />
      </box>
    </Modal>
  )
}

const PILL_COLOR = { ok: theme.green, warn: theme.yellow, crit: theme.red, muted: theme.textFaint } as const

/** Card-per-account overview (after muse-ai-connector's AccountLimitCard):
 *  status pill, quota meter, activity, cookie expiry, and per-account
 *  actions with a structured ok/error notice instead of silent failure. */
export function AccountsOverview(props: { index?: number; notice?: AccountNotice | null }) {
  const { ctl } = useApp()
  const accounts = useS((s) => s.accounts)
  const global = useS((s) => s.autoApproveGlobal)
  const activeAccountId = useS((s) => s.activeAccountId)
  const dims = useDims()
  const [idx, setIdx] = useState(props.index ?? 0)
  const [actionsFor, setActionsFor] = useState<string | null>(null)
  const [actionIdx, setActionIdx] = useState(0)
  const [notice, setNotice] = useState<AccountNotice | null>(props.notice ?? null)
  const [busyId, setBusyId] = useState<string | null>(null)
  const sel = Math.max(0, Math.min(idx, accounts.length - 1))
  const current = accounts[sel]

  const runCheck = async (a: Account) => {
    setBusyId(a.id)
    setNotice(null)
    try { setNotice(await ctl.checkAccount(a.id)) } finally { setBusyId(null) }
  }
  const confirmRemove = (a: Account, purge: boolean) => ctl.confirmRemoveAccount(a.id, purge)
  type Action = { label: string; short: string; hint: string; run: (a: Account) => void }
  const actions: Action[] = [
    { label: "Switch to this account", short: "Switch", hint: "s", run: (a) => { ctl.setOverlay(null); void ctl.switchAccount(a.id) } },
    { label: "Check now", short: "Check", hint: "c", run: (a) => { setActionsFor(null); void runCheck(a) } },
    { label: "Rescan Chrome profiles", short: "Rescan", hint: "l", run: () => { setActionsFor(null); void ctl.syncChromeAccounts() } },
    { label: "Auto-approve: cycle off → safe → all (this account)", short: "Auto✓", hint: "t", run: (a) => { setActionsFor(null); ctl.cycleAutoApprove(a.id) } },
    { label: "Auto-approve all: mọi account (global)", short: "AA all", hint: "", run: () => { setActionsFor(null); void ctl.setAutoApproveAll("all") } },
    { label: "Auto-approve status: mọi account", short: "AA ?", hint: "", run: () => ctl.showAutoApproveStatus() },
    { label: "Rename…", short: "Rename", hint: "r", run: (a) => ctl.promptRenameAccount(a.id) },
    { label: "Remove account…", short: "Remove", hint: "x", run: (a) => confirmRemove(a, false) },
    { label: "Remove + purge saved login…", short: "Purge", hint: "", run: (a) => confirmRemove(a, true) },
    { label: "Mở profile đăng nhập (browser profile nguồn)", short: "Mở profile", hint: "o",
      run: (a) => { setActionsFor(null); ctl.openAccountProfile(a) } },
    { label: "Back to cards", short: "Back", hint: "", run: () => setActionsFor(null) },
  ]
  const inActions = !!actionsFor && accounts.some((a) => a.id === actionsFor)
  const actionAccount = inActions ? accounts.find((a) => a.id === actionsFor)! : current

  useKeyboard((key) => {
    if (!current) return
    if (inActions) {
      if (key.name === "up" || (key.ctrl && key.name === "p")) { setActionIdx(Math.max(0, actionIdx - 1)); key.preventDefault() }
      else if (key.name === "down" || (key.ctrl && key.name === "n")) { setActionIdx(Math.min(actions.length - 1, actionIdx + 1)); key.preventDefault() }
      else if (key.name === "return") { key.preventDefault(); actions[actionIdx]?.run(actionAccount) }
      return
    }
    if (key.name === "up" || (key.ctrl && key.name === "p")) { setIdx(Math.max(0, sel - 1)); key.preventDefault() }
    else if (key.name === "down" || (key.ctrl && key.name === "n")) { setIdx(Math.min(accounts.length - 1, sel + 1)); key.preventDefault() }
    else if (key.name === "return") { key.preventDefault(); setActionsFor(current.id); setActionIdx(0) }
    else if (key.name === "s") actions[0]!.run(current)
    else if (key.name === "c") actions[1]!.run(current)
    else if (key.name === "l") actions[2]!.run(current)
    else if (key.name === "t") actions[3]!.run(current)
    else if (key.name === "r") actions[4]!.run(current)
    else if (key.name === "x") actions[5]!.run(current)
    else if (key.name === "o") actions[9]!.run(current)
    else if (key.name === "a") ctl.setOverlay({ kind: "prompt", title: "Add account", placeholder: "Label, e.g. work", initial: "", action: "add_account" })
  })

  const w = modalWidth(84, dims)
  const inner = w - 6
  const cardRows = 9
  const maxCards = Math.max(1, Math.floor((dims.height - 13) / cardRows))
  const { start, view } = windowOf(accounts, sel, maxCards)
  // Durations on the cards tick while the overview is open.
  const now = useNow(15_000)
  const fleetSummary = accountsStatusSummary(accounts)

  const card = (a: Account, i: number) => {
    const on = i === sel
    const focused = a.id === activeAccountId
    const pill = accountPill(a)
    const pct = accountUsagePercent(a)
    const level = usageLevel(a.usage ?? (pct !== undefined ? { percent_used: pct } : null))
    const meterColor = level === "crit" ? theme.red : level === "warn" ? theme.yellow : theme.metaBlue
    // Known plan + unknown quota is a settled fallback (plan ·
    // quota unavailable (409 hash · Ctrl+U)), never "loading"; a
    // known stale number stays with the failure beside it.
    const usageFailed = hasUsageError(a)
    const shortReason = usageFailed ? usageErrorShort(a) : ""
    const plan = a.usage?.plan ?? (usageFailed ? accountUsageError(a) : "usage loading…")
    const quota = pct === null ? "unlimited"
      : pct === undefined
        ? (usageFailed
          ? `quota unavailable${shortReason ? ` (${shortReason} · Ctrl+U)` : " (Ctrl+U)"}` : "")
        : `${Math.round(pct)}% used${usageFailed ? " stale" : ""}`
    const reset = a.usage?.resets_at ? `resets ${new Date(a.usage.resets_at * 1000).toLocaleDateString([], { month: "short", day: "numeric" })}` : ""
    const expiry = cookieExpiry(a, now)
    const kind = accountActivity(a)
    const dotColor = kind === "idle" ? theme.green
      : isWorkingKind(kind) || kind === "auth" ? theme.yellow
      : kind === "approval" || kind === "offline" ? theme.red : theme.textFaint
    const pending = pendingApprovals(a)
    const activity = [
      accountStatusLabel(a, now),
      `${a.unread ?? 0} unread`,
      pending ? `${pending} approval${pending > 1 ? "s" : ""}` : "no approvals",
      `used ${whenAgo(a.last_used_at, now)}`,
      `checked ${whenAgo(a.last_checked_at, now)}`,
    ].join(" · ")
    const policy = accountAutoApprove(a, global)
    // Title truncates; the policy badge below never does (it used to
    // ride at the end of the title and clip to "auto-a…").
    const title = `@${accountAlias(a)} ${a.label}${a.identity_name && a.identity_name !== a.label ? ` · ${a.identity_name}` : ""}${focused ? "  (current)" : ""}`
    // Source browser profile + login email, spelled out (never
    // truncated): which profile in the browser this account is.
    const source = accountSourceLabel(a)
    const email = (a.login_email || a.identity_email || "").trim()
    const needsLogin = accountNeedsLogin(a)
    const reason = needsLogin ? accountErrorReason(a) : ""
    const sourceLine = [source ? `⌂ ${source}` : needsLogin ? "⌂ chưa rõ profile nguồn — Rescan để tìm" : "",
      email].filter(Boolean).join(" · ")
    return (
      <box key={a.id} flexDirection="column" flexShrink={0} marginBottom={1} paddingX={1}
        border borderStyle="rounded" borderColor={on ? theme.metaBlue : theme.divider}
        backgroundColor={on ? theme.selection : theme.surface}
        onMouseDown={() => setIdx(i)}>
        <box flexDirection="row" height={1}>
          <text fg={dotColor} flexShrink={0}>{"● "}</text>
          <text fg={theme.text} attributes={TextAttributes.BOLD} wrapMode="none" flexShrink={1}>
            {truncate(title, Math.max(8, inner - width(pill.label) - width(policy.badge) - 10))}
          </text>
          <box flexGrow={1} />
          <text fg={policy.policy === "off" ? theme.red : policy.policy === "all" ? theme.yellow : theme.green}
            attributes={TextAttributes.BOLD} wrapMode="none" flexShrink={0}
            onMouseDown={(e) => { e.stopPropagation(); ctl.showAutoApproveStatus() }}>
            {policy.policy === "off" ? `${policy.badge} ⚠` : policy.badge}
          </text>
          <text fg={theme.bg} bg={PILL_COLOR[pill.level]} flexShrink={0}>{` ${pill.label} `}</text>
        </box>
        <text fg={policy.policy === "off" ? theme.red : theme.textMuted}
          attributes={policy.policy === "off" ? TextAttributes.BOLD : 0} wrapMode="word" selectable={false}>
          {policy.policy === "off"
            ? `${policy.label} — bật: /auto-approve all --all-accounts`
            : `auto-approve: ${policy.label}`}
        </text>
        <box flexDirection="row">
          <text fg={meterColor} flexShrink={0}>{meterBar(pct)}</text>
          <text fg={usageFailed ? theme.yellow : theme.textSoft} wrapMode="word" flexShrink={1}>
            {`  ${[quota, plan, reset].filter(Boolean).join(" · ")}`}
          </text>
        </box>
        <text fg={theme.textMuted} wrapMode="word" selectable={false}>{activity}</text>
        <box flexDirection="row" height={1}>
          <text fg={PILL_COLOR[expiry.level]} attributes={expiry.level === "warn" || expiry.level === "crit" ? TextAttributes.BOLD : 0} wrapMode="word" flexShrink={1}>
            {expiry.text}
          </text>
          <box flexGrow={1} />
          {busyId === a.id
            ? <text fg={theme.yellow} flexShrink={0}>checking…</text>
            : on ? (
              <box flexDirection="row" flexShrink={0}>
                {actions.slice(0, 6).map((act) => (
                  <box key={act.label} marginLeft={1} onMouseDown={() => act.run(a)}>
                    <text fg={theme.link}>{act.short}</text>
                  </box>
                ))}
              </box>
            ) : null}
        </box>
        {sourceLine ? (
          <text fg={needsLogin && !source ? theme.yellow : theme.textMuted} wrapMode="word" selectable={false}>
            {sourceLine}
          </text>
        ) : null}
        {reason ? (
          <text fg={theme.red} wrapMode="word" selectable={false}>{`⚠ ${reason}`}</text>
        ) : null}
        {needsLogin ? (
          <box flexDirection="row" flexShrink={0}>
            <box backgroundColor={theme.raised} paddingX={1}
              onMouseDown={(e) => { e.stopPropagation(); ctl.openAccountProfile(a) }}>
              <text fg={theme.link} attributes={TextAttributes.BOLD} selectable={false} wrapMode="none">
                {source ? "Mở profile" : "Rescan"}
              </text>
            </box>
            <text fg={theme.textFaint} selectable={false} wrapMode="word">
              {source ? "  mở đúng profile này tới muse.ai để đăng nhập lại" : "  mở picker để tìm profile của account này"}
            </text>
          </box>
        ) : null}
      </box>
    )
  }

  return (
    <Modal width={84} title="Accounts overview" top={2}>
      {fleetSummary ? (
        <text fg={accounts.some((a) => accountActivity(a) === "approval") ? theme.red
            : accounts.some((a) => isWorkingKind(accountActivity(a))) ? theme.yellow : theme.textMuted}
          attributes={TextAttributes.BOLD} wrapMode="none" height={1} marginBottom={1}>
          {truncate(fleetSummary, inner)}
        </text>
      ) : null}
      <text fg={accounts.some((a) => accountAutoApprove(a, global).policy === "off") ? theme.red : theme.green}
        attributes={TextAttributes.BOLD} wrapMode="word" marginBottom={1} selectable={false}>
        {`Auto-approve: ${accounts.map((a) => `${a.label} ${accountAutoApprove(a, global).badge}`).join(" · ")}` +
          `${global ? ` · global default aa:${global}` : ""} · bật hết: /auto-approve all --all-accounts`}
      </text>
      {notice ? (
        <box border={["left"]} borderColor={notice.level === "ok" ? theme.green : theme.red}
          backgroundColor={theme.raised} paddingX={1} marginBottom={1}>
          <text fg={theme.text} wrapMode="word">{notice.text}</text>
        </box>
      ) : null}
      {inActions && actionAccount ? (
        <box flexDirection="column">
          <text fg={theme.textMuted} marginBottom={1}>{`Actions for ${actionAccount.label}`}</text>
          {actions.map((act, i) => {
            const on = i === actionIdx
            return (
              <box key={act.label} flexDirection="row" height={1}
                backgroundColor={on ? theme.selection : undefined}
                onMouseDown={() => act.run(actionAccount)}>
                <text fg={theme.link} flexShrink={0}>{on ? "› " : "  "}</text>
                <text fg={on ? theme.text : theme.textSoft} attributes={on ? TextAttributes.BOLD : 0} wrapMode="none">{act.label}</text>
                <box flexGrow={1} />
                {act.hint ? <text fg={theme.textFaint} flexShrink={0}>{act.hint}</text> : null}
              </box>
            )
          })}
        </box>
      ) : accounts.length ? (
        <box flexDirection="column">{view.map((a, i) => card(a, start + i))}</box>
      ) : (
        <text fg={theme.textMuted}>No accounts yet. Press a to add one.</text>
      )}
      <box flexDirection="row" gap={1} marginTop={1} marginBottom={1}>
        <Kbd k="↑↓" label="Account" dim />
        <Kbd k="↵" label="Actions" dim />
        <Kbd k="s c l t r x" label="Quick actions" dim />
        <box flexGrow={1} />
        <box onMouseDown={() => void ctl.syncChromeAccounts()}>
          <text fg={theme.link}>⟳ Import</text>
        </box>
        <box onMouseDown={() => ctl.setOverlay({ kind: "prompt", title: "Add account", placeholder: "Label, e.g. work", initial: "", action: "add_account" })}>
          <text fg={theme.link}>+ Add</text>
        </box>
        <Kbd k="Esc" label="Close" dim />
      </box>
    </Modal>
  )
}

export function Detail(props: { title: string; subtitle?: string; body: DetailBody; loading?: boolean }) {
  const style = useSyntaxStyle()
  const renderBlock = useRenderBlock()
  const dims = useDims()
  const tick = useTick(80, !!props.loading)
  const content = useRef<BoxRenderable>(null)
  const [rows, setRows] = useState(0)
  const maxRows = Math.max(3, dims.height - 11 - Number(!!props.subtitle))
  const scrollable = rows === 0 || rows > maxRows
  const columns = 84
  return (
    <Modal width={columns} title={props.title} top={2}>
      {props.subtitle ? <text fg={theme.textMuted}>{props.subtitle}</text> : null}
      <box height={1} />
      <scrollbox height={props.loading ? 1 : Math.max(1, Math.min(maxRows, rows || maxRows))} focused verticalScrollbarOptions={{ trackOptions: { foregroundColor: theme.hover, backgroundColor: theme.card } }}>
        {props.loading ? (
          <text fg={theme.textMuted}>{`${spinner(tick)} loading…`}</text>
        ) : (
          <box ref={content} flexDirection="column" flexShrink={0} onSizeChange={() => { if (content.current) setRows(content.current.height) }}>
            {typeof props.body === "string" ? (
              <markdown content={props.body || "_Nothing more to show._"} syntaxStyle={style} renderBlock={renderBlock} conceal fg={theme.text} />
            ) : <TaskHistory {...props.body} columns={Math.min(columns, dims.width - 4) - 7} />}
          </box>
        )}
      </scrollbox>
      <box flexDirection="row" gap={2} marginTop={1} marginBottom={1}>
        {!props.loading && scrollable ? <Kbd k="↑↓" label="Scroll" dim /> : null}
        <box flexGrow={1} />
        <Kbd k="Esc" label="Close" dim />
      </box>
    </Modal>
  )
}

export const HELP: [string, [string, string][]][] = [
  [
    "Everywhere",
    [
      ["Ctrl+K", "command palette: accounts, chats, spaces, actions"],
      ["Ctrl+1…9", "switch account (all accounts stay online)"],
      ["/accounts", "accounts overview: ↑↓ pick an account, x remove, r rename"],
      ["⟳ Import", "accounts auto-import from Chrome profiles signed in at muse.ai; rescan after signing in"],
      ["Ctrl+K", "palette also has Remove account / Rename account per account"],
      ["/remove-account", "remove an account (asks first); /rename-account renames"],
      ["/auto-approve", "no arg = every account's aa:off|safe|all (+ global default); /auto-approve all <account> per account, /auto-approve global all = mọi account; aa:off is red on every row; money, delete, send, credentials and destructive actions always ask"],
      ["F2", "review approvals — refreshes first so auto-approve re-judges; each card says why it was not auto-approved"],
      ["/login", "pick a browser profile: import a signed-in one, or open it to sign in then Rescan"],
      ["/ + ↑↓ Tab", "slash menu completes commands and their arguments (policies, account names); Enter fills, Esc closes"],
      ["right-click", "that menu belongs to your terminal, not muse-cli"],
      ["Alt+1…8", "Chat, Feed, Goals, Ideas, Tasks, Mail, Files, Orchestrator"],
      ["Ctrl+O", "Orchestrator tab (goals, workers, needs-you); again for Chat"],
      ["Tab", "switch between the chat list and the main pane"],
      ["Ctrl+N", "new side chat"],
      ["Ctrl+B", "show or hide the chat list"],
      ["F1", "this help"],
      ["Ctrl+T", "start a voice call with Muse, or hang up (or click Call Muse)"],
      ["Ctrl+U", "retry the focused account's quota refresh now (or click a \"quota !\" status segment)"],
      ["Ctrl+C", "clear the message box, or quit when it's empty"],
    ],
  ],
  [
    "Account status",
    [
      ["⠋ 2m", "working (or running a tool / browser task) for 2m — the spinner animates"],
      ["⚠", "waiting for your approval (F2 reviews it)"],
      ["●", "idle, ready"],
      ["✕", "offline (the ✕ at a row's end removes that account)"],
      ["!", "sign-in needed — ⟳ Import rescans Chrome profiles"],
      ["◌", "connecting"],
      ["⠋2 · ⚠1 · ●4", "fleet summary: 2 working, 1 approval, 4 idle; /accounts spells it out"],
    ],
  ],
  [
    "Chat",
    [
      ["↵", "send"],
      ["Shift+↵  Ctrl+J", "new line"],
      ["/", "commands: /account /accounts /rescan /new /rename /feed …"],
      ["Ctrl+R", "quote a message with your next reply"],
      ["Ctrl+G", "dictate, then stop to put the text in the box (or click 🎙)"],
      ["Ctrl+V", "attach the clipboard image (screenshot first); Enter sends it, Esc removes"],
      ["drag image file", "drop an image file onto the terminal to attach it (/attach <path> too)"],
      ["↑ in an empty box", "bring back what you sent"],
      ["PgUp PgDn", "scroll; PgUp at the top loads older messages"],
      ["drag over text", "select and copy it (MUSE_CLI_COPY_ON_SELECT=0 turns auto-copy off)"],
      ["Ctrl+Shift+C / Cmd+C", "copy the selected text"],
      ["Shift+drag", "let your terminal select instead (bypasses the app's mouse capture)"],
      ["Ctrl+Shift+Insert", "copy a message, or the text you dragged over"],
      ["click a file", "download it to ~/Downloads/muse"],
      ["/export", "/export [tên] [--format md|json|html]: export this chat to a file (no name = generated; report.json implies JSON); the result toast shows the path, counts and a Mở thư mục button"],
    ],
  ],
  [
    "Chat list",
    [
      ["↑↓ ↵", "move, open"],
      ["n  r  p", "new, rename, pin or unpin"],
      ["a  Del", "archive, delete"],
      ["Ctrl+Z", "undo an archive, right after"],
    ],
  ],
  [
    "Orchestrator",
    [
      ["Tab  ←→", "switch region: Goals, Needs you, Chat (Workers only while shown)"],
      ["i  /  @", "chat composer · slash commands · @mention account/goal/task/@n1 (↑↓ Tab Enter)"],
      ["/goal", "/goal [--fast] [@worker] <ask>: questions → spec (Duyệt/Sửa/Huỷ) → tasks; --fast skips questions"],
      ["@n1 <text>", "reply to that Needs-You item from chat; Enter on it opens detail + reply box"],
      ["g  f  w", "toggle goals rail · all/active goals · workers panel (hidden by default)"],
      ["↑↓ ↵", "move; Enter opens goal/task/worker detail or the full Needs-You item"],
      ["p  P", "pause/resume goal · pause/resume everything (kill switch)"],
      ["a  d", "Needs you: approve / deny the selected approval"],
      ["n  r  x", "nudge · mark resolved · resolve inbox / close task"],
      ["/alias @a b", "rename an @alias (account, goal, task); /login picks a browser profile"],
      ["/export", "/export [tên] [--format md|json|html]: export the orchestrator chat to a file"],
      ["r", "refresh the board (it also refreshes every 10 s here)"],
    ],
  ],
  [
    "Panels",
    [
      ["↑↓ ↵  r", "move, open details, refresh"],
      ["l  h  d", "Feed: like, love, see less"],
      ["x", "Ideas: ask your Muse to do it"],
      ["p", "Tasks: pause or resume a pausable task"],
    ],
  ],
]

export function Help() {
  const version = useS((s) => s.version)
  const dims = useDims()
  const compact = dims.width < 58
  return (
    <Modal width={74} title="Keyboard shortcuts" top={2}>
      <scrollbox height={Math.max(3, Math.min(compact ? 30 : 24, dims.height - 10))} focused marginTop={1} verticalScrollbarOptions={{ trackOptions: { foregroundColor: theme.hover, backgroundColor: theme.card } }}>
        {HELP.map(([group, rows]) => (
          <box key={group} flexDirection="column" marginBottom={1}>
            <text fg={theme.link} attributes={TextAttributes.BOLD}>{group}</text>
            {rows.map(([k, d]) => (
              <box key={k} flexDirection="row" flexShrink={0}>
                <text fg={theme.text} width={compact ? 15 : 20} flexShrink={0} wrapMode="word">{k}</text>
                <text fg={theme.textSoft} flexShrink={1} wrapMode="word">{d}</text>
              </box>
            ))}
          </box>
        ))}
        <text fg={theme.textFaint} wrapMode="word">{`muse-cli ${version} · Plain mode: muse-cli chat`}</text>
      </scrollbox>
      <box flexDirection="row" marginTop={1}>
        <Kbd k="↑↓" label="Scroll" dim />
        <box flexGrow={1} />
        <Kbd k="Esc" label="Close" dim />
      </box>
    </Modal>
  )
}

export function Toasts() {
  const toasts = useS((s) => s.toasts)
  if (!toasts.length) return null
  return (
    <box position="absolute" right={3} bottom={6} flexDirection="column" alignItems="flex-end" zIndex={60} gap={0}>
      {toasts.map((t) => {
        const color = t.level === "error" ? theme.red : t.level === "success" ? theme.green : theme.metaBlue
        const icon = t.level === "error" ? "✕" : t.level === "success" ? "✓" : "i"
        return (
          <box key={t.id} border={["left"]} borderColor={color} backgroundColor={theme.raised}
            paddingX={1} maxWidth={60} flexDirection="column">
            <text wrapMode="word">
              <span fg={color}>{`${icon} `}</span>
              <span fg={theme.text}>{t.text}</span>
            </text>
            {t.action ? (
              <box flexDirection="row" onMouseDown={() => t.action!.run()}>
                <text fg={theme.link} attributes={TextAttributes.BOLD} selectable={false}>
                  {`  ${t.action.label}`}
                </text>
              </box>
            ) : null}
          </box>
        )
      })}
    </box>
  )
}

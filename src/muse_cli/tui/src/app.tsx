import { TextAttributes, type Renderable, type ScrollBoxRenderable, type Selection } from "@opentui/core"
import { useKeyboard, useRenderer, useTerminalDimensions } from "@opentui/react"
import { useEffect, useRef, type ReactNode } from "react"
import { isPasteImageKey } from "./attach"
import { copyOnSelectEnabled, copyText, isCopyKey } from "./clipboard"
import { DimsContext, useApp, useS } from "./context"
import { plural, truncate, width as textWidth } from "./format"
import { footerHints, kbdWidth } from "./status-line"
import { SIDEBAR_MIN, VIEWS, sidebarVisible, type View } from "./store"
import { theme } from "./theme"
import { Kbd } from "./components/common"
import { Composer, type ComposerHandle } from "./components/Composer"
import { Header } from "./components/Header"
import { ApprovalBar, Approvals, Confirm, CopyMode, Detail, Help, ConnectPrompt, Palette, Prompt, QuoteMode, Toasts, AccountsOverview } from "./components/Overlays"
import { LoginPicker } from "./components/LoginPicker"
import { Orchestrator, orchDetailEnter, orchDetailRows, orchEnter, orchHints, orchRegions, orchRows } from "./components/Orchestrator"
import { MAIL_SPLIT, PANEL_HINTS, Panel, feedDetail, feedMeta, goalDetail, ideaDetail, panelItems, runDetail, taskName } from "./components/Panels"
import { SIDEBAR_WIDTH, Sidebar } from "./components/Sidebar"
import { StatusLine } from "./components/StatusLine"
import { Splash } from "./components/Splash"
import { Transcript } from "./components/Transcript"

function StatusBar(props: { width: number; inlineSend: boolean; aligned: boolean }) {
  const { ctl, store } = useApp()
  // Orchestrator hints follow the focused region and selected row.
  useS((s) => s.orchRegion); useS((s) => s.orchIndex); useS((s) => s.orchestrator)
  useS((s) => s.orchDetail); useS((s) => s.orchForm); useS((s) => s.orchChat)
  useS((s) => s.orchNeedsDetail); useS((s) => s.orchGoalsOpen)
  useS((s) => s.orchWorkersOpen); useS((s) => s.orchShowAllGoals)
  const focus = useS((s) => s.focus)
  const view = useS((s) => s.view)
  const awaiting = useS((s) => s.awaiting)
  const approvals = useS((s) => s.approvals.length)
  const call = useS((s) => s.voiceCall)
  const off = useS((s) => s.view !== "chat" && s[s.view].off === true)
  const composing = view === "chat" && focus === "composer"
  const showSend = composing && !props.inlineSend
  const orchChatFocus = view === "orchestrator" && store.get().orchRegion === "chat"
  const panel = view !== "chat" && !off && (focus === "list" || orchChatFocus)
    ? view === "orchestrator" ? orchHints(store.get()) : PANEL_HINTS[view] : null
  const tiny = props.width < (showSend ? 72 : 54)
  const compactBar = props.width < 80 || props.aligned
  // The quota status strip lives in this footer row, directly under
  // the composer, so it costs no transcript height. Hints yield
  // first: footerHints drops their labels (then the call/Tab hints)
  // as the row narrows and reserves only what the remaining hints
  // actually render, so quota/activity are never truncated for a
  // hint label.
  const showStatus = view === "chat" || view === "orchestrator"
  const extras: { node: ReactNode; width: number }[] = []
  const extra = (node: ReactNode, width: number) => extras.push({ node, width })
  if (showSend && props.width >= 110) {
    if (awaiting) extra(<text key="send" fg={theme.link}>Replying…</text>, textWidth("Replying…"))
    else extra(<Kbd key="send" k="↵" label="Send" dim />, kbdWidth("↵", "Send"))
  }
  if (composing && props.width >= 132) extra(<Kbd key="cmds" k="/" label="Commands" dim />, kbdWidth("/", "Commands"))
  if (composing && props.width >= 150) extra(<Kbd key="nl" k="Shift+↵" label="New line" dim />, kbdWidth("Shift+↵", "New line"))
  if (composing && props.width >= 132) extra(<Kbd key="quote" k="Ctrl+R" label="Quote" dim />, kbdWidth("Ctrl+R", "Quote"))
  if (panel && props.width >= 80 && (!showStatus || props.width >= 100)) {
    extra(<Kbd key="move" k="↑↓" label="Move" dim />, kbdWidth("↑↓", "Move"))
  }
  if (panel && props.width >= (view === "files" ? 38 : 56)) {
    for (const [key, label] of props.width >= 110 ? panel : panel.slice(0, 2)) {
      extra(<Kbd key={key} k={key} label={label} dim />, kbdWidth(key, label))
    }
  }
  if (panel && focus === "list" && !store.get().orchForm && props.width >= 70 &&
      (!showStatus || props.width >= 100)) {
    extra(<Kbd key="refresh" k="r" label="Refresh" dim />, kbdWidth("r", "Refresh"))
  }
  const tabLabelText = focus === "sidebar" ? "Back" : view === "orchestrator" ? "Region" : "Chats"
  const hints = footerHints(props.width, {
    showStatus,
    chat: view === "chat",
    callActive: call !== "idle",
    callEnding: call === "ending",
    callText: `📞 ${call === "connecting" ? "Connecting…" : call === "installing" ? "Installing voice…" : call === "ending" ? "Hanging up…" : "On call"}`,
    approvals,
    tabAvailable: props.width >= SIDEBAR_MIN,
    tabLabelText,
    gap: tiny ? 1 : 2,
    extraWidths: extras.map((e) => e.width),
  })
  return (
    <box height={compactBar ? 1 : 2} flexDirection="row" alignItems="center" backgroundColor={theme.bg} paddingX={2} border={compactBar ? [] : ["top"]} borderColor={compactBar ? undefined : theme.divider} flexShrink={0} gap={tiny ? 1 : 2}>
      {showStatus ? <StatusLine budget={hints.budget} /> : null}
      {extras.map((e) => e.node)}
      <box flexGrow={1} />
      {call !== "idle" ? (
        <box flexDirection="row" flexShrink={0} gap={1} onMouseDown={call !== "ending" ? () => void ctl.stopVoiceCall() : undefined}>
          <text fg={call === "active" ? theme.green : theme.yellow} flexShrink={0} selectable={false}>
            {hints.callText}
          </text>
          {call !== "ending" ? <Kbd k="Ctrl+T" label={hints.hangupLabel ? "Hang up" : ""} dim /> : null}
        </box>
      ) : hints.showCall ? (
        <box flexDirection="row" flexShrink={0} gap={1} onMouseDown={() => void ctl.startVoiceCall()}>
          <text fg={theme.link} flexShrink={0} selectable={false} wrapMode="none">{hints.callText}</text>
          <Kbd k="Ctrl+T" dim />
        </box>
      ) : null}
      {approvals ? <Kbd k="F2" label={hints.approvalsLabel ? plural(approvals, "approval") : ""} dim /> : null}
      <Kbd k="Ctrl+K" label={panel && props.width < 70 && !showStatus ? "Palette" : hints.paletteLabel} dim />
      {hints.showTab ? <Kbd k="Tab" label={hints.tabLabel ? tabLabelText : ""} dim /> : null}
      <Kbd k="F1" label={hints.f1Label ? "Help" : ""} dim />
    </box>
  )
}

function ChatHeading(props: { width: number; inset: number; top: number; docked: boolean }) {
  const { store } = useApp()
  const chat = useS((s) => s.chat)
  const showPicker = !props.docked && props.width - props.inset * 2 >= 83
  return (
    <box flexDirection="column" flexShrink={0} paddingX={props.inset} paddingTop={props.top}>
      <box flexDirection="row" flexShrink={0} height={2} border={["bottom"]} borderColor={theme.divider}>
        <text paddingLeft={2} fg={theme.text} attributes={TextAttributes.BOLD} wrapMode="none" selectable={false}>
          {truncate(chat.session_id ? chat.title : "Main chat", props.width - props.inset * 2 - (showPicker ? 16 : 2))}
        </text>
        {showPicker ? (
          <>
            <box flexGrow={1} />
            <box paddingRight={2} onMouseDown={() => store.set({ sidebarPeek: true, focus: "sidebar" })}>
              <text fg={theme.link} selectable={false}>Switch chat</text>
            </box>
          </>
        ) : null}
      </box>
    </box>
  )
}

function Overlay() {
  const overlay = useS((s) => s.overlay)
  if (!overlay) return null
  switch (overlay.kind) {
    case "palette":
      return <Palette query={overlay.query} />
    case "help":
      return <Help />
    case "copy":
      return <CopyMode />
    case "prompt":
      return <Prompt {...overlay} />
    case "confirm":
      return <Confirm {...overlay} />
    case "connect":
      return <ConnectPrompt {...overlay} />
    case "accounts":
      return <AccountsOverview {...overlay} />
    case "detail":
      return <Detail {...overlay} />
    case "quote":
      return <QuoteMode />
    case "approvals":
      return <Approvals />
    case "login":
      return <LoginPicker />
  }
}

export function App() {
  const { ctl, store } = useApp()
  const phase = useS((s) => s.phase)
  const activeAccountId = useS((s) => s.activeAccountId)
  const view = useS((s) => s.view)
  const focus = useS((s) => s.focus)
  const overlay = useS((s) => s.overlay)
  const dictationDraft = useS((s) => s.dictationDraft)
  const sidebarOpen = useS((s) => s.sidebarOpen)
  const sidebarPeek = useS((s) => s.sidebarPeek)
  const dims = useTerminalDimensions()
  const renderer = useRenderer()
  const transcript = useRef<ScrollBoxRenderable>(null)
  const composer = useRef<ComposerHandle>(null)
  const docked = sidebarVisible({ sidebarOpen, sidebarPeek: false, view }, dims.width)
  const peek = sidebarPeek && dims.width >= SIDEBAR_MIN
  const showSidebar = docked || peek
  const sidebarWidth = dims.width >= 124 ? 39 : SIDEBAR_WIDTH
  const mainWidth = dims.width - (docked ? sidebarWidth : 0)
  const chatInset = Math.max(2, Math.ceil((mainWidth - 88) / 2))
  const chatWidth = mainWidth - chatInset * 2
  const compact = dims.height <= 30
  const inlineSend = chatWidth >= 46
  const alignedFooter = view === "chat" && !peek && chatWidth >= 85

  useEffect(() => {
    if (!showSidebar && focus === "sidebar") store.set({ focus: view === "chat" ? "composer" : "list" })
    if (sidebarPeek && focus !== "sidebar") store.set({ sidebarPeek: false })
  }, [showSidebar, focus, view, sidebarPeek])

  // Dragging selects text inside the app (mouse reporting means the outer
  // terminal never sees the drag). Copy as soon as the drag ends, like a
  // terminal would; MUSE_CLI_COPY_ON_SELECT=0 turns this off.
  useEffect(() => {
    if (!copyOnSelectEnabled()) return
    let lastCopied = ""
    const onSelection = (sel: Selection | null) => {
      // The renderer emits on every drag update, not just mouse-up.
      // Copying each intermediate selection raced the async
      // clipboard writes (host service, OSC 52, pbcopy) against
      // each other, so a partial selection could land last and the
      // final text never reached the clipboard. Copy once, when
      // the drag finishes, and never twice for the same text.
      if (!sel || sel.isDragging) return
      const text = sel.getSelectedText() ?? ""
      if (!text.trim() || text === lastCopied) return
      lastCopied = text
      void copyText(renderer, text).then((ok) => {
        if (!ok) lastCopied = ""
        const n = [...text].length
        ctl.toast(ok ? `Copied ${n} char${n === 1 ? "" : "s"}` : "This terminal can't set the clipboard", ok ? "success" : "error")
      })
    }
    renderer.on("selection", onSelection)
    return () => {
      renderer.off("selection", onSelection)
    }
  }, [renderer, ctl])

  useEffect(() => {
    if (!dictationDraft || view !== "chat") return
    composer.current?.insertDictation(dictationDraft)
    store.set({ dictationDraft: null })
  }, [dictationDraft, view, store])

  // Selection order is visual, not drag order. Only infer a target within one message.
  function selectedMessage(sel: Selection | null): number | null {
    let selected: number | null = null
    for (const r of sel?.selectedRenderables ?? []) {
      for (let n: Renderable | null = r; n; n = n.parent) {
        if (n.id.startsWith("msg-")) {
          const seq = Number(n.id.slice(4))
          if (!Number.isFinite(seq) || (selected !== null && selected !== seq)) return null
          selected = seq
          break
        }
      }
    }
    return selected
  }

  async function pageUp() {
    const sb = transcript.current
    if (!sb) return
    if (sb.scrollTop <= 0) {
      // Pin the oldest message in place while the older page lands above it. React
      // commits the new rows a frame or two after the store changes, so hold the
      // anchor briefly rather than releasing it on the next layout.
      const first = sb.content.getChildren().find((c) => c.id.startsWith("msg-"))
      const release = first ? sb.anchor(first) : null
      await ctl.loadOlder()
      if (release) setTimeout(() => sb.isDestroyed || sb.afterLayout(release), 250)
    } else sb.scrollBy(-Math.max(3, Math.floor(sb.viewport.height * 0.8)))
  }

  function panelAction(name: string): boolean {
    const s = store.get()
    const v = s.view as Exclude<View, "chat">
    const items = panelItems(s, v)
    const it = items[Math.min(s.selected[v], items.length - 1)]
    if (name === "r") {
      ctl.loadView(v, true)
      return true
    }
    if (!it) return false
    if (name === "return" || name === "space") {
      switch (it.kind) {
        case "feed":
          ctl.showDetail(`${it.v.emoji ? `${it.v.emoji} ` : ""}${it.v.title}`, feedMeta(it.v), async () => feedDetail(it.v))
          return true
        case "goal":
          ctl.showDetail(it.v.title, it.v.status, async () => goalDetail(await ctl.request("goal", { id: it.v.id })) || it.v.subtitle || "")
          return true
        case "idea":
          ctl.showDetail(it.v.title, `${it.section}  ·  press x in the list to have your Muse do it`, async () => ideaDetail(await ctl.request("idea", { id: it.v.id })) || it.v.summary || "")
          return true
        case "task":
          ctl.showDetail(taskName(it.v), undefined, async () => {
            const res = await ctl.request("task_runs", { job: it.v.id, limit: 10 })
            return { task: it.v, runs: res.runs ?? [] }
          })
          return true
        case "run":
          ctl.showDetail(it.task || "Task run", undefined, async () => runDetail(it.v))
          return true
        case "thread":
          if (mainWidth - 4 >= MAIL_SPLIT) ctl.openMailThread(it.v.id)
          else
            ctl.showDetail(it.v.subject || "(no subject)", it.v.last_from, async () => {
              const res = await ctl.request("email_thread", { id: it.v.id })
              return (res.messages ?? []).map((m) => `**${m.from ?? ""}** · ${m.date ?? ""}\n\n${m.text ?? ""}`).join("\n\n---\n\n")
            })
          return true
        case "file":
          ctl.download(it.v.path)
          return true
      }
    }
    if (it.kind === "feed" && (name === "l" || name === "h" || name === "d")) {
      ctl.react(it.v.id, name === "l" ? "like" : name === "h" ? "love" : "dislike")
      return true
    }
    if (it.kind === "idea" && name === "x") {
      ctl.setOverlay({
        kind: "confirm",
        title: "Ask your Muse to do this?",
        body: `“${it.v.title}” runs in your main chat. Your Muse will act on it right away.`,
        confirm: "Do it",
        run: () => ctl.runIdea(it.v.id, it.v.title),
      })
      return true
    }
    if (it.kind === "task" && name === "p") {
      ctl.toggleTask(it.v)
      return true
    }
    return false
  }

  function sidebarKey(name: string, shift: boolean): boolean {
    const s = store.get()
    const list = s.sessions.data ?? []
    const cur = list[s.sidebarIndex]
    const move = (d: number) => store.set({ sidebarIndex: Math.max(0, Math.min(list.length - 1, s.sidebarIndex + d)) })
    // Account rows sit above the chats: ↑ past the first chat selects them,
    // ↓ past the last account returns to the chats. x/r act on the account.
    const acctIdx = s.sidebarAccountIndex
    if (acctIdx !== null && s.accounts[acctIdx]) {
      const a = s.accounts[acctIdx]!
      if (name === "up" || name === "k") return store.set({ sidebarAccountIndex: Math.max(0, acctIdx - 1) }), true
      if (name === "down" || name === "j") {
        if (acctIdx < s.accounts.length - 1) store.set({ sidebarAccountIndex: acctIdx + 1 })
        else store.set({ sidebarAccountIndex: null, sidebarIndex: 0 })
        return true
      }
      if (name === "return" || name === "space" || name === "right" || name === "l") return void ctl.switchAccount(a.id), true
      if (name === "x" || name === "delete") return ctl.confirmRemoveAccount(a.id), true
      if (name === "r") return ctl.promptRenameAccount(a.id), true
      return false
    }
    if ((name === "up" || name === "k") && s.sidebarIndex === 0 && s.accounts.length) {
      return store.set({ sidebarAccountIndex: s.accounts.length - 1 }), true
    }
    if (name === "up" || name === "k") return move(-1), true
    if (name === "down" || name === "j") return move(1), true
    if (name === "home") return store.set({ sidebarIndex: 0 }), true
    if (name === "end") return store.set({ sidebarIndex: list.length - 1 }), true
    if (name === "pageup") return move(-10), true
    if (name === "pagedown") return move(10), true
    if (name === "n") return ctl.setOverlay({ kind: "prompt", title: "New chat", placeholder: "What's it about?", initial: "", action: "new_chat" }), true
    if (!cur) return false
    if (name === "return" || name === "space" || name === "right" || name === "l") {
      ctl.openChat({ session_id: cur.session_id, title: cur.title })
      return true
    }
    const sid = cur.session_id
    if (!sid) {
      if (["r", "p", "a", "delete", "backspace"].includes(name)) ctl.toast("Your main chat stays put: it can't be renamed, pinned or removed.")
      return ["r", "p", "a", "delete", "backspace"].includes(name)
    }
    if (name === "r") {
      ctl.setOverlay({ kind: "prompt", title: "Rename chat", placeholder: "New title", initial: cur.title, action: "rename", target: sid })
      return true
    }
    if (name === "p") return ctl.sessionOp(cur.pinned ? "unpin" : "pin", sid), true
    if (name === "a")
      return (
        ctl.setOverlay({ kind: "confirm", title: "Archive this chat?", body: `“${cur.title}” moves out of your list. Ctrl+Z right after brings it back; later, restore it on muse.ai.`, confirm: "Archive", run: () => ctl.sessionOp("archive", sid) }),
        true
      )
    if (name === "delete" || (name === "backspace" && shift) || name === "x")
      return (
        ctl.setOverlay({ kind: "confirm", title: "Delete this chat?", body: `“${cur.title}” and its messages are deleted for good.`, confirm: "Delete", danger: true, run: () => ctl.sessionOp("delete", sid) }),
        true
      )
    return false
  }

  function listKey(name: string): boolean {
    const s = store.get()
    const v = s.view as Exclude<View, "chat">
    const n = panelItems(s, v).length
    // Data can shrink under a stored index (a refresh, a delete).
    const cur = Math.min(s.selected[v], Math.max(0, n - 1))
    const set = (i: number) => store.set({ selected: { ...s.selected, [v]: Math.max(0, Math.min(n - 1, i)) } })
    if (name === "up" || name === "k") return set(cur - 1), true
    if (name === "down" || name === "j") return set(cur + 1), true
    if (name === "home" || name === "g") return set(0), true
    if (name === "end") return set(n - 1), true
    if (name === "pageup") return set(cur - 5), true
    if (name === "pagedown") return set(cur + 5), true
    return panelAction(name)
  }

  function orchKey(name: string, shift: boolean): boolean {
    const s = store.get()
    const killSwitch = () => {
      const paused = s.orchestrator.data?.paused
      void ctl.orchAction({ action: paused ? "resume_all" : "pause_all" },
        paused ? "Orchestration resumed" : "Orchestration paused")
      return true
    }
    // Detail view: ↑↓ over action/task rows, Enter activates, letter
    // shortcuts mirror the row labels, Esc back to the panels (the
    // region/selection underneath is untouched).
    if (s.orchDetail) {
      const drows = orchDetailRows(s)
      const cur = Math.min(s.orchDetailIndex, Math.max(0, drows.length - 1))
      const set = (i: number) =>
        store.set({ orchDetailIndex: Math.max(0, Math.min(drows.length - 1, i)) })
      const act = (id: string) => {
        const row = drows.find((r) => r.kind === "action" && r.id === id)
        if (!row) return false
        orchDetailEnter(ctl, s, row)
        return true
      }
      if (name === "escape") return ctl.closeOrchDetail(), true
      if (name === "tab") return ctl.focusOrchChat(), true
      if (name === "i") return ctl.focusOrchChat(), true
      if (name === "/") return ctl.focusOrchChat("/"), true
      if (name === "@") return ctl.focusOrchChat("@"), true
      if (name === "up" || name === "k") return set(cur - 1), true
      if (name === "down" || name === "j") return set(cur + 1), true
      // No g=home here: g is Send instruction in the task detail.
      if (name === "home") return set(0), true
      if (name === "end") return set(drows.length - 1), true
      if (name === "pageup") return set(cur - 5), true
      if (name === "pagedown") return set(cur + 5), true
      if (name === "r") return void ctl.loadOrchDetail(), void ctl.loadOrchestrator(), true
      if (name === "p" && shift) return killSwitch()
      if (name === "return" || name === "space") {
        const row = drows[cur]
        if (row) orchDetailEnter(ctl, s, row)
        return true
      }
      if (s.orchDetail.kind === "goal") {
        if (name === "p") return act("pause") || act("resume")
        if (name === "a") return act("add_task")
        if (name === "b") return act("budget")
        if (name === "x") return act("close_goal")
      } else if (s.orchDetail.kind === "task") {
        if (name === "o") return act("open_chat")
        if (name === "n") return act("nudge")
        if (name === "g") return act("instruct")
        if (name === "e") return act("close_evidence")
      } else if (name === "o") return act("open_chat")
      return false
    }
    const rows = orchRows(s)
    const region = s.orchRegion
    const regions = orchRegions(s)
    const cycle = (d: number) => {
      const at = Math.max(0, regions.indexOf(region))
      const next = regions[(at + d + regions.length) % regions.length]!
      // Landing on chat focuses the composer (or the account picker).
      if (next === "chat") ctl.focusOrchChat()
      else store.set({ orchRegion: next, focus: "list" })
      return true
    }
    // Layout toggles, from any panel: g goals rail, f all/active goals,
    // w workers panel (hidden by default).
    if (name === "g") return store.set({ orchGoalsOpen: !s.orchGoalsOpen }), true
    if (name === "f") return store.set({ orchShowAllGoals: !s.orchShowAllGoals }), true
    if (name === "w") {
      const open = !s.orchWorkersOpen
      store.set({
        orchWorkersOpen: open,
        ...(open ? { orchRegion: "workers" as const, focus: "list" as const }
          : region === "workers" ? { orchRegion: "goals" as const } : {}),
      })
      return true
    }
    // No orchestrator account yet: the chat region is the account picker.
    if (region === "chat") {
      if (name === "@") return ctl.focusOrchChat("@"), true
      if (name === "i") return ctl.focusOrchChat(), true
      const n = s.accounts.length
      const cur = Math.min(s.orchPickerIndex, Math.max(0, n - 1))
      if (name === "tab") return cycle(shift ? -1 : 1)
      if (name === "right" || name === "l") return cycle(1)
      if (name === "left" || name === "h") return cycle(-1)
      if (name === "escape") return store.set({ orchRegion: "goals", focus: "list" }), true
      if (name === "up" || name === "k")
        return store.set({ orchPickerIndex: Math.max(0, cur - 1) }), true
      if (name === "down" || name === "j")
        return store.set({ orchPickerIndex: Math.min(n - 1, cur + 1) }), true
      if (name === "return" || name === "space") {
        const account = s.accounts[cur]
        if (account) void ctl.setOrchestrator(account.id)
        return true
      }
      if (name === "r") return void ctl.loadOrchestrator(), void ctl.loadOrchChat(), true
      if (name === "p" && shift) return killSwitch()
      return false
    }
    const list = rows[region]
    const cur = Math.min(s.orchIndex[region], Math.max(0, list.length - 1))
    const set = (i: number) => store.set({ orchIndex: { ...s.orchIndex, [region]: Math.max(0, Math.min(list.length - 1, i)) } })
    if (name === "tab") return cycle(shift ? -1 : 1)
    if (name === "right" || name === "l") return cycle(1)
    if (name === "left" || name === "h") return cycle(-1)
    if (name === "i") return ctl.focusOrchChat(), true
    if (name === "/") return ctl.focusOrchChat("/"), true
    if (name === "@") return ctl.focusOrchChat("@"), true
    if (name === "up" || name === "k") return set(cur - 1), true
    if (name === "down" || name === "j") return set(cur + 1), true
    if (name === "home") return set(0), true
    if (name === "end") return set(list.length - 1), true
    if (name === "pageup") return set(cur - 5), true
    if (name === "pagedown") return set(cur + 5), true
    if (name === "r") {
      const row = list[cur]
      if (row?.kind === "inbox")
        return void ctl.orchAction({ action: "resolve_inbox", inbox_id: row.item.id }, "Marked resolved"), true
      return void ctl.loadOrchestrator(), void ctl.loadOrchChat(), true
    }
    if (name === "p" && shift) return killSwitch()
    const row = list[cur]
    if (!row) return false
    if (name === "return" || name === "space") {
      // Enter opens a detail: goal/task/worker, or the full Needs-You
      // item with its reply box (a/d/n/r keep their quick actions).
      if (row.kind === "goal") return ctl.openOrchDetail("goal", row.goal.id), true
      if (row.kind === "task") return ctl.openOrchDetail("task", row.task.id), true
      if (row.kind === "worker") return ctl.openOrchDetail("worker", row.account.id), true
      if (row.kind === "approval")
        return void ctl.openNeedsApproval(row.approval), true
      return store.set({ orchNeedsDetail: { kind: "inbox", id: row.item.id, account_id: row.item.account_id ?? undefined } }), true
    }
    if (name === "p" && row.kind === "goal") return orchEnter(ctl, row), true
    if (name === "a" && row.kind === "approval") return void ctl.orchDecide(row.approval, true), true
    if (name === "d" && row.kind === "approval") return void ctl.orchDecide(row.approval, false), true
    if (name === "n" && (row.kind === "task" || row.kind === "inbox")) return orchEnter(ctl, row), true
    if (name === "x" && row.kind === "inbox")
      return void ctl.orchAction({ action: "resolve_inbox", inbox_id: row.item.id }, "Marked resolved"), true
    if (name === "x" && row.kind === "task" && row.task.status !== "done" && row.task.status !== "failed") {
      const task = row.task
      ctl.setOverlay({ kind: "confirm", title: "Close this task?",
        body: `“${task.title}” stops being tracked for “${row.goal.title}”.`,
        confirm: "Close task", danger: true,
        run: () => void ctl.orchAction({ action: "close_task", task_id: task.id }, `Closed “${task.title}”`) })
      return true
    }
    return false
  }

  useKeyboard((key) => {
    if (key.defaultPrevented || key.eventType === "release") return
    const s = store.get()
    const name = key.name
    const done = () => key.preventDefault()
    if (key.ctrl && name === "q") return done(), ctl.onQuit()
    if (s.phase !== "ready") {
      if (key.ctrl && name === "c") return done(), ctl.onQuit()
      return
    }
    // Ctrl+V / Cmd+V in the message box stages a clipboard image.
    // (Cmd+V with an image clipboard usually never reaches the app —
    // the terminal has no text to paste — so Ctrl+V is the reliable key.)
    if (isPasteImageKey(key) && s.view === "chat" && s.focus === "composer" && !s.overlay) {
      done()
      void ctl.pasteImage(renderer)
      return
    }
    if (isCopyKey(key)) {
      done()
      const selected = renderer.getSelection()?.getSelectedText() ?? ""
      if (!selected.trim()) return ctl.toast("Drag over text first, then copy")
      void copyText(renderer, selected).then((ok) => {
        const n = [...selected].length
        ctl.toast(ok ? `Copied ${n} char${n === 1 ? "" : "s"}` : "This terminal can't set the clipboard", ok ? "success" : "error")
      })
      return
    }
    if (key.ctrl && name === "c") {
      done()
      if (s.overlay) return ctl.setOverlay(null)
      if (composer.current?.clear()) return
      return ctl.onQuit()
    }
    // Ctrl+G stops or cancels dictation even with an overlay open; starting needs the message box.
    if (key.ctrl && name === "g") {
      if (s.dictation !== "idle") return done(), ctl.toggleDictation()
      if (!s.overlay && s.view === "chat" && s.focus === "composer") return done(), ctl.toggleDictation()
    }
    // Ctrl+T hangs up even with an overlay open; starting needs the chat view and no overlay.
    if (key.ctrl && name === "t") {
      if (s.voiceCall !== "idle") return done(), void ctl.stopVoiceCall()
      if (!s.overlay && s.view === "chat") return done(), void ctl.startVoiceCall()
    }
    // Ctrl+U force-retries the focused account's quota refresh,
    // clearing any failure backoff (the "quota ! Ctrl+U" segment).
    if (key.ctrl && name === "u") {
      return done(), void ctl.retryUsage(
        s.view === "orchestrator" ? s.orchestrator.data?.orchestrator_account ?? undefined : undefined)
    }
    if (s.overlay) {
      // The login picker owns Esc (cancel-wait first, then close).
      if (s.overlay.kind === "login") return
      if (name === "escape") {
        done()
        ctl.setOverlay(null)
      } else if (s.overlay.kind === "help" && (name === "q" || name === "f1" || name === "?")) {
        done()
        ctl.setOverlay(null)
      }
      return
    }
    if (key.ctrl && /^[1-9]$/.test(name)) {
      const account = s.accounts[Number(name) - 1]
      if (account) return done(), void ctl.switchAccount(account.id)
    }
    if (key.ctrl && (name === "k" || name === "p")) return done(), ctl.setOverlay({ kind: "palette", query: "" })
    if (key.ctrl && name === "o") return done(), ctl.go(s.view === "orchestrator" ? "chat" : "orchestrator")
    if (key.ctrl && name === "n") return done(), ctl.setOverlay({ kind: "prompt", title: "New chat", placeholder: "What's it about?", initial: "", action: "new_chat" })
    if (key.ctrl && name === "b") return done(), store.set({ sidebarOpen: !docked, sidebarPeek: false })
    if (key.ctrl && name === "z" && ctl.canUndo()) return done(), void ctl.undoArchive()
    if (key.ctrl && name === "r" && s.view === "chat") {
      done()
      const sel = renderer.getSelection()
      const seq = sel?.getSelectedText().trim() ? selectedMessage(sel) : null
      if (seq === null || !ctl.quoteSelection(seq)) return ctl.quoteMessage()
      renderer.clearSelection()
      return
    }
    // Some terminals reserve plain Ctrl+Insert for their own copy, so Shift is optional.
    if (key.ctrl && name === "insert") {
      done()
      const selected = renderer.getSelection()?.getSelectedText() ?? ""
      if (!selected.trim()) {
        renderer.clearSelection()
        return ctl.setOverlay({ kind: "copy" })
      }
      renderer.clearSelection()
      void copyText(renderer, selected).then((ok) => {
        const n = [...selected].length
        ctl.toast(ok ? `Copied ${n} char${n === 1 ? "" : "s"}` : "This terminal can't set the clipboard", ok ? "success" : "error")
      })
      return
    }
    if (name === "f1") return done(), ctl.setOverlay({ kind: "help" })
    // F2 refreshes first: the backend re-judges auto-approve for every
    // account with a card before the picker shows anything manual.
    if (name === "f2" && s.approvals.length) return done(), void ctl.openApprovals()
    // The orchestrator composer and its inline detail forms own the
    // keyboard (Tab/Esc/slash menu/fields); globals above still apply.
    // The Needs-You reply box owns it too (Esc there backs out).
    if (s.view === "orchestrator" && (s.focus === "composer" || s.orchForm || s.orchNeedsDetail)) return
    if (s.view === "orchestrator" && s.focus === "list" && (name === "@" || (key.shift && name === "2")))
      return done(), void orchKey("@", key.shift)
    const digit = /^[1-9]$/.test(name) && Number(name) <= VIEWS.length ? Number(name) : 0
    if (digit && (key.meta || key.option || s.focus !== "composer")) return done(), ctl.go(VIEWS[digit - 1]!.id)
    // Tab completes a slash command; the composer handles that itself.
    if (name === "tab" && s.focus === "composer" && composer.current?.menuOpen()) return
    if (name === "tab" && !key.ctrl && s.view === "orchestrator" && s.focus === "list") {
      done()
      return void orchKey("tab", key.shift)
    }
    if (name === "tab" && !key.ctrl) {
      done()
      if (s.focus === "sidebar") return store.set({ focus: s.view === "chat" ? "composer" : "list" })
      if (showSidebar) return store.set({ focus: "sidebar" })
      if (dims.width >= SIDEBAR_MIN) return store.set({ sidebarPeek: true, focus: "sidebar" })
      return
    }
    if (s.focus === "sidebar") {
      if (name === "escape") return done(), store.set({ focus: s.view === "chat" ? "composer" : "list" })
      if (sidebarKey(name, key.shift)) return done()
      return
    }
    if (s.view === "chat") {
      if (name === "pageup") return done(), void pageUp()
      if (name === "pagedown") {
        done()
        const sb = transcript.current
        if (sb) sb.scrollBy(Math.max(3, Math.floor(sb.viewport.height * 0.8)))
        return
      }
      if (key.ctrl && name === "end") return done(), transcript.current?.scrollTo(Infinity)
      return
    }
    if (s.focus === "list") {
      if (name === "escape") {
        done()
        if (s.view === "mail" && s.mailThread.status !== "idle") return store.set({ mailThread: { status: "idle" } })
        // Esc backs out of an orchestrator detail/picker before leaving.
        if (s.view === "orchestrator" && (s.orchDetail || s.orchRegion === "chat"))
          return void orchKey("escape", key.shift)
        return ctl.go("chat")
      }
      if (name === "?" || (key.shift && name === "/")) return done(), ctl.setOverlay({ kind: "help" })
      if (s.view === "orchestrator" ? orchKey(name, key.shift) : listKey(name)) return done()
    }
  })

  if (phase !== "ready") return (
    <DimsContext.Provider value={dims}><Splash /></DimsContext.Provider>
  )

  return (
    <DimsContext.Provider value={dims}>
    <box width="100%" height="100%" flexDirection="column" backgroundColor={theme.bg}>
      <box flexDirection="column" flexGrow={1} minHeight={0}>
        <box opacity={overlay ? 0.44 : 1} flexShrink={0}><Header width={dims.width} divider={!compact || view !== "chat"} /></box>
        <box flexDirection="row" flexGrow={1} minHeight={0} opacity={overlay ? 0.14 : 1}>
          {docked ? (peek ? <box width={sidebarWidth} flexShrink={0} /> : <Sidebar width={sidebarWidth} />) : null}
          <box flexDirection="column" flexGrow={1} minWidth={0}>
            {view === "chat" ? (
              <>
                <ChatHeading width={mainWidth} inset={chatInset} top={docked ? 2 : dims.height >= 24 ? 1 : 0} docked={docked} />
                <Transcript ref={transcript} inset={chatInset} compact={compact} />
                <ApprovalBar width={chatWidth} inset={chatInset} />
                <Composer key={activeAccountId} ref={composer} width={mainWidth} inset={chatInset} compact={compact} inlineSend={inlineSend} focused={focus === "composer" && !overlay} />
              </>
            ) : view === "orchestrator" ? (
              <Orchestrator width={mainWidth - 4} />
            ) : (
              <Panel view={view} width={mainWidth - 4} />
            )}
          </box>
          {peek ? (
            <box position="absolute" left={0} top={0} width="100%" height="100%" flexDirection="row" justifyContent="center" backgroundColor={theme.bg} zIndex={10}>
              <Sidebar width={Math.min(dims.width, 92)} picker />
            </box>
          ) : null}
        </box>
        {!peek ? (
          <box opacity={overlay ? 0 : 1} flexShrink={0} marginLeft={alignedFooter ? dims.width - mainWidth + chatInset : 0} marginRight={alignedFooter ? chatInset : 0}>
            <StatusBar width={alignedFooter ? chatWidth : dims.width} inlineSend={inlineSend} aligned={alignedFooter} />
          </box>
        ) : null}
      </box>
      <Toasts />
      <Overlay />
    </box>
    </DimsContext.Provider>
  )
}

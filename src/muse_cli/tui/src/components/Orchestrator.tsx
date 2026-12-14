import { TextAttributes, type ScrollBoxRenderable, type TextareaRenderable } from "@opentui/core"
import { useKeyboard } from "@opentui/react"
import { useEffect, useMemo, useRef, useState, type ReactNode, type RefObject } from "react"
import { accountActivity, isWorkingKind, pendingApprovals, workingDuration } from "../account-status"
import { accountAutoApprove, approvalAutoApproveReason, inboxAutoApproveReason } from "../auto-approve"
import type { Controller } from "../controller"
import { useApp, useDims, useNow, useS, useTick } from "../context"
import { accountUsagePercent, ago, oneLine, timestampMs, truncate, width } from "../format"
import {
  accountAlias, aliasTag, applyMention, goalAlias, mentionCandidates, mentionMatches,
  mentionSegments, mentionToken, needsCodes, parseGoalArg, questionViews,
  specView, taskAlias, type Mention,
} from "../mentions"
import { MentionMenu } from "./MentionMenu"
import type { Account, Approval, OrchGoal, OrchInboxItem, OrchSpec, OrchTask } from "../protocol"
import { orchSlashSuggestions } from "../slash-complete"
import type { OrchRegion, State } from "../store"
import { mix, theme } from "../theme"

// The Orchestrator tab, chat-centric: the conversation with the
// orchestrator account is the largest panel, in the center. A goals
// rail on the left (collapsible, active goals only by default), a
// compact Needs-You column on the right, and the Workers panel hidden
// until toggled. @mentions (@alias accounts/goals/tasks, @n1 needs-you)
// complete in the composer and highlight in the transcript; Ask→Goal
// question/spec cards render in the chat. Enter/click on a goal, task
// or worker opens its detail in the center; Enter/click on a Needs-You
// item opens its full text with a reply box. Row building is pure and
// shared with app.tsx keyboard handling.

export type OrchRow =
  | { kind: "goal"; goal: OrchGoal }
  | { kind: "task"; task: OrchTask; goal: OrchGoal }
  | { kind: "worker"; account: Account }
  | { kind: "approval"; approval: Approval }
  | { kind: "inbox"; item: OrchInboxItem }

export const ORCH_REGIONS: OrchRegion[] = ["goals", "workers", "needs", "chat"]

/** Regions Tab cycles through right now: workers only while shown. */
export function orchRegions(s: State): OrchRegion[] {
  return s.orchWorkersOpen ? ORCH_REGIONS : ["goals", "needs", "chat"]
}

/** A goal belongs in the default rail while it is drafting, pursuing,
 *  or has a task actively working / waiting on approval. */
export function goalIsActive(s: State, goal: OrchGoal): boolean {
  if (goal.status === "drafting" || goal.status === "pursuing") return true
  return (s.orchestrator.data?.tasks ?? []).some((t) =>
    t.goal_id === goal.id && (t.status === "working" || t.status === "waiting_approval"))
}

export function visibleGoals(s: State): OrchGoal[] {
  const goals = s.orchestrator.data?.goals ?? []
  return s.orchShowAllGoals ? goals : goals.filter((g) => goalIsActive(s, g))
}

export function orchRows(s: State): Record<OrchRegion, OrchRow[]> {
  const board = s.orchestrator.data
  // Board order is kept as-is: resorting by status would move the
  // selected row out from under the user's next keypress after an action.
  const goalRows: OrchRow[] = []
  for (const goal of visibleGoals(s)) {
    goalRows.push({ kind: "goal", goal })
    for (const task of (board?.tasks ?? []).filter((t) => t.goal_id === goal.id))
      goalRows.push({ kind: "task", task, goal })
  }
  // Approvals are the most urgent thing on the board; soonest expiry
  // first. Inbox items follow, newest first, minus ones a pending
  // approval already covers and ones already resolved.
  const approvals = [...s.approvals].sort((a, b) =>
    (a.expires_at_ms ?? Infinity) - (b.expires_at_ms ?? Infinity))
  const covered = new Set(approvals.map((a) => a.id))
  const decided = new Set((s.decidedApprovals ?? []).map((k) => k.split(":").slice(1).join(":")))
  const inbox = (board?.inbox ?? [])
    .filter((i) => !i.resolved_at && !(i.approval_id && covered.has(i.approval_id)) &&
      !(i.approval_id && decided.has(i.approval_id)))
    .sort((a, b) => (timestampMs(b.created_at) ?? 0) - (timestampMs(a.created_at) ?? 0))
  return {
    goals: goalRows,
    workers: s.accounts.map((account) => ({ kind: "worker" as const, account })),
    needs: [
      ...approvals.map((approval) => ({ kind: "approval" as const, approval })),
      ...inbox.map((item) => ({ kind: "inbox" as const, item })),
    ],
    chat: [],
  }
}

/** The row's quick action (p/n/a/d keys and card buttons). Enter opens
 *  the detail view instead — see app.tsx orchKey. */
export function orchEnter(ctl: Controller, row: OrchRow) {
  switch (row.kind) {
    case "goal":
      if (row.goal.status === "pursuing")
        void ctl.orchAction({ action: "pause_goal", goal_id: row.goal.id }, `Paused “${row.goal.title}”`)
      else if (row.goal.status === "paused" || row.goal.status === "budget_limited")
        void ctl.orchAction({ action: "resume_goal", goal_id: row.goal.id }, `Resumed “${row.goal.title}”`)
      else ctl.toast(`“${row.goal.title}” is ${row.goal.status.replace(/_/g, " ")}`)
      return
    case "task":
      if (row.task.status === "done" || row.task.status === "failed")
        ctl.toast(`“${row.task.title}” is ${row.task.status}`)
      else void ctl.orchAction({ action: "nudge_task", task_id: row.task.id }, `Nudged “${row.task.title}”`)
      return
    case "worker":
      ctl.openWorker(row.account.id)
      return
    case "approval":
      void ctl.orchDecide(row.approval, true)
      return
    case "inbox":
      if (row.item.task_id)
        void ctl.orchAction({ action: "nudge_task", task_id: row.item.task_id }, "Nudged — keep going")
      else void ctl.orchAction({ action: "resolve_inbox", inbox_id: row.item.id }, "Marked resolved")
      return
  }
}

// ---- Detail views -------------------------------------------------------

export type OrchDetailRow =
  | { kind: "task"; task: OrchTask }
  | { kind: "action"; id: string; label: string }

/** Selectable rows of the open detail view, in render order. */
export function orchDetailRows(s: State): OrchDetailRow[] {
  const detail = s.orchDetail
  if (!detail) return []
  const board = s.orchestrator.data
  const data = s.orchDetailData.data
  const tasks = data?.tasks?.length ? data.tasks
    : (board?.tasks ?? []).filter((t) =>
        detail.kind === "goal" ? t.goal_id === detail.id : t.account_id === detail.id)
  if (detail.kind === "goal") {
    const goal = data?.goal ?? board?.goals.find((g) => g.id === detail.id)
    const rows: OrchDetailRow[] = tasks.map((task) => ({ kind: "task" as const, task }))
    if (goal?.status === "pursuing") rows.push({ kind: "action", id: "pause", label: "[P] Pause goal" })
    else if (goal?.status === "paused" || goal?.status === "budget_limited")
      rows.push({ kind: "action", id: "resume", label: "[P] Resume goal" })
    rows.push({ kind: "action", id: "add_task", label: "[A] Add task" })
    rows.push({ kind: "action", id: "budget", label: "[B] Edit budget" })
    if (goal && goal.status !== "achieved" && goal.status !== "unmet")
      rows.push({ kind: "action", id: "close_goal", label: "[X] Close goal…" })
    return rows
  }
  if (detail.kind === "task") {
    return [
      { kind: "action", id: "open_chat", label: "[O] Open worker chat" },
      { kind: "action", id: "nudge", label: "[N] Nudge" },
      { kind: "action", id: "instruct", label: "[G] Send instruction…" },
      { kind: "action", id: "close_evidence", label: "[E] Close with evidence…" },
    ]
  }
  return [
    { kind: "action", id: "open_chat", label: "[O] Open chat" },
    // Worker detail lists the tasks it is holding, not finished ones.
    ...tasks.filter((t) => t.status !== "done" && t.status !== "failed")
      .map((task) => ({ kind: "task" as const, task })),
  ]
}

/** Activate a detail row (Enter/click, or its letter shortcut via id). */
export function orchDetailEnter(ctl: Controller, s: State, row: OrchDetailRow) {
  if (row.kind === "task") return ctl.openOrchDetail("task", row.task.id)
  const detail = s.orchDetail
  if (!detail) return
  const board = s.orchestrator.data
  const data = s.orchDetailData.data
  if (detail.kind === "goal") {
    const goal = data?.goal ?? board?.goals.find((g) => g.id === detail.id)
    switch (row.id) {
      case "pause":
        return void ctl.orchAction({ action: "pause_goal", goal_id: detail.id }, `Paused “${goal?.title ?? "goal"}”`)
      case "resume":
        return void ctl.orchAction({ action: "resume_goal", goal_id: detail.id }, `Resumed “${goal?.title ?? "goal"}”`)
      case "add_task":
        return ctl.store.set({ orchForm: { kind: "add_task", goal_id: detail.id } })
      case "budget":
        return ctl.store.set({ orchForm: { kind: "budget", goal_id: detail.id } })
      case "close_goal":
        return ctl.setOverlay({
          kind: "confirm",
          title: "Close this goal?",
          body: `“${goal?.title ?? "This goal"}” stops being pursued. Mark it achieved, or unmet if it fell short.`,
          confirm: "Mark achieved",
          alt: {
            label: "Mark unmet",
            run: () => void ctl.orchAction(
              { action: "close_goal", goal_id: detail.id, status: "unmet" }, "Goal closed as unmet"),
          },
          run: () => void ctl.orchAction(
            { action: "close_goal", goal_id: detail.id, status: "achieved" }, "Goal closed as achieved"),
        })
    }
  }
  if (detail.kind === "task") {
    const task = data?.task ?? board?.tasks.find((t) => t.id === detail.id)
    switch (row.id) {
      case "open_chat": {
        if (!task?.account_id) return ctl.toast("This task has no worker account yet.")
        const title = data?.sessions.find((x) => x.session_id === task.session_id)?.title ?? task.title
        return void ctl.openWorkerChat(task.account_id, task.session_id ?? null, title)
      }
      case "nudge":
        return void ctl.orchAction({ action: "nudge_task", task_id: detail.id },
          `Nudged “${task?.title ?? "task"}”`)
      case "instruct":
        return ctl.setOverlay({ kind: "prompt", title: "Send instruction to worker",
          placeholder: "What should the worker do next?", initial: "",
          action: "orch_send_instruction", target: detail.id })
      case "close_evidence":
        return ctl.setOverlay({ kind: "prompt", title: "Close task with evidence",
          placeholder: "Evidence it is done (link, result, …)", initial: "",
          action: "orch_close_task", target: detail.id })
    }
  }
  if (detail.kind === "worker" && row.id === "open_chat") ctl.openWorker(detail.id)
}

/** Footer key hints for the focused region / detail view / form. */
export function orchHints(s: State): [string, string][] {
  if (s.orchForm)
    return [["↵", s.orchForm.kind === "add_task" ? "Create task" : "Save budget"],
      ["Tab", "Field"], ["Esc", "Cancel"]]
  if (s.orchNeedsDetail)
    return [["↵", "Reply / decide"], ["Esc", "Back to Needs You"]]
  if (s.orchDetail) {
    switch (s.orchDetail.kind) {
      case "goal":
        return [["↵", "Select"], ["P", "Pause/Resume"], ["A", "Add task"],
          ["B", "Budget"], ["X", "Close"], ["Esc", "Back"]]
      case "task":
        return [["O", "Open chat"], ["N", "Nudge"], ["G", "Instruct"],
          ["E", "Close + evidence"], ["Esc", "Back"]]
      case "worker":
        return [["↵", "Select"], ["O", "Open chat"], ["Esc", "Back"]]
    }
  }
  if (s.orchRegion === "chat") {
    const hasOrchestrator = !!s.orchestrator.data?.orchestrator_account || !!s.orchChat.data?.account_id
    return hasOrchestrator
      ? [["↵", "Send"], ["@", "Mention"], ["/", "Commands"], ["Esc", "Panels"]]
      : [["↑↓", "Pick account"], ["↵", "Set orchestrator"], ["Tab", "Region"]]
  }
  const rows = orchRows(s)
  const list = rows[s.orchRegion]
  const row = list[Math.min(s.orchIndex[s.orchRegion], Math.max(0, list.length - 1))]
  const tail: [string, string][] = [["i", "Chat"], ["Tab", "Region"],
    ["P", s.orchestrator.data?.paused ? "Resume all" : "Pause all"]]
  if (!row) return tail
  switch (row.kind) {
    case "goal":
      return row.goal.status === "pursuing" ? [["↵", "Details"], ["p", "Pause goal"], ...tail]
        : row.goal.status === "paused" || row.goal.status === "budget_limited"
          ? [["↵", "Details"], ["p", "Resume goal"], ...tail]
          : [["↵", "Details"], ...tail]
    case "task":
      return row.task.status === "done" || row.task.status === "failed"
        ? [["↵", "Details"], ...tail]
        : [["↵", "Details"], ["n", "Nudge"], ["x", "Close task"], ...tail]
    case "worker":
      return [["↵", "Details"], ...tail]
    case "approval":
      return [["↵", "Detail"], ["a", "Approve"], ["d", "Deny"], ...tail]
    case "inbox":
      return row.item.task_id
        ? [["↵", "Detail + reply"], ["n", "Nudge"], ["r", "Resolved"], ...tail]
        : [["↵", "Detail + reply"], ["r", "Resolved"], ...tail]
  }
}

// A spinner that survives plain terminal fonts (the braille frames used
// in the sidebar render as tofu in some). Quarter moons read as motion.
const SPIN = ["◐", "◓", "◑", "◒"] as const
const spin = (tick: number) => SPIN[((tick % SPIN.length) + SPIN.length) % SPIN.length]!

/** "████░░░░" progress bar; total 0 renders empty. */
export function bar(done: number, total: number, cells: number): string {
  if (total <= 0 || cells <= 0) return "░".repeat(Math.max(0, cells))
  const filled = Math.max(0, Math.min(cells, Math.round((done / total) * cells)))
  return "█".repeat(filled) + "░".repeat(cells - filled)
}

function goalMark(g: OrchGoal, tick: number): { icon: string; color: string } {
  switch (g.status) {
    case "drafting": return { icon: "✎", color: theme.yellow }
    case "pursuing": return { icon: spin(tick), color: theme.metaBlue }
    case "paused": return { icon: "○", color: theme.yellow }
    case "achieved": return { icon: "✓", color: theme.green }
    case "unmet": return { icon: "✕", color: theme.red }
    case "budget_limited": return { icon: "⚠", color: theme.red }
  }
}

function taskMark(t: OrchTask, tick: number): { icon: string; color: string } {
  switch (t.status) {
    case "working": return { icon: spin(tick), color: theme.metaBlue }
    case "waiting_approval": return { icon: "⚠", color: theme.yellow }
    case "open": return { icon: "○", color: theme.textMuted }
    case "blocked": return { icon: "✕", color: theme.red }
    case "done": return { icon: "✓", color: theme.green }
    case "failed": return { icon: "✕", color: theme.red }
  }
}

function workerMark(a: Account, tick: number): { icon: string; color: string } {
  switch (accountActivity(a)) {
    case "approval": return { icon: "⚠", color: theme.yellow }
    case "offline": return { icon: "✕", color: theme.red }
    case "auth": return { icon: "!", color: theme.red }
    case "idle": return { icon: "●", color: theme.green }
    case "connecting": return { icon: "○", color: theme.textFaint }
    default: return { icon: spin(tick), color: theme.metaBlue }
  }
}

function quotaColor(pct: number): string {
  return pct >= 95 ? theme.red : pct >= 80 ? theme.yellow : theme.green
}

function Btn(props: { label: string; color?: string; onClick: () => void }) {
  const [hover, setHover] = useState(false)
  return (
    <box flexShrink={0} backgroundColor={hover ? theme.hover : theme.raised} paddingX={1}
      onMouseOver={() => setHover(true)} onMouseOut={() => setHover(false)}
      onMouseDown={(e) => { e.stopPropagation(); props.onClick() }}>
      <text fg={props.color ?? theme.link} attributes={TextAttributes.BOLD}
        selectable={false} wrapMode="none">{props.label}</text>
    </box>
  )
}

function Pill(props: { text: string; color: string }) {
  return (
    <box flexShrink={0} backgroundColor={mix(props.color, theme.bg, 0.78)} paddingX={1}>
      <text fg={props.color} attributes={TextAttributes.BOLD} selectable={false} wrapMode="none">
        {props.text}
      </text>
    </box>
  )
}

/** Transcript text with known @mentions highlighted. */
function MentionText(props: { text: string; known: Set<string>; fg: string }) {
  const segments = mentionSegments(props.text, props.known)
  return (
    <text fg={props.fg} wrapMode="word">
      {segments.map((seg, i) => seg.mention
        ? <span key={i} fg={theme.link} bg={theme.selection} attributes={TextAttributes.BOLD}>{seg.text}</span>
        : <span key={i}>{seg.text}</span>)}
    </text>
  )
}

const scrollOpts = {
  verticalScrollbarOptions: { trackOptions: { foregroundColor: theme.raised, backgroundColor: theme.surface } },
}

/** One bordered region. Focused = blue border + bright title. */
function Panel(props: {
  title: string; count?: number; focused: boolean; hint?: string
  width?: number; flexGrow?: number; height?: number
  scrollRef?: RefObject<ScrollBoxRenderable | null>; innerScroll?: boolean
  /** Body fills the panel height (chat: transcript scroll + composer). */
  fill?: boolean
  /** Clicking the title row (collapse/expand toggles live here). */
  onTitleClick?: () => void
  children: ReactNode
}) {
  const body = props.innerScroll
    ? <scrollbox ref={props.scrollRef} flexGrow={1} flexBasis={0} minHeight={0} {...scrollOpts}>
        <box flexDirection="column">{props.children}</box>
      </scrollbox>
    : props.fill
      ? <box flexDirection="column" flexGrow={1} flexBasis={0} minHeight={0}>{props.children}</box>
      : <box flexDirection="column" flexShrink={0}>{props.children}</box>
  return (
    <box flexDirection="column" border borderStyle="rounded"
      borderColor={props.focused ? theme.metaBlue : theme.divider}
      backgroundColor={theme.surface} paddingX={1}
      {...(props.width ? { width: props.width, flexShrink: 0 } : {})}
      {...(props.flexGrow ? { flexGrow: props.flexGrow, flexBasis: 0, minHeight: 0 } : { flexShrink: 0 })}
      {...(props.height ? { height: props.height } : {})}>
      <box height={1} flexShrink={0} flexDirection="row" gap={1}
        onMouseDown={props.onTitleClick ? () => props.onTitleClick!() : undefined}>
        <text fg={props.focused ? theme.link : theme.textMuted} attributes={TextAttributes.BOLD}
          selectable={false} wrapMode="none" flexShrink={0}>
          {`${props.focused ? "▸" : " "} ${props.title}`}
        </text>
        {props.count !== undefined
          ? <text fg={theme.metadata} selectable={false} wrapMode="none">{String(props.count)}</text> : null}
        <box flexGrow={1} />
        {props.hint
          ? <text fg={theme.textFaint} selectable={false} wrapMode="none">{props.hint}</text> : null}
      </box>
      {body}
    </box>
  )
}

function Empty(props: { icon: string; color: string; lines: string[] }) {
  return (
    <box flexDirection="column" flexShrink={0} paddingY={1} paddingLeft={1}>
      <text fg={props.color} attributes={TextAttributes.BOLD} selectable={false}>
        {`${props.icon} ${props.lines[0] ?? ""}`}
      </text>
      {props.lines.slice(1).map((line, i) => (
        <text key={i} fg={theme.textMuted} paddingLeft={2} wrapMode="word">{line}</text>
      ))}
    </box>
  )
}

// ---- Orchestrator chat composer -----------------------------------------
// Same manners as the main composer (Enter sends, Shift+Enter newline,
// slash menu with ↑↓/Tab/Enter), plus: Tab with the menu closed cycles
// back to the panels, Esc leaves to the panels — except that with an
// empty box and a proposal card waiting, Enter creates the goal and
// Esc dismisses it.

const COMPOSER_KEYS = [
  { name: "return", action: "submit" as const },
  { name: "kpenter", action: "submit" as const },
  { name: "return", shift: true, action: "newline" as const },
  { name: "return", meta: true, action: "newline" as const },
  { name: "j", ctrl: true, action: "newline" as const },
]

function OrchComposer(props: { focused: boolean; disabled: boolean; hint: string; width: number }) {
  const { ctl, store } = useApp()
  const seed = useS((s) => s.orchComposerSeed)
  const awaiting = useS((s) => !!s.orchAwaiting)
  const ta = useRef<TextareaRenderable>(null)
  const seeded = useRef(0)
  const [text, setText] = useState("")
  const [cursor, setCursor] = useState(0)
  const [lines, setLines] = useState(1)
  const [pick, setPick] = useState(0)
  const [dismissed, setDismissed] = useState<string | null>(null)
  const accounts = useS((s) => s.accounts)
  const board = useS((s) => s.orchestrator.data)
  const approvals = useS((s) => s.approvals)
  const matches = useMemo(() => orchSlashSuggestions(text), [text])
  const selected = Math.min(pick, Math.max(0, matches.length - 1))
  const menuOpen = props.focused && dismissed !== text && matches.length > 0 &&
    !(matches.length === 1 && matches[0]!.label === text)
  // @mention menu: an @token ending at the cursor, anywhere in the
  // text. It wins over the slash menu ("/goal @wr" is a mention, not a
  // command) and works before an orchestrator account is picked —
  // candidates come from the account list, board or no board.
  const token = mentionToken(text, cursor)
  const candidates = useMemo(() => {
    const covered = new Set(approvals.map((a) => a.id))
    const inbox = (board?.inbox ?? []).filter((i) =>
      !i.resolved_at && !(i.approval_id && covered.has(i.approval_id)))
    return mentionCandidates(accounts, board, approvals, inbox,
      store.get().autoApproveGlobal)
  }, [accounts, board, approvals])
  const mentionList = useMemo(
    () => (token ? mentionMatches(candidates, token.query).slice(0, 8) : []),
    [candidates, token?.query]) // eslint-disable-line react-hooks/exhaustive-deps
  const mentionSel = Math.min(pick, Math.max(0, mentionList.length - 1))
  const mentionOpen = props.focused && !!token &&
    dismissed !== text && mentionList.length > 0 &&
    !(mentionList.length === 1 && mentionList[0]!.alias === token.query.toLowerCase())
  const surface = props.focused ? theme.card : theme.surface
  // "/goal @wrk …" — show exactly which worker is tagged, before sending.
  const goalTag = useMemo(() => {
    const m = text.match(/^\/goal\b\s*(.*)$/s)
    if (!m) return null
    const parsed = parseGoalArg(m[1]!)
    const tagged = parsed.aliases
      .map((alias) => candidates.find((c) => c.alias === alias && c.kind === "account"))
      .filter((c): c is Mention => !!c)
    return tagged.length || parsed.fast ? { tagged, fast: parsed.fast } : null
  }, [text, candidates])

  function sync() {
    const t = ta.current
    if (!t) return
    setText(t.plainText)
    setCursor(t.editBuffer.cellOffsetToStringIndex(t.cursorOffset))
    // Only ever flip to non-empty here: onContentChange can lag a fast
    // "@n1" and a stale empty read would re-arm the question card's
    // number keys mid-token. Empty is set explicitly on submit/clear.
    if (t.plainText.trim() && store.get().orchComposerEmpty)
      store.set({ orchComposerEmpty: false })
    setLines(Math.max(1, Math.min(3, t.editorView.getTotalVirtualLineCount() || t.lineCount || 1)))
    setPick(0)
  }

  function pickMention(m: Mention) {
    if (!token) return
    const next = applyMention(text, token, m.alias)
    setValue(next.text, next.cursor)
  }

  function setValue(v: string, at?: number) {
    const t = ta.current
    if (!t) return
    t.setText(v)
    if (at == null) t.gotoBufferEnd()
    else t.cursorOffset = t.editBuffer.stringIndexToCellOffset(at)
    store.set({ orchComposerEmpty: !v.trim() })
    sync()
    setTimeout(sync, 16)
  }

  // "/" pressed on a panel lands here pre-typed.
  useEffect(() => {
    if (!seed || seed.nonce === seeded.current) return
    seeded.current = seed.nonce
    const cur = ta.current?.plainText ?? ""
    setValue(cur ? cur + seed.text : seed.text)
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [seed])

  function submit() {
    const t = ta.current
    if (!t) return
    let value = t.plainText
    if (mentionOpen) return pickMention(mentionList[mentionSel]!)
    if (props.disabled) {
      // No orchestrator yet: Enter on an empty box picks the highlighted
      // account above; with text, say what is missing instead of silence.
      if (!value.trim()) {
        const account = accounts[Math.min(store.get().orchPickerIndex, accounts.length - 1)]
        if (account) void ctl.setOrchestrator(account.id)
      } else ctl.toast("Pick an orchestrator account above first (↑↓ + Enter on an empty box)", "info")
      return
    }
    if (menuOpen) {
      const c = matches[selected]!
      if (!c.submit) return setValue(c.insert)
      value = c.insert
    }
    if (!value.trim()) {
      // Empty box + proposal card: Enter is Create goal. Read the store,
      // not the render closure: a fast Enter/Esc can outrun a rerender.
      if (store.get().orchChat.data?.proposal) void ctl.orchProposal(true)
      return
    }
    t.setText("")
    store.set({ orchComposerEmpty: true })
    sync()
    void ctl.orchChatSend(value)
  }

  useKeyboard((key) => {
    if (!props.focused) return
    // A printable key means the box is about to be non-empty; flip the
    // flag synchronously so a fast "@n1" digit is not eaten by the
    // question card's number-key answers before onContentChange syncs.
    if (key.name.length === 1 && !/^[1-9]$/.test(key.name) && !key.ctrl && !key.meta
      && store.get().orchComposerEmpty)
      store.set({ orchComposerEmpty: false })
    if (key.name === "backspace" || key.name === "delete") {
      setTimeout(() => {
        if (!(ta.current?.plainText ?? "").trim()) store.set({ orchComposerEmpty: true })
      }, 16)
    }
    if (key.name === "escape") {
      key.preventDefault()
      if (menuOpen || mentionOpen) return setDismissed(text)
      // Read the textarea and store themselves: render state can lag a
      // fast send-then-Esc or a double-Esc after dismissing.
      if (store.get().orchChat.data?.proposal && !(ta.current?.plainText ?? text).trim())
        return void ctl.orchProposal(false)
      return store.set({ orchRegion: "goals", focus: "list" })
    }
    if (key.name === "tab") {
      key.preventDefault()
      if (mentionOpen) return pickMention(mentionList[mentionSel]!)
      if (menuOpen) return setValue(matches[selected]!.insert)
      return store.set({ orchRegion: key.shift ? "needs" : "goals", focus: "list" })
    }
    if ((menuOpen || mentionOpen) && (key.name === "up" || key.name === "down")) {
      key.preventDefault()
      const n = mentionOpen ? mentionList.length : matches.length
      const d = key.name === "up" ? -1 : 1
      setPick((p) => (Math.min(p, n - 1) + d + n) % n)
      return
    }
    // No orchestrator yet and no menu open: ↑↓ move the account picker.
    if (props.disabled && !text && (key.name === "up" || key.name === "down")) {
      key.preventDefault()
      const cur = Math.min(store.get().orchPickerIndex, Math.max(0, accounts.length - 1))
      const next = Math.max(0, Math.min(accounts.length - 1, cur + (key.name === "up" ? -1 : 1)))
      store.set({ orchPickerIndex: next })
    }
  })

  return (
    <box flexDirection="column" flexShrink={0}>
      {goalTag ? (
        <box flexDirection="row" gap={1} marginBottom={1} paddingX={1} flexShrink={0}
          backgroundColor={theme.raised} border={["left"]} borderStyle="heavy" borderColor={theme.green}>
          <text fg={theme.green} attributes={TextAttributes.BOLD} selectable={false} wrapMode="none">
            {goalTag.fast ? "⚡ --fast" : "→ worker"}
          </text>
          <text fg={theme.text} selectable={false} wrapMode="none">
            {truncate(goalTag.tagged.length
              ? goalTag.tagged.map((m) => `@${m.alias} ${m.label} (${m.detail.split(" · ")[0]})`).join(" · ")
              : "bỏ qua câu hỏi, tự điền assumptions", Math.max(12, props.width - 16))}
          </text>
        </box>
      ) : null}
      {mentionOpen ? (
        <MentionMenu list={mentionList} selected={mentionSel} width={props.width}
          footer="↑↓ choose · Tab/Enter/click tag · @n1 + text replies to Needs You · Esc close"
          onPick={pickMention} />
      ) : null}
      {menuOpen && !mentionOpen ? (
        <box flexDirection="column" marginBottom={1} border={["left"]} borderColor={theme.divider}
          backgroundColor={theme.surface} paddingX={1}>
          {matches.map((c, i) => {
            const on = i === selected
            return (
              <box key={c.key} flexDirection="row" height={1} paddingX={1} gap={1}
                backgroundColor={on ? theme.selection : undefined}
                onMouseDown={() => setValue(c.insert)}>
                <text selectable={false} wrapMode="none">
                  <span fg={on ? "#FFFFFF" : theme.link}>{c.label}</span>
                  <span fg={theme.textFaint}>{c.args ? ` ${c.args}` : ""}</span>
                </text>
                <box flexGrow={1} />
                <text fg={on ? theme.text : theme.textMuted} selectable={false} wrapMode="none">
                  {truncate(c.desc, Math.max(8, props.width - c.label.length - (c.args?.length ?? 0) - 10))}
                </text>
              </box>
            )
          })}
          <box flexDirection="row" height={1} paddingX={1}>
            <text fg={theme.textFaint} selectable={false} wrapMode="none">↑↓ choose · Tab/Enter fill · Esc close</text>
          </box>
        </box>
      ) : null}
      <box flexDirection="column" backgroundColor={surface} border={["left"]}
        borderStyle={props.focused ? "heavy" : "single"}
        borderColor={props.focused ? theme.metaBlue : theme.divider}
        paddingLeft={1} paddingRight={2}>
        <box flexDirection="row" height={lines} flexShrink={0} gap={1}>
          <textarea
            ref={ta}
            focused={props.focused}
            placeholder={props.disabled
              ? ` ${props.hint} — @mention still works`
              : " Message the orchestrator — @mention, /goal, /login, /status"}
            placeholderColor={props.focused ? theme.textSoft : theme.textFaint}
            textColor={theme.text}
            focusedTextColor="#FFFFFF"
            backgroundColor={surface}
            focusedBackgroundColor={surface}
            cursorColor={theme.link}
            cursorStyle={{ style: "line", blinking: false }}
            selectionBg={theme.selection}
            wrapMode="word"
            keyBindings={COMPOSER_KEYS}
            onSubmit={submit}
            onContentChange={sync}
            onCursorChange={sync}
            flexGrow={1}
          />
          <box flexShrink={0} onMouseDown={() => submit()}>
            <text fg={awaiting ? theme.link : text.trim() ? theme.link : theme.textFaint}
              attributes={text.trim() ? TextAttributes.BOLD : 0} selectable={false} wrapMode="none">
              {awaiting ? "Thinking…" : "↵ Send"}
            </text>
          </box>
        </box>
      </box>
    </box>
  )
}

// ---- Detail forms --------------------------------------------------------
// Inline in the detail view; while one is open it owns the keyboard
// (app.tsx steps aside). Tab/↑↓ move between fields, ←→ cycle a
// choice field, Enter confirms, Esc cancels.

function FormField(props: {
  label: string; active: boolean; children: ReactNode
}) {
  return (
    <box flexDirection="row" gap={1} flexShrink={0} alignItems="center"
      backgroundColor={props.active ? theme.selection : undefined} paddingX={1}>
      <text fg={props.active ? theme.link : theme.textMuted} attributes={TextAttributes.BOLD}
        selectable={false} wrapMode="none" flexShrink={0}>
        {`${props.active ? "▸" : " "} ${props.label}`}
      </text>
      {props.children}
    </box>
  )
}

const formInput = {
  placeholderColor: theme.textFaint,
  textColor: "#FFFFFF",
  focusedTextColor: "#FFFFFF",
  backgroundColor: theme.raised,
  focusedBackgroundColor: theme.raised,
  cursorColor: theme.metaBlue,
} as const

function AddTaskForm(props: {
  goalId: string; accounts: Account[]; sessions: { session_id: string; title: string }[]
  orchestratorAccount?: string | null
}) {
  const { ctl, store } = useApp()
  // Default worker: first account that is not the orchestrator itself.
  const workers = props.accounts.length ? props.accounts : []
  const [title, setTitle] = useState("")
  const [field, setField] = useState(0)
  const [accountIdx, setAccountIdx] = useState(() =>
    Math.max(0, workers.findIndex((a) => a.id !== props.orchestratorAccount)))
  const [sessionIdx, setSessionIdx] = useState(0) // 0 = new chat
  const [sessions, setSessions] = useState(props.sessions)
  const done = useRef(false)
  const account = workers[Math.min(accountIdx, Math.max(0, workers.length - 1))]
  const sessionLabel = sessionIdx === 0 ? "New chat"
    : sessions[sessionIdx - 1]?.title ?? "New chat"

  // Existing sessions belong to the chosen worker; goal detail does not
  // carry them, so fetch per account (New chat stays the default).
  useEffect(() => {
    if (!account) return
    let live = true
    setSessionIdx(0)
    ctl.request("sessions", { account_id: account.id, archived: false })
      .then((res) => {
        if (live) setSessions(res.sessions
          .filter((s) => s.session_id)
          .map((s) => ({ session_id: s.session_id!, title: s.title })))
      })
      .catch(() => { if (live) setSessions([]) })
    return () => { live = false }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [account?.id])

  const cancel = () => store.set({ orchForm: null })
  const create = async () => {
    if (done.current) return
    if (!title.trim()) return ctl.toast("Give the task a title first.", "error")
    if (!account) return ctl.toast("No worker account to assign.", "error")
    done.current = true
    const ok = await ctl.orchAction({
      action: "add_task", goal_id: props.goalId, account_id: account.id,
      title: title.trim(),
      ...(sessionIdx > 0 && sessions[sessionIdx - 1]
        ? { session_id: sessions[sessionIdx - 1]!.session_id } : {}),
    }, `Task added for ${account.label}: “${title.trim()}”`)
    if (ok) cancel()
    else done.current = false
  }

  useKeyboard((key) => {
    if (key.name === "escape") return key.preventDefault(), cancel()
    if (key.name === "tab") return key.preventDefault(),
      setField((f) => (f + (key.shift ? 2 : 1)) % 3)
    if (key.name === "up" || key.name === "down")
      return key.preventDefault(), setField((f) => (f + (key.name === "up" ? 2 : 1)) % 3)
    if ((key.name === "left" || key.name === "right") && field > 0) {
      key.preventDefault()
      const d = key.name === "left" ? -1 : 1
      if (field === 1 && workers.length)
        setAccountIdx((i) => (i + d + workers.length) % workers.length)
      if (field === 2)
        setSessionIdx((i) => (i + d + sessions.length + 1) % (sessions.length + 1))
      return
    }
    if (key.name === "return" && field > 0) return key.preventDefault(), void create()
  })

  const cycle = (label: string, onCycle: (d: number) => void) => (
    <box flexDirection="row" gap={1} flexShrink={0}>
      <box onMouseDown={() => onCycle(-1)}><text fg={theme.link} selectable={false}>‹</text></box>
      <text fg={theme.text} attributes={TextAttributes.BOLD} selectable={false} wrapMode="none">{label}</text>
      <box onMouseDown={() => onCycle(1)}><text fg={theme.link} selectable={false}>›</text></box>
    </box>
  )

  return (
    <box flexDirection="column" flexShrink={0} border borderStyle="rounded" borderColor={theme.metaBlue}
      backgroundColor={theme.card} paddingX={1} marginBottom={1}>
      <text fg={theme.link} attributes={TextAttributes.BOLD} selectable={false} wrapMode="none">
        Add task
      </text>
      <FormField label="Title" active={field === 0}>
        <box flexGrow={1} backgroundColor={theme.raised} paddingX={1}>
          <input focused={field === 0} value={title} placeholder="What should the worker do?"
            {...formInput} onInput={(v: string) => setTitle(v)} onSubmit={() => void create()} />
        </box>
      </FormField>
      <FormField label="Worker" active={field === 1}>
        {cycle(account?.label ?? "—", (d) => workers.length &&
          setAccountIdx((i) => (i + d + workers.length) % workers.length))}
        <text fg={theme.textFaint} selectable={false} wrapMode="none">←→</text>
      </FormField>
      <FormField label="Session" active={field === 2}>
        {cycle(truncate(sessionLabel, 36), (d) =>
          setSessionIdx((i) => (i + d + sessions.length + 1) % (sessions.length + 1)))}
        <text fg={theme.textFaint} selectable={false} wrapMode="none">←→</text>
      </FormField>
      <box flexDirection="row" gap={1} marginTop={0}>
        <Btn label="[↵] Create task" color={theme.green} onClick={() => void create()} />
        <Btn label="[Esc] Cancel" onClick={cancel} />
        <text fg={theme.textFaint} selectable={false} wrapMode="none">Tab/↑↓ field</text>
      </box>
    </box>
  )
}

function BudgetForm(props: { goal: OrchGoal }) {
  const { ctl, store } = useApp()
  const b = props.goal.budget ?? {}
  const fields = [
    { key: "max_nudges", label: "Max nudges" },
    { key: "max_rounds", label: "Max rounds" },
    { key: "max_minutes", label: "Max minutes" },
    { key: "quota_percent", label: "Quota %" },
  ] as const
  const [values, setValues] = useState<string[]>(() =>
    fields.map((f) => (b[f.key] != null ? String(b[f.key]) : "")))
  const [field, setField] = useState(0)
  const done = useRef(false)
  const cancel = () => store.set({ orchForm: null })
  const save = async () => {
    if (done.current) return
    const budget: Record<string, number | null> = {}
    for (const [i, f] of fields.entries()) {
      const raw = values[i]!.trim()
      if (!raw) { budget[f.key] = null; continue }
      const n = Number(raw)
      if (!Number.isFinite(n) || n < 0) return ctl.toast(`${f.label} must be a number.`, "error")
      budget[f.key] = Math.round(n)
    }
    done.current = true
    const ok = await ctl.orchAction(
      { action: "update_goal_budget", goal_id: props.goal.id, budget },
      `Budget updated for “${props.goal.title}”`)
    if (ok) cancel()
    else done.current = false
  }

  useKeyboard((key) => {
    if (key.name === "escape") return key.preventDefault(), cancel()
    if (key.name === "tab") return key.preventDefault(),
      setField((f) => (f + (key.shift ? fields.length - 1 : 1)) % fields.length)
    if (key.name === "up" || key.name === "down")
      return key.preventDefault(),
        setField((f) => (f + (key.name === "up" ? fields.length - 1 : 1)) % fields.length)
  })

  return (
    <box flexDirection="column" flexShrink={0} border borderStyle="rounded" borderColor={theme.metaBlue}
      backgroundColor={theme.card} paddingX={1} marginBottom={1}>
      <text fg={theme.link} attributes={TextAttributes.BOLD} selectable={false} wrapMode="none">
        {`Edit budget — ${truncate(props.goal.title, 40)}`}
      </text>
      {fields.map((f, i) => (
        <FormField key={f.key} label={f.label} active={field === i}>
          <box width={14} backgroundColor={theme.raised} paddingX={1}>
            <input focused={field === i} value={values[i]} placeholder="no limit"
              {...formInput}
              onInput={(v: string) => setValues((vs) => vs.map((x, j) => (j === i ? v : x)))}
              onSubmit={() => void save()} />
          </box>
          {values[i]!.trim() === ""
            ? <text fg={theme.textFaint} selectable={false} wrapMode="none">no limit</text> : null}
        </FormField>
      ))}
      <box flexDirection="row" gap={1}>
        <Btn label="[↵] Save budget" color={theme.green} onClick={() => void save()} />
        <Btn label="[Esc] Cancel" onClick={cancel} />
        <text fg={theme.textFaint} selectable={false} wrapMode="none">Tab/↑↓ field · empty = no limit</text>
      </box>
    </box>
  )
}

// ---- Ask→Goal cards ------------------------------------------------------
// Question card: at most 4 clarifying questions, options clickable or
// number-keyed (composer empty), a free-text box per question, and the
// recommended option marked. Spec card: the goal contract with
// Duyệt/Sửa/Huỷ. Both render inside the chat transcript.

function QuestionCard(props: {
  cardKey: string
  questions: ReturnType<typeof questionViews>
  goalId?: string | null
  goalTitle?: string
}) {
  const { ctl, store } = useApp()
  const composerEmpty = useS((s) => s.orchComposerEmpty)
  const region = useS((s) => s.orchRegion)
  const focus = useS((s) => s.focus)
  const overlay = useS((s) => s.overlay)
  const [answers, setAnswers] = useState<Record<string, string>>(() =>
    Object.fromEntries(props.questions.filter((q) => q.answer).map((q) => [q.id, q.answer])))
  const [custom, setCustom] = useState<Record<string, string>>({})
  const [sent, setSent] = useState(false)
  const done = props.questions.every((q) => (answers[q.id] ?? "").trim())
  const current = props.questions.find((q) => !(answers[q.id] ?? "").trim())

  const choose = (qid: string, label: string) =>
    setAnswers((a) => ({ ...a, [qid]: label }))

  // Number keys answer the first unanswered question while the composer
  // is empty, so typing a message never triggers them.
  useKeyboard((key) => {
    if (sent || overlay || region !== "chat" || focus !== "composer" || !store.get().orchComposerEmpty) return
    if (!/^[1-9]$/.test(key.name) || key.ctrl || key.meta || key.shift) return
    const option = current?.options[Number(key.name) - 1]
    if (!current || !option) return
    key.preventDefault()
    choose(current.id, option.label)
  })

  const send = () => {
    if (!done || sent) return
    setSent(true)
    store.set((s) => ({ orchCardDone: { ...s.orchCardDone, [props.cardKey]: true } }))
    void ctl.orchAnswerQuestions(
      props.questions.map((q) => ({
        question_id: q.id, question: q.question, answer: answers[q.id]!.trim(),
      })), props.goalId)
  }

  return (
    <box flexDirection="column" flexShrink={0} marginTop={1} border borderStyle="rounded"
      borderColor={theme.yellow} backgroundColor={theme.card} paddingX={1}>
      <box flexDirection="row" gap={1}>
        <text fg={theme.yellow} attributes={TextAttributes.BOLD} selectable={false} wrapMode="none">
          {`? Cần bạn chốt ${props.questions.length} câu${props.goalTitle ? ` — ${truncate(props.goalTitle, 40)}` : ""}`}
        </text>
        <box flexGrow={1} />
        {done ? (
          <Btn label={sent ? "Đã gửi ✓" : "[↵] Gửi câu trả lời"} color={theme.green} onClick={send} />
        ) : null}
      </box>
      {props.questions.map((q, qi) => (
        <box key={q.id} flexDirection="column" flexShrink={0} marginTop={1}>
          <text fg={theme.text} attributes={TextAttributes.BOLD} wrapMode="word">
            {`${qi + 1}. ${q.question}`}
          </text>
          <box flexDirection="row" gap={1} flexWrap="wrap" paddingLeft={1}>
            {q.options.map((o, oi) => {
              const on = answers[q.id] === o.label
              return (
                <box key={oi} flexShrink={0} paddingX={1}
                  backgroundColor={on ? theme.selection : theme.raised}
                  border={["left"]} borderStyle="heavy"
                  borderColor={on ? theme.green : o.recommended ? theme.yellow : theme.raised}
                  onMouseDown={() => choose(q.id, o.label)}>
                  <text fg={on ? "#FFFFFF" : theme.text} selectable={false} wrapMode="none">
                    {`${on ? "✓ " : ""}${oi + 1}. ${o.label}${o.recommended ? " ★ khuyến nghị" : ""}`}
                  </text>
                </box>
              )
            })}
          </box>
          {q.allowCustom ? (
            <box flexDirection="row" gap={1} paddingLeft={1} alignItems="center">
              <text fg={theme.textFaint} selectable={false} wrapMode="none">hoặc tự nhập:</text>
              <box flexGrow={1} backgroundColor={theme.raised} paddingX={1}>
                <input value={custom[q.id] ?? ""} placeholder="Câu trả lời của bạn…"
                  {...formInput}
                  onInput={(v: string) => {
                    setCustom((c) => ({ ...c, [q.id]: v }))
                    if (v.trim()) choose(q.id, v.trim())
                  }}
                  onSubmit={send} />
              </box>
            </box>
          ) : null}
          {answers[q.id] ? (
            <text fg={theme.green} paddingLeft={1} wrapMode="word" selectable={false}>
              {`→ ${answers[q.id]}`}
            </text>
          ) : null}
        </box>
      ))}
      <box flexDirection="row" gap={1} marginTop={1}>
        <Btn label={sent ? "Đã gửi ✓" : "[↵] Gửi câu trả lời"}
          color={done && !sent ? theme.green : theme.textFaint} onClick={send} />
        <text fg={theme.textFaint} selectable={false} wrapMode="none">
          {done ? "đủ câu trả lời" : "chọn đủ các câu (phím số khi ô chat trống, hoặc bấm)"}
        </text>
      </box>
    </box>
  )
}

function SpecCard(props: {
  spec: OrchSpec
  title?: string
  goalId?: string | null
  /** Proposal-backed: Duyệt creates the goal, Huỷ dismisses it. */
  proposal?: boolean
}) {
  const { ctl } = useApp()
  const view = specView(props.spec)
  if (!view) return null
  const section = (label: string, items: string[], color: string) => items.length ? (
    <text fg={color} wrapMode="word">
      <span fg={theme.metadata} attributes={TextAttributes.BOLD}>{`${label}: `}</span>
      {items.join(" · ")}
    </text>
  ) : null
  return (
    <box flexDirection="column" flexShrink={0} marginTop={1} border borderStyle="rounded"
      borderColor={theme.metaBlue} backgroundColor={theme.card} paddingX={1}>
      <box flexDirection="row" gap={1}>
        <text fg={theme.link} attributes={TextAttributes.BOLD} selectable={false} wrapMode="none">
          {`◆ Spec${props.title ? `: ${truncate(props.title, 44)}` : ""}`}
        </text>
        {view.fast ? <Pill text="⚡ fast" color={theme.yellow} /> : null}
        <Pill text={view.status} color={theme.textMuted} />
      </box>
      {view.objective ? (
        <text fg={theme.textSoft} wrapMode="word">
          <span fg={theme.metadata} attributes={TextAttributes.BOLD}>{"Objective: "}</span>
          {view.objective}
        </text>
      ) : null}
      {section("SCOPE IN", view.scopeIn, theme.textSoft)}
      {section("SCOPE OUT", view.scopeOut, theme.textMuted)}
      {section("CRITERIA", view.criteria, theme.green)}
      {section("CONSTRAINTS", view.constraints, theme.textSoft)}
      {section("ASSUMPTIONS · BẠN", view.assumptionsUser, theme.textSoft)}
      {section("ASSUMPTIONS · AI", view.assumptionsAi, theme.yellow)}
      {section("OPEN QUESTIONS", view.openQuestions, theme.yellow)}
      <box flexDirection="row" gap={1} marginTop={1}>
        <Btn label="Duyệt" color={theme.green}
          onClick={() => void ctl.orchSpec("approve", props.spec, props.goalId)} />
        <Btn label="Sửa" color={theme.link}
          onClick={() => void ctl.orchSpec("edit", props.spec, props.goalId)} />
        <Btn label="Huỷ" color={theme.red}
          onClick={() => void ctl.orchSpec("cancel", props.spec, props.goalId)} />
        {props.proposal
          ? <text fg={theme.textFaint} selectable={false} wrapMode="none">Duyệt = tạo goal + tasks</text>
          : null}
      </box>
    </box>
  )
}

/** Full Needs-You item: wrapped/scrollable text, reply box for inbox
 *  items, Approve/Deny for approvals, and why auto-approve skipped it. */
function NeedsDetailView(props: {
  code: string
  approval?: Approval
  item?: OrchInboxItem
  meta: string
  onBack: () => void
}) {
  const { ctl } = useApp()
  const accounts = useS((s) => s.accounts)
  const global = useS((s) => s.autoApproveGlobal)
  const [reply, setReply] = useState("")
  const [sent, setSent] = useState(false)
  const a = props.approval
  const item = props.item
  const blocked = a
    ? approvalAutoApproveReason(a, accounts.find((x) => x.id === a.account_id), global)
    : item
      ? inboxAutoApproveReason(item, accounts.find((x) => x.id === item.account_id), global)
      : ""
  const send = () => {
    const body = reply.trim()
    if (!body || sent) return
    setSent(true)
    void ctl.orchReplyNeeds(props.code, body).then((ok) => {
      if (ok) props.onBack()
      else setSent(false)
    })
  }
  useKeyboard((key) => {
    if (key.name === "escape") {
      key.preventDefault()
      props.onBack()
    }
  })
  return (
    <box flexDirection="column" flexGrow={1} flexBasis={0} minHeight={0} minWidth={0}
      border borderStyle="rounded" borderColor={theme.red}
      backgroundColor={theme.surface} paddingX={1}>
      <box height={1} flexShrink={0} flexDirection="row" gap={1}>
        <text fg={theme.red} attributes={TextAttributes.BOLD} selectable={false} wrapMode="none">
          {`@${props.code} ${a ? "⚠ APPROVAL" : "NEEDS YOU"}`}
        </text>
        <text fg={theme.textFaint} wrapMode="none" flexShrink={1}>{props.meta}</text>
        <box flexGrow={1} />
        <Btn label="[Esc] Back" onClick={props.onBack} />
      </box>
      <scrollbox flexGrow={1} flexBasis={0} minHeight={0} {...scrollOpts}>
        <box flexDirection="column" flexShrink={0}>
          {a ? (
            <>
              <text fg={theme.text} attributes={TextAttributes.BOLD} wrapMode="word">
                {a.action || a.title}
              </text>
              {a.title && a.title !== a.action
                ? <text fg={theme.textSoft} wrapMode="word">{a.title}</text> : null}
              {a.summary ? <text fg={theme.textSoft} wrapMode="word">{a.summary}</text> : null}
              {a.details.map((d, i) => (
                <text key={i} fg={theme.textMuted} wrapMode="word">
                  <span fg={theme.metadata}>{`${d.label}: `}</span>{d.value}
                </text>
              ))}
            </>
          ) : item ? (
            <>
              {item.title
                ? <text fg={theme.text} attributes={TextAttributes.BOLD} wrapMode="word">{item.title}</text>
                : null}
              <text fg={theme.textSoft} wrapMode="word">{item.text}</text>
              {item.detail && item.detail !== item.text
                ? <text fg={theme.textMuted} wrapMode="word">{item.detail}</text> : null}
            </>
          ) : (
            <text fg={theme.textMuted} wrapMode="word">
              Item này đã được xử lý hoặc không còn trong Needs You.
            </text>
          )}
          {blocked ? (
            <text fg={theme.yellow} attributes={TextAttributes.BOLD} wrapMode="word" marginTop={1}>
              {`⚠ Không tự duyệt: ${blocked}`}
            </text>
          ) : null}
        </box>
      </scrollbox>
      {a ? (
        <box flexDirection="row" gap={1} flexShrink={0} marginTop={1}>
          <Btn label="[A] Approve" color={theme.green}
            onClick={() => { void ctl.orchDecide(a, true); props.onBack() }} />
          <Btn label="[D] Deny" color={theme.red}
            onClick={() => { void ctl.orchDecide(a, false); props.onBack() }} />
          <text fg={theme.textFaint} selectable={false} wrapMode="none">
            F2 mở review đầy đủ
          </text>
        </box>
      ) : item ? (
        <box flexDirection="column" flexShrink={0} marginTop={1}>
          <box flexDirection="row" gap={1} alignItems="center">
            <text fg={theme.link} attributes={TextAttributes.BOLD} selectable={false} wrapMode="none">
              {`@${props.code} →`}
            </text>
            <box flexGrow={1} backgroundColor={theme.raised} paddingX={1}
              border={["left"]} borderStyle="heavy" borderColor={theme.metaBlue}>
              <input focused value={reply} placeholder="Trả lời item này… (Enter gửi)"
                {...formInput}
                onInput={(v: string) => setReply(v)} onSubmit={send} />
            </box>
            <Btn label={sent ? "Đã gửi ✓" : "[↵] Gửi"} color={theme.green} onClick={send} />
          </box>
          <box flexDirection="row" gap={1}>
            {item.task_id ? (
              <Btn label="[N] Nudge" color={theme.link} onClick={() => void ctl.orchAction(
                { action: "nudge_task", task_id: item.task_id! }, "Nudged — keep going")} />
            ) : null}
            <Btn label="[R] Resolved" color={theme.green} onClick={() => {
              void ctl.orchAction({ action: "resolve_inbox", inbox_id: item.id }, "Marked resolved")
              props.onBack()
            }} />
            <text fg={theme.textFaint} selectable={false} wrapMode="none">
              {`hoặc gõ "@${props.code} <nội dung>" trong chat`}
            </text>
          </box>
        </box>
      ) : null}
    </box>
  )
}

export function Orchestrator(props: { width: number }) {
  const { ctl, store } = useApp()
  const dims = useDims()
  const loadable = useS((s) => s.orchestrator)
  const accounts = useS((s) => s.accounts)
  const approvals = useS((s) => s.approvals)
  const region = useS((s) => s.orchRegion)
  const orchIndex = useS((s) => s.orchIndex)
  const focus = useS((s) => s.focus)
  const overlay = useS((s) => s.overlay)
  const chatLoadable = useS((s) => s.orchChat)
  const chatLocal = useS((s) => s.orchChatLocal)
  const awaiting = useS((s) => s.orchAwaiting)
  const pickerIndex = useS((s) => s.orchPickerIndex)
  const detail = useS((s) => s.orchDetail)
  const detailData = useS((s) => s.orchDetailData)
  const detailIndex = useS((s) => s.orchDetailIndex)
  const form = useS((s) => s.orchForm)
  const goalsOpen = useS((s) => s.orchGoalsOpen)
  const workersOpen = useS((s) => s.orchWorkersOpen)
  const showAllGoals = useS((s) => s.orchShowAllGoals)
  const needsDetail = useS((s) => s.orchNeedsDetail)
  const cardDone = useS((s) => s.orchCardDone)
  const focused = focus === "list" && !overlay
  const board = loadable.data
  const rows = useMemo(() => orchRows(store.get()),
    [loadable, accounts, approvals, showAllGoals, store])
  const chat = chatLoadable.data
  const proposal = chat?.proposal ?? null
  const hasOrchestrator = !!(board?.orchestrator_account || chat?.account_id)
  const anyWorking = accounts.some((a) => isWorkingKind(accountActivity(a))) ||
    (board?.goals.some((g) => g.status === "pursuing") ?? false) ||
    (board?.tasks.some((t) => t.status === "working") ?? false) || !!awaiting
  const tick = useTick(160, anyWorking)
  const idleNow = useNow(15_000)
  const now = anyWorking ? Date.now() : idleNow
  const contentW = Math.max(24, props.width - 4)
  // Chat-centric: goals rail | CHAT (largest, center) | needs column.
  // wide ≥118: both rails; medium ≥84: needs rail only (goals become a
  // strip under the summary); narrow: one column, chat flexes, composer
  // pinned, goals/needs as compact strips the user can expand.
  const wide = contentW >= 118
  const medium = !wide && contentW >= 84
  const goalsRailW = goalsOpen ? 34 : 6
  const rightW = wide ? 40 : medium ? 36 : contentW
  const goalsPanelW = wide ? goalsRailW : medium ? rightW : contentW
  const goalsW = Math.max(12, goalsPanelW - 4) // border + padding
  const rightInnerW = rightW - 4
  const chatPanelW = wide ? contentW - goalsRailW - rightW - 2
    : medium ? contentW - rightW - 1 : contentW
  const chatInnerW = Math.max(20, chatPanelW - 4)
  const panelAreaH = Math.max(10, dims.height - 12)
  const goalsScroll = useRef<ScrollBoxRenderable>(null)
  const workersScroll = useRef<ScrollBoxRenderable>(null)
  const needsScroll = useRef<ScrollBoxRenderable>(null)
  const allScroll = useRef<ScrollBoxRenderable>(null)
  const chatScroll = useRef<ScrollBoxRenderable>(null)
  const detailScroll = useRef<ScrollBoxRenderable>(null)

  // Load on entry, then poll board + chat while the tab is open;
  // unmounting (leaving the tab) stops the poll. go() also loads —
  // the controller dedupes.
  useEffect(() => {
    void ctl.loadOrchestrator()
    void ctl.loadOrchChat()
    const id = setInterval(() => { void ctl.loadOrchestrator(); void ctl.loadOrchChat() }, 10_000)
    return () => clearInterval(id)
  }, [ctl])

  const index = region === "chat" ? 0
    : Math.min(orchIndex[region], Math.max(0, rows[region].length - 1))
  useEffect(() => {
    if (detail || needsDetail || region === "chat") return
    const sb = region === "goals" ? goalsScroll.current
      : region === "workers" ? workersScroll.current : needsScroll.current
    sb?.scrollChildIntoView(`orch-${region}-${index}`)
  }, [region, index, wide, medium, detail, needsDetail,
    rows.goals.length, rows.workers.length, rows.needs.length])

  // Transcript: bridge messages + activity + local lines, by time.
  const transcript = useMemo(() => {
    type Item = { key: string; at: number; ord: number
      kind: "user" | "assistant" | "activity" | "system"; text: string; final: boolean }
    const items: Item[] = []
    let ord = 0
    for (const m of chat?.messages ?? [])
      items.push({ key: `m-${m.seq}`, at: m.at_ms, ord: ord++, kind: m.role, text: m.text, final: m.final })
    for (const a of chat?.activity ?? [])
      items.push({ key: `a-${a.ts_ms}-${ord}`, at: a.ts_ms, ord: ord++, kind: "activity", text: a.text, final: true })
    for (const l of chatLocal)
      items.push({ key: `l-${l.id}`, at: l.at_ms, ord: ord++, kind: l.role, text: l.text, final: true })
    return items.sort((a, b) => a.at - b.at || a.ord - b.ord)
  }, [chat, chatLocal])
  const draftPending = transcript.some((i) => i.kind === "assistant" && !i.final)
  const lastKey = transcript.at(-1)?.key ?? ""
  useEffect(() => {
    const id = setTimeout(() => chatScroll.current?.scrollTo(Infinity), 30)
    return () => clearTimeout(id)
  }, [lastKey, transcript.length, proposal?.hash, !!awaiting, region])

  const detailRows = useMemo(() => orchDetailRows(store.get()),
    [detail, detailData, loadable, store])
  const detailSel = Math.min(detailIndex, Math.max(0, detailRows.length - 1))
  useEffect(() => {
    if (detail) detailScroll.current?.scrollChildIntoView(`orch-detail-${detailSel}`)
  }, [detail, detailSel, detailRows.length])

  const select = (r: OrchRegion, i: number) =>
    store.set((s) => ({ orchRegion: r, orchIndex: { ...s.orchIndex, [r]: i }, focus: "list" as const }))
  const label = (id?: string | null) => accounts.find((a) => a.id === id)?.label ?? id ?? ""
  /** "@wrk Work" when the alias adds information, else just the label. */
  const taggedLabel = (id?: string | null) => {
    const a = accounts.find((x) => x.id === id)
    if (!a) {
      const alias = id ? board?.account_aliases?.[id] : undefined
      return alias && id ? `@${alias} ${id}` : id ?? ""
    }
    const tag = aliasTag(accountAlias(a, board), a.label)
    return tag ? `${tag} ${a.label}` : a.label
  }
  const codes = useMemo(() => {
    const covered = new Set(approvals.map((a) => a.id))
    const inbox = (board?.inbox ?? []).filter((i) =>
      !i.resolved_at && !(i.approval_id && covered.has(i.approval_id)))
      .sort((a, b) => (timestampMs(b.created_at) ?? 0) - (timestampMs(a.created_at) ?? 0))
    const sortedApprovals = [...approvals].sort((a, b) =>
      (a.expires_at_ms ?? Infinity) - (b.expires_at_ms ?? Infinity))
    return needsCodes(sortedApprovals, inbox)
  }, [approvals, board])
  const knownAliases = useMemo(() => new Set(
    ctl.orchMentions().map((m) => m.alias)), [accounts, board, approvals]) // eslint-disable-line react-hooks/exhaustive-deps
  const selected = (r: OrchRegion, i: number) =>
    focused && region === r && i === Math.min(orchIndex[r], Math.max(0, rows[r].length - 1))
  // Selected row: highlight fill plus a heavy left bar.
  const selProps = (r: OrchRegion, i: number, base: string = theme.surface) => ({
    backgroundColor: selected(r, i) ? theme.selection : undefined,
    border: ["left"] as ("left")[],
    borderStyle: "heavy" as const,
    borderColor: selected(r, i) ? theme.link : base,
  })

  const tasksOf = (goalId: string) => (board?.tasks ?? []).filter((t) => t.goal_id === goalId)

  const goalCard = (g: OrchGoal, goalIndex: number) => {
    const mark = goalMark(g, tick)
    const tasks = tasksOf(g.id)
    const done = tasks.filter((t) => t.status === "done").length
    const u = g.usage ?? {}, b = g.budget ?? {}
    const budgetParts: { text: string; color: string }[] = []
    if (u.nudges != null || b.max_nudges != null)
      budgetParts.push({ text: `nudges ${bar(u.nudges ?? 0, b.max_nudges ?? 0, 6)} ${u.nudges ?? 0}${b.max_nudges != null ? `/${b.max_nudges}` : ""}`,
        color: b.max_nudges && (u.nudges ?? 0) >= b.max_nudges ? theme.red : theme.textFaint })
    if (u.rounds != null || b.max_rounds != null)
      budgetParts.push({ text: `rounds ${bar(u.rounds ?? 0, b.max_rounds ?? 0, 6)} ${u.rounds ?? 0}${b.max_rounds != null ? `/${b.max_rounds}` : ""}`,
        color: b.max_rounds && (u.rounds ?? 0) >= b.max_rounds ? theme.red : theme.textFaint })
    const started = timestampMs(u.started_at)
    if (started && b.max_minutes != null)
      budgetParts.push({ text: `${Math.max(0, Math.floor((now - started) / 60_000))}/${b.max_minutes}m`, color: theme.textFaint })
    if (b.quota_percent != null)
      budgetParts.push({ text: `quota ≤${b.quota_percent}%`, color: theme.textFaint })
    const action = g.status === "pursuing"
      ? <Btn label="[P]" color={theme.yellow}
          onClick={() => void ctl.orchAction({ action: "pause_goal", goal_id: g.id }, `Paused “${g.title}”`)} />
      : g.status === "paused" || g.status === "budget_limited"
        ? <Btn label="[P]▶" color={theme.green}
            onClick={() => void ctl.orchAction({ action: "resume_goal", goal_id: g.id }, `Resumed “${g.title}”`)} />
        : null
    const pillText = g.status === "drafting" ? "✎ drafting"
      : `${mark.icon} ${g.status.replace(/_/g, " ")}`
    const gAlias = goalAlias(g, (board?.goals ?? []).findIndex((x) => x.id === g.id))
    const titleText = `@${gAlias} ${g.title}`
    return (
      <box key={`g-${g.id}`} flexDirection="column" flexShrink={0} marginBottom={1}
        backgroundColor={theme.card} paddingRight={1}>
        <box id={`orch-goals-${goalIndex}`} flexDirection="column" paddingLeft={1}
          {...selProps("goals", goalIndex, theme.card)}
          onMouseDown={() => { select("goals", goalIndex); ctl.openOrchDetail("goal", g.id) }}>
          <text fg={theme.text} attributes={TextAttributes.BOLD} wrapMode="none">
            {truncate(titleText, Math.max(10, goalsW - 2))}
          </text>
          <box flexDirection="row" gap={1}>
            <Pill text={pillText} color={mark.color} />
            {action}
          </box>
        </box>
        {g.objective ? (
          <text fg={theme.textSoft} paddingLeft={2} wrapMode="word">
            {truncate(oneLine(g.objective), goalsW * 2)}
          </text>
        ) : null}
        {g.done_criteria ? (
          <text fg={theme.textMuted} paddingLeft={2} wrapMode="none">
            <span fg={theme.metadata}>{"done when: "}</span>
            {truncate(oneLine(g.done_criteria), Math.max(10, goalsW - 13))}
          </text>
        ) : null}
        <box flexDirection="row" columnGap={2} paddingLeft={2} flexWrap="wrap">
          <text selectable={false} wrapMode="none">
            <span fg={done === tasks.length && tasks.length ? theme.green : theme.metaBlue}>
              {bar(done, tasks.length, 12)}
            </span>
            <span fg={theme.textMuted}>{` ${done}/${tasks.length} tasks`}</span>
          </text>
          {budgetParts.map((p, i) => (
            <text key={i} fg={p.color} selectable={false} wrapMode="none">{p.text}</text>
          ))}
          {g.close_reason
            ? <text fg={theme.textFaint} wrapMode="none">{truncate(oneLine(g.close_reason), 32)}</text> : null}
        </box>
        {tasks.map((t) => {
          const i = rows.goals.findIndex((r) => r.kind === "task" && r.task.id === t.id)
          const tm = taskMark(t, tick)
          const activity = timestampMs(t.last_activity_at)
          const meta = [
            `@${taskAlias(t, (board?.tasks ?? []).findIndex((x) => x.id === t.id))}`,
            taggedLabel(t.account_id),
            t.status.replace(/_/g, " "),
            activity ? `${ago(activity, now)} ago` : "",
            t.nudge_count ? `×${t.nudge_count} nudges` : "",
          ].filter(Boolean).join(" · ")
          const evidence = oneLine(t.evidence ?? t.note ?? "")
          return (
            <box key={`t-${t.id}`} id={`orch-goals-${i}`} flexDirection="column" flexShrink={0}
              paddingLeft={2} {...selProps("goals", i, theme.card)}
              onMouseDown={() => { select("goals", i); ctl.openOrchDetail("task", t.id) }}>
              <box flexDirection="row" gap={1}>
                <text fg={tm.color} flexShrink={0} selectable={false}>{tm.icon}</text>
                <text fg={t.status === "done" ? theme.textMuted : theme.textSoft}
                  flexGrow={1} flexShrink={1} wrapMode="none">{truncate(t.title, goalsW - 7)}</text>
              </box>
              <text fg={theme.textFaint} paddingLeft={2} wrapMode="none">
                {truncate(meta, goalsW - 7)}
              </text>
              {evidence ? (
                <text fg={t.status === "done" ? theme.green : theme.textMuted}
                  paddingLeft={2} wrapMode="none">
                  {truncate(`${t.status === "done" ? "✓ " : ""}${evidence}`, goalsW - 6)}
                </text>
              ) : null}
            </box>
          )
        })}
        {!tasks.length ? (
          <text fg={theme.textFaint} paddingLeft={2} wrapMode="word">
            No tasks yet — open the goal and press A, or ask in chat: /goal …
          </text>
        ) : null}
      </box>
    )
  }

  const shownGoals = visibleGoals(store.get())
  const hiddenGoals = (board?.goals.length ?? 0) - shownGoals.length
  const goalsPanel = (
    <Panel title="GOALS" count={shownGoals.length} focused={focused && region === "goals"}
      hint={showAllGoals ? "f active · g hide" : "f all · g hide"}
      innerScroll scrollRef={goalsScroll} flexGrow={1}
      onTitleClick={() => store.set({ orchGoalsOpen: false })}>
      {!board?.goals.length ? (
        <Empty icon="○" color={theme.metaBlue} lines={[
          "No orchestrated goals yet",
          "Ask in chat — /goal Ship X — or /goal --fast @worker Ship X",
        ]} />
      ) : !shownGoals.length ? (
        <Empty icon="✓" color={theme.green} lines={[
          "No active goals",
          `${hiddenGoals} paused/finished hidden — press f or click below to show all.`,
        ]} />
      ) : shownGoals.map((g) =>
        goalCard(g, rows.goals.findIndex((r) => r.kind === "goal" && r.goal.id === g.id)))}
      {board?.goals.length ? (
        <box flexDirection="row" gap={1} flexShrink={0} paddingLeft={1}
          onMouseDown={() => store.set({ orchShowAllGoals: !showAllGoals })}>
          <text fg={theme.link} selectable={false} wrapMode="none">
            {showAllGoals ? "[f] Chỉ goal đang chạy" : `[f] Hiện tất cả (+${hiddenGoals} ẩn)`}
          </text>
        </box>
      ) : null}
    </Panel>
  )

  const goalsStrip = (
    <box flexDirection="column" flexShrink={0} width={wide ? goalsRailW : undefined}
      border borderStyle="rounded"
      borderColor={focused && region === "goals" ? theme.metaBlue : theme.divider}
      backgroundColor={theme.surface} paddingX={1} alignItems="center"
      onMouseDown={() => store.set({ orchGoalsOpen: true, orchRegion: "goals", focus: "list" })}>
      {wide ? (
        <>
          <text fg={theme.link} attributes={TextAttributes.BOLD} selectable={false}>▶</text>
          <text fg={theme.textMuted} selectable={false}>G</text>
          <text fg={theme.textMuted} selectable={false}>O</text>
          <text fg={theme.textMuted} selectable={false}>A</text>
          <text fg={theme.textMuted} selectable={false}>L</text>
          <text fg={theme.textMuted} selectable={false}>S</text>
          <text fg={theme.metadata} attributes={TextAttributes.BOLD} selectable={false}>
            {String(shownGoals.length)}
          </text>
          <text fg={theme.textFaint} selectable={false}>g</text>
        </>
      ) : (
        <text fg={theme.textMuted} selectable={false} wrapMode="none">
          {truncate(`▶ GOALS ${shownGoals.length} active${hiddenGoals ? ` · +${hiddenGoals} ẩn` : ""} — g/click mở`,
            Math.max(12, contentW - 4))}
        </text>
      )}
    </box>
  )

  const heldTask = (accountId: string) => (board?.tasks ?? []).find((t) =>
    t.account_id === accountId && ["working", "waiting_approval", "open", "blocked"].includes(t.status))

  const workersPanel = (
    <Panel title="WORKERS" count={accounts.length} focused={focused && region === "workers"}
      hint="w hide" innerScroll scrollRef={workersScroll}
      height={Math.min(accounts.length * 2 + 3, 17, Math.max(6, Math.floor(panelAreaH * 0.45)))}
      onTitleClick={() => store.set({ orchWorkersOpen: false })}>
      {!accounts.length ? (
        <Empty icon="○" color={theme.textMuted} lines={[
          "No accounts yet",
          "Sign in at muse.ai in a Chrome profile, then ⟳ Import or /login.",
        ]} />
      ) : rows.workers.map((row, i) => {
        if (row.kind !== "worker") return null
        const a = row.account
        const mark = workerMark(a, tick)
        const activity = accountActivity(a)
        const dur = isWorkingKind(activity) ? workingDuration(a.working_since, now) : ""
        const statusText = `${activity.replace(/_/g, " ")}${dur ? ` ${dur}` : ""}`
        const pct = accountUsagePercent(a)
        const quota = pct === undefined ? "" : pct === null ? "∞" : `${Math.round(pct)}%`
        const held = heldTask(a.id)
        const actLabel = a.activity_label?.trim()
        const policy = accountAutoApprove(a, store.get().autoApproveGlobal).policy
        const detailText = held ? `▸ ${held.title}`
          : actLabel && actLabel.toLowerCase() !== activity ? actLabel
          : pendingApprovals(a) ? `${pendingApprovals(a)} approval waiting` : "ready"
        const isOrch = board?.orchestrator_account === a.id
        const innerW = wide || medium ? goalsW : rightInnerW
        return (
          <box key={a.id} id={`orch-workers-${i}`} flexDirection="column" flexShrink={0}
            paddingLeft={1} {...selProps("workers", i)}
            onMouseDown={() => { select("workers", i); ctl.openOrchDetail("worker", a.id) }}>
            <box flexDirection="row" gap={1}>
              <text fg={mark.color} flexShrink={0} selectable={false} wrapMode="none">{mark.icon}</text>
              <text fg={theme.text} attributes={TextAttributes.BOLD} flexShrink={1} wrapMode="none">
                {truncate(`@${accountAlias(a, board)} ${a.label}${isOrch ? " ◆" : ""}`,
                  Math.max(8, innerW - width(statusText) - width(quota) - 8))}
              </text>
              <text fg={mark.color} flexShrink={0} wrapMode="none">{statusText}</text>
              <box flexGrow={1} />
              {quota ? <text fg={pct !== undefined && pct !== null ? quotaColor(pct) : theme.textMuted}
                flexShrink={0} wrapMode="none">{quota}</text> : null}
            </box>
            <box flexDirection="row" gap={1} paddingLeft={2}>
              <text fg={held ? theme.textSoft : theme.textMuted} flexGrow={1} flexShrink={1} wrapMode="none">
                {truncate(detailText, Math.max(8, innerW - 22))}
              </text>
              <text fg={policy === "off" ? theme.red : policy === "safe" ? theme.green : theme.yellow}
                attributes={TextAttributes.BOLD}
                flexShrink={0} selectable={false} wrapMode="none">
                {`aa:${policy}`}
              </text>
              <Btn label="Chat" onClick={() => ctl.openWorker(a.id)} />
            </box>
          </box>
        )
      })}
    </Panel>
  )

  const inboxStyle = (item: OrchInboxItem): { icon: string; color: string; kind: string } => {
    switch (item.kind) {
      case "approval": return { icon: "⚠", color: theme.red, kind: "APPROVAL" }
      case "idle": return { icon: "○", color: theme.yellow, kind: "IDLE" }
      case "ask_user": return { icon: "?", color: theme.metaBlue, kind: "QUESTION" }
      case "blocked": return { icon: "✕", color: theme.red, kind: "BLOCKED" }
      case "budget": return { icon: "⚠", color: theme.red, kind: "BUDGET" }
      case "done": return { icon: "✓", color: theme.green, kind: "DONE" }
      default: return { icon: "●", color: theme.textMuted, kind: item.kind.replace(/_/g, " ").toUpperCase() }
    }
  }

  const openNeeds = (row: OrchRow, i: number) => {
    select("needs", i)
    // Refresh first: backend re-judges auto-approve before the detail
    // (with Approve/Deny) is shown for a card it could decide itself.
    if (row.kind === "approval") void ctl.openNeedsApproval(row.approval)
    else if (row.kind === "inbox")
      store.set({ orchNeedsDetail: { kind: "inbox", id: row.item.id, account_id: row.item.account_id ?? undefined } })
  }

  // Compact Needs-You: two lines per item — code/kind/meta + actions,
  // then a one-line summary. Enter/click opens the full detail + reply.
  const needsPanel = (
    <Panel title="NEEDS YOU" count={rows.needs.length} focused={focused && region === "needs"}
      hint="↵ detail" innerScroll scrollRef={needsScroll} flexGrow={1}>
      {!rows.needs.length ? (
        <Empty icon="✓" color={theme.green} lines={[
          "All clear",
          "Approvals, stuck workers and questions land here as @n1, @n2…",
        ]} />
      ) : rows.needs.map((row, i) => {
        if (row.kind === "approval") {
          const a = row.approval
          const code = codes.get(a.id) ?? `n${i + 1}`
          const left = a.expires_at_ms ? Math.max(0, Math.round((a.expires_at_ms - now) / 60_000)) : null
          const meta = [taggedLabel(a.account_id), left !== null ? `${left}m` : ""]
            .filter(Boolean).join(" · ")
          return (
            <box key={`ap-${a.account_id ?? ""}-${a.id}`} id={`orch-needs-${i}`} flexDirection="column"
              flexShrink={0} marginBottom={1} paddingX={1}
              backgroundColor={selected("needs", i) ? theme.selection : theme.card}
              border={["left"]} borderStyle="heavy"
              borderColor={selected("needs", i) ? theme.link : theme.red}
              onMouseDown={() => openNeeds(row, i)}>
              <box flexDirection="row" gap={1}>
                <text fg={theme.red} attributes={TextAttributes.BOLD} selectable={false} wrapMode="none" flexShrink={0}>
                  {`@${code} ⚠`}
                </text>
                <text fg={theme.textFaint} wrapMode="none" flexShrink={1}>
                  {truncate(meta, Math.max(8, rightInnerW - 22))}
                </text>
                <box flexGrow={1} />
                <Btn label="[A]✓" color={theme.green} onClick={() => void ctl.orchDecide(a, true)} />
                <Btn label="[D]✕" color={theme.red} onClick={() => void ctl.orchDecide(a, false)} />
              </box>
              <text fg={theme.text} wrapMode="none">
                {truncate(oneLine(a.action || a.title), Math.max(10, rightInnerW - 2))}
              </text>
              <text fg={theme.yellow} wrapMode="none">
                {truncate(`Không tự duyệt: ${approvalAutoApproveReason(
                  a, accounts.find((x) => x.id === a.account_id), store.get().autoApproveGlobal)}`,
                  Math.max(10, rightInnerW - 2))}
              </text>
            </box>
          )
        }
        if (row.kind !== "inbox") return null
        const item = row.item
        const style = inboxStyle(item)
        const code = codes.get(item.id) ?? `n${i + 1}`
        const created = timestampMs(item.created_at)
        const meta = [taggedLabel(item.account_id), created ? `${ago(created, now)}` : ""]
          .filter(Boolean).join(" · ")
        return (
          <box key={`in-${item.id}`} id={`orch-needs-${i}`} flexDirection="column"
            flexShrink={0} marginBottom={1} paddingX={1}
            backgroundColor={selected("needs", i) ? theme.selection : theme.card}
            border={["left"]} borderStyle="heavy"
            borderColor={selected("needs", i) ? theme.link : style.color}
            onMouseDown={() => openNeeds(row, i)}>
            <box flexDirection="row" gap={1}>
              <text fg={style.color} attributes={TextAttributes.BOLD} selectable={false} wrapMode="none" flexShrink={0}>
                {`@${code} ${style.icon} ${style.kind}`}
              </text>
              <text fg={theme.textFaint} wrapMode="none" flexShrink={1}>
                {truncate(meta, Math.max(8, rightInnerW - width(style.kind) - 24))}
              </text>
              <box flexGrow={1} />
              {item.task_id ? (
                <Btn label="[N]" color={theme.link} onClick={() => void ctl.orchAction(
                  { action: "nudge_task", task_id: item.task_id! }, "Nudged — keep going")} />
              ) : null}
              <Btn label="[R]✓" color={theme.green} onClick={() => void ctl.orchAction(
                { action: "resolve_inbox", inbox_id: item.id }, "Marked resolved")} />
            </box>
            <text fg={theme.textSoft} wrapMode="none">
              {truncate(oneLine(item.title || item.text), Math.max(10, rightInnerW - 2))}
            </text>
            {inboxAutoApproveReason(item, accounts.find((x) => x.id === item.account_id),
                store.get().autoApproveGlobal) ? (
              <text fg={theme.yellow} wrapMode="none">
                {truncate(`Không tự duyệt: ${inboxAutoApproveReason(
                  item, accounts.find((x) => x.id === item.account_id), store.get().autoApproveGlobal)}`,
                  Math.max(10, rightInnerW - 2))}
              </text>
            ) : null}
          </box>
        )
      })}
    </Panel>
  )

  // ---- Chat panel (center, largest) ---------------------------------------
  const orchAccount = accounts.find((a) =>
    a.id === (board?.orchestrator_account ?? chat?.account_id))
  const orchLabel = orchAccount?.label ?? label(board?.orchestrator_account ?? chat?.account_id)
  const orchTag = orchAccount ? taggedLabel(orchAccount.id) : orchLabel
  const chatFocused = region === "chat" && !overlay && (focus === "composer" || focused)
  const bubbleW = Math.max(24, Math.floor(chatInnerW * 0.78))
  const clipText = (t: string) => (t.length > 4000 ? `${t.slice(0, 4000)}…` : t)

  // Ask→Goal cards: chat-level questions/spec win, then the proposal's,
  // then a drafting goal's. Answered cards stay gone across polls.
  const draftingGoal = (board?.goals ?? []).find((g) => g.status === "drafting")
  const questionSource = chat?.questions?.length ? { qs: chat.questions, goalId: chat.spec_goal_id ?? null, title: undefined }
    : proposal?.questions?.length ? { qs: proposal.questions, goalId: proposal.goal_id ?? null, title: proposal.goal.title }
    : draftingGoal?.questions?.length ? { qs: draftingGoal.questions, goalId: draftingGoal.id, title: draftingGoal.title }
    : null
  const questions = questionViews(questionSource?.qs)
  const questionKey = questionSource
    ? `q:${questionSource.goalId ?? proposal?.hash ?? "chat"}:${questions.map((q) => q.id).join(",")}`
    : ""
  const questionCard = questions.length && !cardDone[questionKey] ? (
    <QuestionCard key={questionKey} cardKey={questionKey} questions={questions}
      goalId={questionSource?.goalId} goalTitle={questionSource?.title} />
  ) : null

  const specSource = chat?.spec ? { spec: chat.spec, goalId: chat.spec_goal_id ?? null, title: chat.spec.title ?? undefined, proposal: false }
    : proposal?.spec ? { spec: proposal.spec, goalId: proposal.goal_id ?? null, title: proposal.goal.title, proposal: true }
    : draftingGoal?.spec && specView(draftingGoal.spec)
      ? { spec: draftingGoal.spec, goalId: draftingGoal.id, title: draftingGoal.title, proposal: false }
      : null
  const specCard = specSource ? (
    <SpecCard spec={specSource.spec} title={specSource.title ?? undefined}
      goalId={specSource.goalId} proposal={specSource.proposal} />
  ) : null

  const proposalCard = proposal ? (
    <box flexDirection="column" flexShrink={0} marginTop={1} border borderStyle="rounded"
      borderColor={theme.green} backgroundColor={theme.card} paddingX={1}>
      <text fg={theme.green} attributes={TextAttributes.BOLD} selectable={false} wrapMode="none">
        ◆ Proposed goal
      </text>
      <text fg={theme.text} attributes={TextAttributes.BOLD} wrapMode="word">
        {`${proposal.goal.alias ? `@${proposal.goal.alias} ` : ""}${proposal.goal.title}`}
      </text>
      {proposal.goal.objective
        ? <text fg={theme.textSoft} wrapMode="word">{proposal.goal.objective}</text> : null}
      {proposal.goal.done_criteria ? (
        <text fg={theme.textMuted} wrapMode="word">
          <span fg={theme.metadata}>{"done when: "}</span>{proposal.goal.done_criteria}
        </text>
      ) : null}
      {proposal.tasks.map((t, i) => (
        <text key={i} fg={theme.textSoft} paddingLeft={1} wrapMode="word">
          {`• ${t.alias ? `@${t.alias} ` : ""}${t.title} → ${taggedLabel(t.account_id)}`}
        </text>
      ))}
      {specCard}
      {!specCard ? (
        <box flexDirection="row" gap={1} marginTop={0}>
          <Btn label="[Enter] Create goal" color={theme.green} onClick={() => void ctl.orchProposal(true)} />
          <Btn label="[Esc] Dismiss" color={theme.red} onClick={() => void ctl.orchProposal(false)} />
          {chatFocused
            ? <text fg={theme.textFaint} selectable={false} wrapMode="none">empty box: Enter/Esc</text> : null}
        </box>
      ) : null}
    </box>
  ) : null

  const picker = (
    <box flexDirection="column" flexShrink={0}>
      <Empty icon="◆" color={theme.metaBlue} lines={[
        "No orchestrator account yet",
        "Pick the account that drives the others — it plans goals, assigns tasks and nudges workers. You chat with it here.",
      ]} />
      {accounts.map((a, i) => {
        const mark = workerMark(a, tick)
        const on = region === "chat" && (focused || focus === "composer") && !overlay &&
          i === Math.min(pickerIndex, Math.max(0, accounts.length - 1))
        return (
          <box key={a.id} flexDirection="row" gap={1} paddingLeft={1} flexShrink={0}
            backgroundColor={on ? theme.selection : undefined}
            border={["left"]} borderStyle="heavy" borderColor={on ? theme.link : theme.surface}
            onMouseDown={() => {
              store.set({ orchRegion: "chat", orchPickerIndex: i, focus: "list" })
              void ctl.setOrchestrator(a.id)
            }}>
            <text fg={mark.color} selectable={false} wrapMode="none">{mark.icon}</text>
            <text fg={theme.text} attributes={TextAttributes.BOLD} wrapMode="none">
              {`@${accountAlias(a, board)} ${a.label}`}
            </text>
            <text fg={theme.textMuted} wrapMode="none">
              {`${accountActivity(a).replace(/_/g, " ")} · ${accountAutoApprove(a, store.get().autoApproveGlobal).label}`}
            </text>
            <box flexGrow={1} />
            <text fg={theme.link} selectable={false} wrapMode="none">
              {on ? "[↵] Make orchestrator" : "Make orchestrator"}
            </text>
          </box>
        )
      })}
      {!accounts.length
        ? <text fg={theme.textMuted} paddingLeft={2} wrapMode="word">
            Sign in at muse.ai in a Chrome profile, then ⟳ Import in the sidebar or /login.
          </text> : null}
    </box>
  )

  const transcriptBody = !hasOrchestrator && board ? picker : (
    <box flexDirection="column" flexShrink={0}>
      {!transcript.length && !proposal && !questionCard ? (
        <Empty icon="◆" color={theme.metaBlue} lines={[
          chatLoadable.status === "loading" ? "Loading the orchestrator chat…"
            : chatLoadable.status === "error" || chat?.error
              ? `Couldn't load the chat: ${chatLoadable.error ?? chat?.error ?? ""}`
            : `Talk to ${orchTag || "the orchestrator"}`,
          "Describe an outcome — it asks clarifying questions, shows a spec, then proposes tasks:",
          "/goal @worker Ship the release notes by Friday",
          "/goal --fast Ship it (skip questions) · @n1 <text> replies to Needs You · /login profiles",
        ]} />
      ) : null}
      {transcript.map((item) => {
        if (item.kind === "activity" || item.kind === "system") {
          return (
            <text key={item.key} fg={theme.textFaint} paddingLeft={2} wrapMode="word" selectable={false}>
              {`· ${clipText(item.text)}`}
            </text>
          )
        }
        // Bubbles hug short messages, cap at a readable measure.
        const longest = Math.max(...clipText(item.text).split("\n").map((l) => width(l)), 8)
        if (item.kind === "user") {
          return (
            <box key={item.key} flexDirection="column" flexShrink={0} alignSelf="flex-end"
              width={Math.min(bubbleW, chatInnerW - 2, longest + 2)} marginTop={1}
              backgroundColor={theme.selection} paddingX={1}>
              <MentionText text={clipText(item.text)} known={knownAliases} fg={theme.text} />
            </box>
          )
        }
        return (
          <box key={item.key} flexDirection="column" flexShrink={0} alignSelf="flex-start"
            width={Math.min(Math.floor(chatInnerW * 0.92), chatInnerW - 2,
              Math.max(longest + 3, width(orchTag) + 6))} marginTop={1}
            backgroundColor={theme.card} border={["left"]} borderStyle="heavy"
            borderColor={theme.metaBlue} paddingX={1}>
            <text fg={theme.link} attributes={TextAttributes.BOLD} selectable={false} wrapMode="none">
              {`◆ ${orchTag || "Orchestrator"}`}
            </text>
            <MentionText text={clipText(item.text)} known={knownAliases} fg={theme.textSoft} />
          </box>
        )
      })}
      {proposalCard ?? specCard}
      {questionCard}
      {awaiting || draftPending ? (
        <text fg={theme.link} paddingLeft={2} marginTop={1} selectable={false} wrapMode="none">
          {`${spin(tick)} orchestrator thinking…`}
        </text>
      ) : null}
    </box>
  )

  const composer = (
    <OrchComposer
      focused={region === "chat" && focus === "composer" && !overlay && !form && !needsDetail}
      disabled={!hasOrchestrator}
      hint="Pick an orchestrator account above to start chatting"
      width={chatInnerW} />
  )

  const chatPanel = (
    <box id="orch-chat-panel" flexDirection="column" flexGrow={1} flexBasis={0} minHeight={0} minWidth={0}>
      <Panel title={`CHAT${orchTag ? ` · ${orchTag}` : ""}`}
        count={chat?.messages.length ?? 0} focused={chatFocused}
        hint={hasOrchestrator ? "@ mention · / commands · Esc panels" : "↑↓ pick · ↵ set"}
        flexGrow={1} fill
        onTitleClick={() => ctl.focusOrchChat()}>
        <scrollbox ref={chatScroll} flexGrow={1} flexBasis={0} minHeight={0} {...scrollOpts}>
          {transcriptBody}
        </scrollbox>
        <box flexShrink={0} marginTop={1}>{composer}</box>
      </Panel>
    </box>
  )

  // ---- Detail view ---------------------------------------------------------
  const detailGoal = detail?.kind === "goal"
    ? detailData.data?.goal ?? board?.goals.find((g) => g.id === detail.id) : undefined
  const detailTask = detail?.kind === "task"
    ? detailData.data?.task ?? board?.tasks.find((t) => t.id === detail.id) : undefined
  const detailAccount = detail?.kind === "worker"
    ? accounts.find((a) => a.id === detail.id) ?? detailData.data?.account ?? undefined : undefined
  const detailTitle = detail?.kind === "goal"
    ? `Goal: ${detailGoal ? `@${goalAlias(detailGoal)} ` : ""}${detailGoal?.title ?? detail.id}`
    : detail?.kind === "task"
      ? `Task: ${detailTask ? `@${taskAlias(detailTask)} ` : ""}${detailTask?.title ?? detail.id}`
      : detail ? `Worker: ${detailAccount ? taggedLabel(detailAccount.id) : detail.id}` : ""

  const sectionHead = (text: string) => (
    <text fg={theme.metadata} attributes={TextAttributes.BOLD} marginTop={1}
      selectable={false} wrapMode="none">{text}</text>
  )

  const budgetRows = (g: OrchGoal) => {
    const u = g.usage ?? {}, b = g.budget ?? {}
    const rowsOut: { label: string; text: string; color: string }[] = []
    const line = (labelText: string, used: number, max: number | null | undefined, suffix = "") => ({
      label: labelText,
      text: `${bar(used, max ?? 0, 16)} ${used}${max != null ? `/${max}` : ""}${suffix}`,
      color: max != null && used >= max ? theme.red : theme.textSoft,
    })
    if (u.nudges != null || b.max_nudges != null) rowsOut.push(line("nudges", u.nudges ?? 0, b.max_nudges))
    if (u.rounds != null || b.max_rounds != null) rowsOut.push(line("rounds", u.rounds ?? 0, b.max_rounds))
    const started = timestampMs(u.started_at)
    if (started || b.max_minutes != null)
      rowsOut.push(line("minutes", started ? Math.max(0, Math.floor((now - started) / 60_000)) : 0, b.max_minutes))
    if (b.quota_percent != null)
      rowsOut.push({ label: "quota", text: `stop at ≤${b.quota_percent}% of plan`, color: theme.textSoft })
    return rowsOut
  }

  const detailTaskRow = (t: OrchTask, i: number) => {
    const tm = taskMark(t, tick)
    const on = focused && !form && i === detailSel
    const activity = timestampMs(t.last_activity_at)
    const meta = [label(t.account_id), t.status.replace(/_/g, " "),
      activity ? `${ago(activity, now)} ago` : "",
      t.nudge_count ? `×${t.nudge_count} nudges` : ""].filter(Boolean).join(" · ")
    const evidence = oneLine(t.evidence ?? t.note ?? "")
    return (
      <box key={`dt-${t.id}`} id={`orch-detail-${i}`} flexDirection="column" flexShrink={0}
        paddingLeft={1} backgroundColor={on ? theme.selection : theme.card}
        border={["left"]} borderStyle="heavy" borderColor={on ? theme.link : theme.card}
        marginBottom={0} onMouseDown={() => {
          store.set({ orchDetailIndex: i, focus: "list" })
          ctl.openOrchDetail("task", t.id)
        }}>
        <box flexDirection="row" gap={1}>
          <text fg={tm.color} flexShrink={0} selectable={false}>{tm.icon}</text>
          <text fg={t.status === "done" ? theme.textMuted : theme.text}
            attributes={TextAttributes.BOLD} flexGrow={1} flexShrink={1} wrapMode="none">
            {truncate(t.title, Math.max(12, contentW - 14))}
          </text>
          <text fg={tm.color} flexShrink={0} wrapMode="none">{t.status.replace(/_/g, " ")}</text>
        </box>
        <text fg={theme.textFaint} paddingLeft={2} wrapMode="none">
          {truncate(meta, Math.max(12, contentW - 12))}
        </text>
        {evidence ? (
          <text fg={t.status === "done" ? theme.green : theme.textMuted}
            paddingLeft={2} wrapMode="none">
            {truncate(`${t.status === "done" ? "✓ " : ""}${evidence}`, Math.max(12, contentW - 11))}
          </text>
        ) : null}
      </box>
    )
  }

  const detailBody = detail ? (
    <box flexDirection="column" flexShrink={0}>
      {detailData.status === "error" ? (
        <text fg={theme.red} wrapMode="word">
          {`⚠ Couldn't load details: ${detailData.error ?? ""} · press r to retry`}
        </text>
      ) : null}
      {detail.kind === "goal" && detailGoal ? (
        <box flexDirection="column" flexShrink={0}>
          <box flexDirection="row" gap={1}>
            <text fg={theme.text} attributes={TextAttributes.BOLD} flexGrow={1} flexShrink={1} wrapMode="word">
              {detailGoal.title}
            </text>
            <Pill text={`${goalMark(detailGoal, tick).icon} ${detailGoal.status.replace(/_/g, " ")}`}
              color={goalMark(detailGoal, tick).color} />
          </box>
          {detailGoal.objective
            ? <text fg={theme.textSoft} wrapMode="word">{detailGoal.objective}</text> : null}
          {detailGoal.done_criteria ? (
            <text fg={theme.textMuted} wrapMode="word">
              <span fg={theme.metadata}>{"done when: "}</span>{detailGoal.done_criteria}
            </text>
          ) : null}
          {detailGoal.close_reason
            ? <text fg={theme.textFaint} wrapMode="word">{`closed: ${detailGoal.close_reason}`}</text> : null}
          {detailGoal.spec && specView(detailGoal.spec) ? (
            <SpecCard spec={detailGoal.spec} title={detailGoal.title} goalId={detailGoal.id} />
          ) : null}
          {questionViews(detailGoal.questions).length ? (
            <QuestionCard cardKey={`q:${detailGoal.id}:detail`}
              questions={questionViews(detailGoal.questions)}
              goalId={detailGoal.id} goalTitle={detailGoal.title} />
          ) : null}
          {sectionHead("BUDGET")}
          {budgetRows(detailGoal).length ? budgetRows(detailGoal).map((r) => (
            <box key={r.label} flexDirection="row" gap={1} paddingLeft={1}>
              <text fg={theme.textMuted} selectable={false} wrapMode="none">{r.label.padEnd(8)}</text>
              <text fg={r.color} selectable={false} wrapMode="none">{r.text}</text>
            </box>
          )) : <text fg={theme.textFaint} paddingLeft={1} wrapMode="word">No budget limits set.</text>}
        </box>
      ) : null}
      {detail.kind === "task" && detailTask ? (
        <box flexDirection="column" flexShrink={0}>
          <box flexDirection="row" gap={1}>
            <text fg={theme.text} attributes={TextAttributes.BOLD} flexGrow={1} flexShrink={1} wrapMode="word">
              {detailTask.title}
            </text>
            <Pill text={`${taskMark(detailTask, tick).icon} ${detailTask.status.replace(/_/g, " ")}`}
              color={taskMark(detailTask, tick).color} />
          </box>
          <text fg={theme.textMuted} wrapMode="word">
            {[
              `worker ${taggedLabel(detailTask.account_id) || "—"}`,
              `session ${detailTask.session_id ?? "main chat"}`,
              board?.goals.find((g) => g.id === detailTask.goal_id)?.title ?? "",
              detailTask.nudge_count ? `${detailTask.nudge_count} nudges` : "",
              timestampMs(detailTask.last_nudge_at)
                ? `last nudge ${ago(timestampMs(detailTask.last_nudge_at)!, now)} ago` : "",
              timestampMs(detailTask.last_activity_at)
                ? `active ${ago(timestampMs(detailTask.last_activity_at)!, now)} ago` : "",
            ].filter(Boolean).join(" · ")}
          </text>
          {detailTask.evidence
            ? <text fg={theme.green} wrapMode="word">{`✓ evidence: ${detailTask.evidence}`}</text> : null}
          {detailTask.note
            ? <text fg={theme.textMuted} wrapMode="word">{`note: ${detailTask.note}`}</text> : null}
          {sectionHead("LATEST WORKER REPLY")}
          {detailData.data?.latest_reply ? (
            <box flexDirection="column" backgroundColor={theme.card} border={["left"]}
              borderStyle="heavy" borderColor={theme.metaBlue} paddingX={1}>
              <text fg={theme.textSoft} wrapMode="word">
                {clipText(detailData.data.latest_reply.text)}
              </text>
              <text fg={theme.textFaint} selectable={false} wrapMode="none">
                {detailData.data.latest_reply.at_ms ? `${ago(detailData.data.latest_reply.at_ms, now)} ago` : ""}
              </text>
            </box>
          ) : (
            <text fg={theme.textFaint} paddingLeft={1} wrapMode="word">
              {detailData.status === "loading" ? "Loading…" : "No reply from the worker yet."}
            </text>
          )}
        </box>
      ) : null}
      {detail.kind === "worker" && detailAccount ? (
        <box flexDirection="column" flexShrink={0}>
          <box flexDirection="row" gap={1}>
            <text fg={theme.text} attributes={TextAttributes.BOLD} flexGrow={1} flexShrink={1} wrapMode="none">
              {`@${accountAlias(detailAccount, board)} ${detailAccount.label}` +
                (board?.orchestrator_account === detailAccount.id ? " ◆ orchestrator" : "")}
            </text>
            <Pill text={`${workerMark(detailAccount, tick).icon} ${accountActivity(detailAccount).replace(/_/g, " ")}`}
              color={workerMark(detailAccount, tick).color} />
          </box>
          <text fg={theme.textMuted} wrapMode="word">
            {[
              detailAccount.activity_label?.trim() ?? "",
              isWorkingKind(accountActivity(detailAccount))
                ? `working ${workingDuration(detailAccount.working_since, now)}` : "",
              detailAccount.unread ? `${detailAccount.unread} unread` : "",
              pendingApprovals(detailAccount) ? `${pendingApprovals(detailAccount)} approval waiting` : "",
              accountAutoApprove(detailAccount, store.get().autoApproveGlobal).label,
              detailAccount.identity_name ?? "",
            ].filter(Boolean).join(" · ")}
          </text>
          {(() => {
            const pct = accountUsagePercent(detailAccount)
            if (pct === undefined) return null
            return (
              <box flexDirection="row" gap={1} paddingLeft={1}>
                <text fg={theme.textMuted} selectable={false} wrapMode="none">{"quota".padEnd(8)}</text>
                {pct === null
                  ? <text fg={theme.textSoft} selectable={false} wrapMode="none">∞ unlimited</text>
                  : <text selectable={false} wrapMode="none">
                      <span fg={quotaColor(pct)}>{bar(pct, 100, 16)}</span>
                      <span fg={theme.textSoft}>{` ${Math.round(pct)}% used`}</span>
                    </text>}
              </box>
            )
          })()}
        </box>
      ) : null}
      {detailRows.map((row, i) => {
        const prev = detailRows[i - 1]
        const head = row.kind !== prev?.kind
          ? sectionHead(row.kind === "task" ? "TASKS" : "ACTIONS") : null
        if (row.kind === "task") return <box key={`dr-${i}`} flexDirection="column" flexShrink={0}>{head}{detailTaskRow(row.task, i)}</box>
        const on = focused && !form && i === detailSel
        return (
          <box key={`dr-${i}`} flexDirection="column" flexShrink={0}>
            {head}
            <box id={`orch-detail-${i}`} flexDirection="row" paddingLeft={1} flexShrink={0}
              backgroundColor={on ? theme.selection : undefined}
              border={["left"]} borderStyle="heavy" borderColor={on ? theme.link : theme.surface}
              onMouseDown={() => {
                store.set({ orchDetailIndex: i, focus: "list" })
                orchDetailEnter(ctl, store.get(), row)
              }}>
              <text fg={theme.link} attributes={TextAttributes.BOLD} selectable={false} wrapMode="none">
                {row.label}
              </text>
            </box>
          </box>
        )
      })}
      {detail.kind === "goal" && !detailRows.some((r) => r.kind === "task")
        ? <text fg={theme.textFaint} paddingLeft={1} wrapMode="word">No tasks yet — press A to add one.</text> : null}
      {detail.kind === "worker" && !detailRows.some((r) => r.kind === "task")
        ? <text fg={theme.textFaint} paddingLeft={1} wrapMode="word">No orchestrated tasks right now.</text> : null}
      {(detailData.data?.audit.length ?? 0) > 0 ? (
        <box flexDirection="column" flexShrink={0}>
          {sectionHead("HISTORY")}
          {detailData.data!.audit.slice(-12).map((a, i) => (
            <text key={i} fg={theme.textMuted} paddingLeft={1} wrapMode="word">
              <span fg={theme.textFaint}>{`${ago(a.ts_ms, now)} ago · `}</span>{a.text}
            </text>
          ))}
        </box>
      ) : null}
    </box>
  ) : null

  const detailPanel = detail ? (
    <box flexDirection="column" flexGrow={1} flexBasis={0} minHeight={0} minWidth={0}
      border borderStyle="rounded" borderColor={theme.metaBlue}
      backgroundColor={theme.surface} paddingX={1}>
      <box height={1} flexShrink={0} flexDirection="row" gap={1}>
        <text fg={theme.textMuted} selectable={false} wrapMode="none" flexShrink={0}>Orchestrator ›</text>
        <text fg={theme.link} attributes={TextAttributes.BOLD} flexGrow={1} flexShrink={1} wrapMode="none">
          {truncate(detailTitle, Math.max(12, chatInnerW - 22))}
        </text>
        <Btn label="[Esc] Back" onClick={() => ctl.closeOrchDetail()} />
      </box>
      {form?.kind === "add_task" && detail.kind === "goal" ? (
        <AddTaskForm goalId={form.goal_id} accounts={accounts}
          sessions={detailData.data?.sessions ?? []}
          orchestratorAccount={board?.orchestrator_account} />
      ) : null}
      {form?.kind === "budget" && detailGoal ? <BudgetForm goal={detailGoal} /> : null}
      <scrollbox ref={detailScroll} flexGrow={1} flexBasis={0} minHeight={0} {...scrollOpts}>
        {detailBody}
      </scrollbox>
      <box flexShrink={0} marginTop={1}>{composer}</box>
    </box>
  ) : null

  const needsDetailPanel = needsDetail ? (() => {
    const approval = needsDetail.kind === "approval"
      ? approvals.find((a) => a.id === needsDetail.id &&
          (a.account_id ?? needsDetail.account_id) === needsDetail.account_id)
      : undefined
    const item = needsDetail.kind === "inbox"
      ? (board?.inbox ?? []).find((i) => i.id === needsDetail.id)
      : undefined
    const code = codes.get(needsDetail.id) ?? item?.code ?? approval?.code ?? "n?"
    const goal = board?.goals.find((g) => g.id === item?.goal_id)
    const meta = [
      taggedLabel(approval?.account_id ?? item?.account_id),
      goal ? `@${goalAlias(goal, (board?.goals ?? []).findIndex((g) => g.id === goal.id))} ${goal.title}` : "",
      item && timestampMs(item.created_at) ? `${ago(timestampMs(item.created_at)!, now)} ago` : "",
    ].filter(Boolean).join(" · ")
    return (
      <NeedsDetailView key={`${needsDetail.kind}-${needsDetail.id}`}
        code={code.replace(/^@/, "")} approval={approval} item={item} meta={meta}
        onBack={() => store.set({ orchNeedsDetail: null, orchRegion: "needs", focus: "list" })} />
    )
  })() : null

  const centerPanel = needsDetailPanel ?? detailPanel ?? chatPanel

  const pursuing = (board?.goals ?? []).filter((g) => g.status === "pursuing").length
  const drafting = (board?.goals ?? []).filter((g) => g.status === "drafting").length
  const working = accounts.filter((a) => isWorkingKind(accountActivity(a))).length
  const budgetHit = (board?.goals ?? []).filter((g) => g.status === "budget_limited").length
  const chip = (icon: string, text: string, color: string, onClick?: () => void) => (
    <box flexShrink={0} onMouseDown={onClick ? () => onClick() : undefined}>
      <text selectable={false} wrapMode="none">
        <span fg={color} attributes={TextAttributes.BOLD}>{`${icon} ${text}`}</span>
      </text>
    </box>
  )

  // Left rail: goals (or its collapsed strip) + workers when toggled on.
  const leftRail = (
    <box flexDirection="column" width={goalsRailW} flexShrink={0} minHeight={0} gap={1}>
      {goalsOpen ? goalsPanel : goalsStrip}
      {workersOpen && goalsOpen ? workersPanel : null}
    </box>
  )
  // Right column: compact Needs-You; on medium screens workers (when
  // shown) stack above it, since there is no left rail there.
  const rightRail = (
    <box flexDirection="column" width={rightW} flexShrink={0} minHeight={0} gap={1}>
      {workersOpen && !wide ? workersPanel : null}
      {needsPanel}
    </box>
  )

  return (
    <box flexDirection="column" flexGrow={1} minHeight={0} paddingX={2} paddingTop={1}
      backgroundColor={theme.bg} gap={1}>
      <box flexDirection="row" flexShrink={0} gap={2} alignItems="center"
        border borderStyle="rounded" borderColor={board?.paused ? theme.yellow : theme.divider}
        backgroundColor={theme.surface} paddingX={1}>
        <text fg={theme.text} attributes={TextAttributes.BOLD} flexShrink={0} wrapMode="none">
          Orchestrator
        </text>
        {contentW >= 72 && orchTag ? (
          <text fg={theme.textMuted} flexShrink={1} wrapMode="none">
            {truncate(`by ${orchTag}`, 28)}
          </text>
        ) : null}
        {chip(spin(tick), `${pursuing} pursuing${drafting ? ` · ${drafting} drafting` : ""}`,
          theme.metaBlue, () => store.set({ orchGoalsOpen: !goalsOpen }))}
        {chip("●", `${working} working`, working ? theme.green : theme.textFaint,
          () => store.set({ orchWorkersOpen: !workersOpen }))}
        {chip("⚠", `${rows.needs.length} needs you`, rows.needs.length ? theme.red : theme.textFaint,
          () => store.set({ orchRegion: "needs", focus: "list" }))}
        {contentW >= 96
          ? chip(budgetHit ? "⚠" : "○", budgetHit ? `${budgetHit} budget hit` : "budget ok",
              budgetHit ? theme.red : theme.textFaint)
          : null}
        <box flexGrow={1} />
        {board?.paused ? (
          <text fg={theme.yellow} attributes={TextAttributes.BOLD} flexShrink={0} wrapMode="none">● PAUSED</text>
        ) : null}
        {loadable.status === "loading" && board
          ? <text fg={theme.textFaint} flexShrink={0} wrapMode="none">{`${spin(tick)} refreshing`}</text> : null}
        <Btn label={board?.paused ? "[P] Resume all" : "[P] Pause all"}
          color={board?.paused ? theme.green : theme.yellow}
          onClick={() => void ctl.orchAction(
            { action: board?.paused ? "resume_all" : "pause_all" },
            board?.paused ? "Orchestration resumed" : "Orchestration paused")} />
      </box>
      {loadable.status === "error" ? (
        <box border borderStyle="rounded" borderColor={theme.red} backgroundColor={theme.card}
          paddingX={1} flexShrink={0}>
          <text fg={theme.text} wrapMode="word">
            {`⚠ Couldn't load the board: ${loadable.error}  ·  press r to retry`}
          </text>
        </box>
      ) : null}
      {loadable.status === "loading" && !board ? (
        <text fg={theme.textMuted}>{`${spin(tick)} loading board…`}</text>
      ) : wide ? (
        <box flexDirection="row" flexGrow={1} minHeight={0} gap={1}>
          {leftRail}
          {centerPanel}
          {rightRail}
        </box>
      ) : medium ? (
        <box flexDirection="row" flexGrow={1} minHeight={0} gap={1}>
          <box flexDirection="column" width={rightW} flexShrink={0} minHeight={0} gap={1}>
            {goalsOpen ? goalsPanel : goalsStrip}
            {workersOpen ? workersPanel : null}
            {needsPanel}
          </box>
          {centerPanel}
        </box>
      ) : (
        <box flexDirection="column" flexGrow={1} minHeight={0} gap={1}>
          {goalsOpen ? (
            <box flexDirection="column" height={Math.max(7, Math.floor(panelAreaH * 0.3))} flexShrink={0}>
              {goalsPanel}
            </box>
          ) : goalsStrip}
          {workersOpen ? (
            <box flexDirection="column" height={Math.max(6, Math.floor(panelAreaH * 0.3))} flexShrink={0}>
              {workersPanel}
            </box>
          ) : null}
          <box flexDirection="column" height={Math.max(5, Math.min(11, 2 + rows.needs.length * 3))} flexShrink={0}>
            {needsPanel}
          </box>
          {centerPanel}
        </box>
      )}
    </box>
  )
}

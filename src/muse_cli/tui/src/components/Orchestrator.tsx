import { TextAttributes, type ScrollBoxRenderable } from "@opentui/core"
import { useEffect, useMemo, useRef, useState, type ReactNode, type RefObject } from "react"
import { accountActivity, isWorkingKind, pendingApprovals, workingDuration } from "../account-status"
import type { Controller } from "../controller"
import { useApp, useNow, useS, useTick } from "../context"
import { accountUsagePercent, ago, oneLine, timestampMs, truncate, width } from "../format"
import type { Account, Approval, OrchGoal, OrchInboxItem, OrchTask } from "../protocol"
import type { OrchRegion, State } from "../store"
import { mix, theme } from "../theme"

// The Orchestrator tab: fleet goals (with their per-account tasks),
// worker accounts with live status, and the Needs-You inbox (pending
// approvals first, then unresolved inbox items). Row building is pure
// and shared with app.tsx keyboard handling, like panelItems.
//
// Layout: a one-line summary bar, then bordered panels — Goals wide on
// the left, Workers over Needs-You on the right; narrow terminals stack
// the three panels in one scroll. The focused panel gets a blue border
// and the selected row a highlight bar, so where the keyboard is acting
// is never in doubt.

export type OrchRow =
  | { kind: "goal"; goal: OrchGoal }
  | { kind: "task"; task: OrchTask; goal: OrchGoal }
  | { kind: "worker"; account: Account }
  | { kind: "approval"; approval: Approval }
  | { kind: "inbox"; item: OrchInboxItem }

export const ORCH_REGIONS: OrchRegion[] = ["goals", "workers", "needs"]

export function orchRows(s: State): Record<OrchRegion, OrchRow[]> {
  const board = s.orchestrator.data
  // Board order is kept as-is: resorting by status would move the
  // selected row out from under the user's next keypress after an action.
  const goalRows: OrchRow[] = []
  for (const goal of board?.goals ?? []) {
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
  const inbox = (board?.inbox ?? [])
    .filter((i) => !i.resolved_at && !(i.approval_id && covered.has(i.approval_id)))
    .sort((a, b) => (timestampMs(b.created_at) ?? 0) - (timestampMs(a.created_at) ?? 0))
  return {
    goals: goalRows,
    workers: s.accounts.map((account) => ({ kind: "worker" as const, account })),
    needs: [
      ...approvals.map((approval) => ({ kind: "approval" as const, approval })),
      ...inbox.map((item) => ({ kind: "inbox" as const, item })),
    ],
  }
}

/** Enter on a row: the region's main action. */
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

/** Footer key hints for the focused region and selected row. */
export function orchHints(s: State): [string, string][] {
  const rows = orchRows(s)
  const list = rows[s.orchRegion]
  const row = list[Math.min(s.orchIndex[s.orchRegion], Math.max(0, list.length - 1))]
  const tail: [string, string][] = [["Tab", "Region"], ["P", s.orchestrator.data?.paused ? "Resume all" : "Pause all"]]
  if (!row) return tail
  switch (row.kind) {
    case "goal":
      return row.goal.status === "pursuing" ? [["↵", "Pause goal"], ...tail]
        : row.goal.status === "paused" || row.goal.status === "budget_limited"
          ? [["↵", "Resume goal"], ...tail] : tail
    case "task":
      return row.task.status === "done" || row.task.status === "failed" ? tail
        : [["↵", "Nudge"], ["x", "Close task"], ...tail]
    case "worker":
      return [["↵", "Open chat"], ...tail]
    case "approval":
      return [["a", "Approve"], ["d", "Deny"], ...tail]
    case "inbox":
      return row.item.task_id ? [["n", "Nudge"], ["r", "Resolved"], ...tail]
        : [["r", "Resolved"], ...tail]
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

const scrollOpts = {
  verticalScrollbarOptions: { trackOptions: { foregroundColor: theme.raised, backgroundColor: theme.surface } },
}

/** One bordered region. Focused = blue border + bright title. */
function Panel(props: {
  title: string; count: number; focused: boolean; hint?: string
  width?: number; flexGrow?: number; height?: number
  scrollRef?: RefObject<ScrollBoxRenderable | null>; innerScroll?: boolean
  children: ReactNode
}) {
  const body = props.innerScroll
    ? <scrollbox ref={props.scrollRef} flexGrow={1} flexBasis={0} minHeight={0} {...scrollOpts}>
        <box flexDirection="column">{props.children}</box>
      </scrollbox>
    : <box flexDirection="column" flexShrink={0}>{props.children}</box>
  return (
    <box flexDirection="column" border borderStyle="rounded"
      borderColor={props.focused ? theme.metaBlue : theme.divider}
      backgroundColor={theme.surface} paddingX={1}
      {...(props.width ? { width: props.width, flexShrink: 0 } : {})}
      {...(props.flexGrow ? { flexGrow: props.flexGrow, flexBasis: 0, minHeight: 0 } : { flexShrink: 0 })}
      {...(props.height ? { height: props.height } : {})}>
      <box height={1} flexShrink={0} flexDirection="row" gap={1}>
        <text fg={props.focused ? theme.link : theme.textMuted} attributes={TextAttributes.BOLD}
          selectable={false} wrapMode="none" flexShrink={0}>
          {`${props.focused ? "▸" : " "} ${props.title}`}
        </text>
        <text fg={theme.metadata} selectable={false} wrapMode="none">{String(props.count)}</text>
        <box flexGrow={1} />
        {props.hint && props.focused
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

export function Orchestrator(props: { width: number }) {
  const { ctl, store } = useApp()
  const loadable = useS((s) => s.orchestrator)
  const accounts = useS((s) => s.accounts)
  const approvals = useS((s) => s.approvals)
  const region = useS((s) => s.orchRegion)
  const orchIndex = useS((s) => s.orchIndex)
  const focused = useS((s) => s.focus === "list" && !s.overlay)
  const board = loadable.data
  const rows = useMemo(() => orchRows(store.get()), [loadable, accounts, approvals, store])
  const anyWorking = accounts.some((a) => isWorkingKind(accountActivity(a))) ||
    (board?.goals.some((g) => g.status === "pursuing") ?? false) ||
    (board?.tasks.some((t) => t.status === "working") ?? false)
  const tick = useTick(160, anyWorking)
  const idleNow = useNow(15_000)
  const now = anyWorking ? Date.now() : idleNow
  const contentW = Math.max(24, props.width - 4)
  const wide = contentW >= 104
  const rightW = 50
  const goalsPanelW = wide ? contentW - rightW - 1 : contentW
  const goalsW = goalsPanelW - 4 // border + padding
  const rightInnerW = (wide ? rightW : contentW) - 4
  const goalsScroll = useRef<ScrollBoxRenderable>(null)
  const workersScroll = useRef<ScrollBoxRenderable>(null)
  const needsScroll = useRef<ScrollBoxRenderable>(null)
  const allScroll = useRef<ScrollBoxRenderable>(null)

  // Load on entry, then poll while the tab is open; unmounting (leaving
  // the tab) stops the poll. go() also loads — the controller dedupes.
  useEffect(() => {
    void ctl.loadOrchestrator()
    const id = setInterval(() => void ctl.loadOrchestrator(), 10_000)
    return () => clearInterval(id)
  }, [ctl])

  const index = Math.min(orchIndex[region], Math.max(0, rows[region].length - 1))
  useEffect(() => {
    const sb = !wide ? allScroll.current
      : region === "goals" ? goalsScroll.current
      : region === "workers" ? workersScroll.current : needsScroll.current
    sb?.scrollChildIntoView(`orch-${region}-${index}`)
  }, [region, index, wide, rows.goals.length, rows.workers.length, rows.needs.length])

  const select = (r: OrchRegion, i: number) =>
    store.set((s) => ({ orchRegion: r, orchIndex: { ...s.orchIndex, [r]: i }, focus: "list" as const }))
  const label = (id?: string | null) => accounts.find((a) => a.id === id)?.label ?? id ?? ""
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
      ? <Btn label="[P] Pause" color={theme.yellow}
          onClick={() => void ctl.orchAction({ action: "pause_goal", goal_id: g.id }, `Paused “${g.title}”`)} />
      : g.status === "paused" || g.status === "budget_limited"
        ? <Btn label="[P] Resume" color={theme.green}
            onClick={() => void ctl.orchAction({ action: "resume_goal", goal_id: g.id }, `Resumed “${g.title}”`)} />
        : null
    const pillText = `${mark.icon} ${g.status.replace(/_/g, " ")}`
    return (
      <box key={`g-${g.id}`} flexDirection="column" flexShrink={0} marginBottom={1}
        backgroundColor={theme.card} paddingRight={1}>
        <box id={`orch-goals-${goalIndex}`} flexDirection="row" gap={1} paddingLeft={1}
          {...selProps("goals", goalIndex, theme.card)} onMouseDown={() => select("goals", goalIndex)}>
          <text fg={theme.text} attributes={TextAttributes.BOLD} flexGrow={1} flexShrink={1} wrapMode="none">
            {truncate(g.title, Math.max(10, goalsW - width(pillText) - (action ? 13 : 4)))}
          </text>
          <Pill text={pillText} color={mark.color} />
          {action}
        </box>
        {g.objective ? (
          <text fg={theme.textSoft} paddingLeft={2} wrapMode="word">{oneLine(g.objective)}</text>
        ) : null}
        {g.done_criteria ? (
          <text fg={theme.textMuted} paddingLeft={2} wrapMode="word">
            <span fg={theme.metadata}>{"done when: "}</span>{oneLine(g.done_criteria)}
          </text>
        ) : null}
        <box flexDirection="row" gap={2} paddingLeft={2} flexWrap="wrap">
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
            label(t.account_id),
            t.status.replace(/_/g, " "),
            activity ? `${ago(activity, now)} ago` : "",
            t.nudge_count ? `×${t.nudge_count} nudges` : "",
          ].filter(Boolean).join(" · ")
          const evidence = oneLine(t.evidence ?? t.note ?? "")
          return (
            <box key={`t-${t.id}`} id={`orch-goals-${i}`} flexDirection="column" flexShrink={0}
              paddingLeft={2} {...selProps("goals", i, theme.card)} onMouseDown={() => select("goals", i)}>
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
            No tasks yet — assign one with: muse orchestrate task add
          </text>
        ) : null}
      </box>
    )
  }

  const goalsPanel = (
    <Panel title="GOALS" count={board?.goals.length ?? 0} focused={focused && region === "goals"}
      hint="↵ pause · x close" innerScroll={wide} scrollRef={goalsScroll}
      {...(wide ? { flexGrow: 1 } : {})}>
      {!board?.goals.length ? (
        <Empty icon="○" color={theme.metaBlue} lines={[
          "No orchestrated goals yet",
          "Create one and the orchestrator account will drive its workers to done:",
          "muse orchestrate goal add --title \"Ship X\" --objective \"...\" --criteria \"PR merged, tests pass\"",
        ]} />
      ) : (board?.goals ?? []).map((g) =>
        goalCard(g, rows.goals.findIndex((r) => r.kind === "goal" && r.goal.id === g.id)))}
    </Panel>
  )

  const heldTask = (accountId: string) => (board?.tasks ?? []).find((t) =>
    t.account_id === accountId && ["working", "waiting_approval", "open", "blocked"].includes(t.status))

  const workersPanel = (
    <Panel title="WORKERS" count={accounts.length} focused={focused && region === "workers"}
      hint="↵ chat" innerScroll={wide} scrollRef={workersScroll}
      {...(wide ? { height: Math.min(accounts.length * 2 + 3, 19) } : {})}>
      {!accounts.length ? (
        <Empty icon="○" color={theme.textMuted} lines={[
          "No accounts yet",
          "Sign in to muse.ai in a Chrome profile, then press ⟳ Import in the sidebar.",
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
        const detail = held ? `▸ ${held.title}`
          : actLabel && actLabel.toLowerCase() !== activity ? actLabel
          : pendingApprovals(a) ? `${pendingApprovals(a)} approval waiting` : ""
        return (
          <box key={a.id} id={`orch-workers-${i}`} flexDirection="column" flexShrink={0}
            paddingLeft={1} {...selProps("workers", i)}
            onMouseDown={() => { select("workers", i); ctl.openWorker(a.id) }}>
            <box flexDirection="row" gap={1}>
              <text fg={mark.color} flexShrink={0} selectable={false} wrapMode="none">{mark.icon}</text>
              <text fg={theme.text} attributes={TextAttributes.BOLD} flexShrink={1} wrapMode="none">
                {truncate(a.label, Math.max(8, rightInnerW - width(statusText) - width(quota) - 16))}
              </text>
              <text fg={mark.color} flexShrink={0} wrapMode="none">{statusText}</text>
              <box flexGrow={1} />
              {a.unread ? <text fg={theme.link} flexShrink={0} wrapMode="none">{`${a.unread} unread`}</text> : null}
              {pct !== undefined && pct !== null ? (
                <text selectable={false} wrapMode="none">
                  <span fg={quotaColor(pct)}>{bar(pct, 100, 8)}</span>
                  <span fg={theme.textMuted}>{` ${quota}`}</span>
                </text>
              ) : quota ? <text fg={theme.textMuted} flexShrink={0} wrapMode="none">{quota}</text> : null}
            </box>
            {detail ? (
              <text fg={held ? theme.textSoft : theme.textMuted} paddingLeft={2} wrapMode="none">
                {truncate(detail, rightInnerW - 4)}
              </text>
            ) : null}
          </box>
        )
      })}
    </Panel>
  )

  const inboxStyle = (item: OrchInboxItem): { icon: string; color: string; kind: string } => {
    switch (item.kind) {
      case "approval": return { icon: "⚠", color: theme.red, kind: "APPROVAL" }
      case "idle": return { icon: "○", color: theme.yellow, kind: "IDLE WORKER" }
      case "ask_user": return { icon: "?", color: theme.metaBlue, kind: "QUESTION" }
      case "blocked": return { icon: "✕", color: theme.red, kind: "BLOCKED" }
      case "budget": return { icon: "⚠", color: theme.red, kind: "BUDGET" }
      case "done": return { icon: "✓", color: theme.green, kind: "DONE" }
      default: return { icon: "●", color: theme.textMuted, kind: item.kind.replace(/_/g, " ").toUpperCase() }
    }
  }

  const needsPanel = (
    <Panel title="NEEDS YOU" count={rows.needs.length} focused={focused && region === "needs"}
      hint="a/d · n/r" innerScroll={wide} scrollRef={needsScroll}
      {...(wide ? { flexGrow: 1 } : {})}>
      {!rows.needs.length ? (
        <Empty icon="✓" color={theme.green} lines={[
          "All clear",
          "Approvals, stuck workers and questions for you land here.",
        ]} />
      ) : rows.needs.map((row, i) => {
        if (row.kind === "approval") {
          const a = row.approval
          const left = a.expires_at_ms ? Math.max(0, Math.round((a.expires_at_ms - now) / 60_000)) : null
          const meta = [a.account_label || label(a.account_id), left !== null ? `expires in ${left}m` : ""]
            .filter(Boolean).join(" · ")
          return (
            <box key={`ap-${a.account_id ?? ""}-${a.id}`} id={`orch-needs-${i}`} flexDirection="column"
              flexShrink={0} marginBottom={1} backgroundColor={selected("needs", i) ? theme.selection : theme.card}
              border borderStyle="rounded" borderColor={selected("needs", i) ? theme.link : theme.red}
              paddingX={1} onMouseDown={() => select("needs", i)}>
              <box flexDirection="row" gap={1}>
                <text fg={theme.red} attributes={TextAttributes.BOLD} selectable={false} wrapMode="none">
                  {"⚠ APPROVAL"}
                </text>
                <box flexGrow={1} />
                <text fg={theme.textFaint} wrapMode="none" flexShrink={1}>{truncate(meta, rightInnerW - 18)}</text>
              </box>
              <text fg={theme.text} attributes={TextAttributes.BOLD} wrapMode="word">
                {oneLine(a.action || a.title)}
              </text>
              {a.summary ? <text fg={theme.textMuted} wrapMode="word">{oneLine(a.summary)}</text> : null}
              <box flexDirection="row" gap={1} marginTop={0}>
                <Btn label="[A] Approve" color={theme.green} onClick={() => void ctl.orchDecide(a, true)} />
                <Btn label="[D] Deny" color={theme.red} onClick={() => void ctl.orchDecide(a, false)} />
              </box>
            </box>
          )
        }
        if (row.kind !== "inbox") return null
        const item = row.item
        const style = inboxStyle(item)
        const created = timestampMs(item.created_at)
        const goal = board?.goals.find((g) => g.id === item.goal_id)
        const meta = [label(item.account_id), goal?.title ?? "", created ? `${ago(created, now)} ago` : ""]
          .filter(Boolean).join(" · ")
        return (
          <box key={`in-${item.id}`} id={`orch-needs-${i}`} flexDirection="column"
            flexShrink={0} marginBottom={1} backgroundColor={selected("needs", i) ? theme.selection : theme.card}
            border borderStyle="rounded" borderColor={selected("needs", i) ? theme.link : style.color}
            paddingX={1} onMouseDown={() => select("needs", i)}>
            <box flexDirection="row" gap={1}>
              <text fg={style.color} attributes={TextAttributes.BOLD} selectable={false} wrapMode="none" flexShrink={0}>
                {`${style.icon} ${style.kind}`}
              </text>
              <box flexGrow={1} />
              <text fg={theme.textFaint} wrapMode="none" flexShrink={1}>{truncate(meta, rightInnerW - width(style.kind) - 9)}</text>
            </box>
            <text fg={theme.textSoft} wrapMode="word">{oneLine(item.text)}</text>
            <box flexDirection="row" gap={1}>
              {item.task_id ? (
                <Btn label="[N] Nudge" color={theme.link} onClick={() => void ctl.orchAction(
                  { action: "nudge_task", task_id: item.task_id! }, "Nudged — keep going")} />
              ) : null}
              <Btn label="[R] Resolved" color={theme.green} onClick={() => void ctl.orchAction(
                { action: "resolve_inbox", inbox_id: item.id }, "Marked resolved")} />
            </box>
          </box>
        )
      })}
    </Panel>
  )

  const pursuing = (board?.goals ?? []).filter((g) => g.status === "pursuing").length
  const working = accounts.filter((a) => isWorkingKind(accountActivity(a))).length
  const budgetHit = (board?.goals ?? []).filter((g) => g.status === "budget_limited").length
  const orchestratorLabel = label(board?.orchestrator_account)
  const chip = (icon: string, text: string, color: string) => (
    <text selectable={false} wrapMode="none" flexShrink={0}>
      <span fg={color} attributes={TextAttributes.BOLD}>{`${icon} ${text}`}</span>
    </text>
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
        {contentW >= 72 && orchestratorLabel ? (
          <text fg={theme.textMuted} flexShrink={1} wrapMode="none">
            {truncate(`by ${orchestratorLabel}`, 24)}
          </text>
        ) : null}
        {chip(spin(tick), `${pursuing} pursuing`, theme.metaBlue)}
        {chip("●", `${working} working`, working ? theme.green : theme.textFaint)}
        {chip("⚠", `${rows.needs.length} needs you`, rows.needs.length ? theme.red : theme.textFaint)}
        {contentW >= 88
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
          {goalsPanel}
          <box flexDirection="column" width={rightW} flexShrink={0} minHeight={0} gap={1}>
            {workersPanel}
            {needsPanel}
          </box>
        </box>
      ) : (
        <scrollbox ref={allScroll} flexGrow={1} flexBasis={0} minHeight={0} {...scrollOpts}>
          <box flexDirection="column" gap={1}>
            {goalsPanel}
            {workersPanel}
            {needsPanel}
          </box>
        </scrollbox>
      )}
    </box>
  )
}

import { TextAttributes, type ScrollBoxRenderable } from "@opentui/core"
import { useEffect, useMemo, useRef } from "react"
import { accountActivity, accountStatusCompact, isWorkingKind, pendingApprovals, spinnerFrame } from "../account-status"
import type { Controller } from "../controller"
import { useApp, useNow, useS, useTick } from "../context"
import { accountUsagePercent, ago, oneLine, timestampMs, truncate, width } from "../format"
import type { Account, Approval, OrchGoal, OrchInboxItem, OrchTask } from "../protocol"
import type { OrchRegion, State } from "../store"
import { theme } from "../theme"
import { spinner } from "./common"

// The Orchestrator tab: fleet goals (with their per-account tasks),
// worker accounts with live status, and the Needs-You inbox (pending
// approvals first, then unresolved inbox items). Row building is pure
// and shared with app.tsx keyboard handling, like panelItems.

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

function goalMark(g: OrchGoal, tick: number): { icon: string; color: string } {
  switch (g.status) {
    case "pursuing": return { icon: spinnerFrame(tick), color: theme.metaBlue }
    case "paused": return { icon: "◌", color: theme.yellow }
    case "achieved": return { icon: "✓", color: theme.green }
    case "unmet": return { icon: "✕", color: theme.red }
    case "budget_limited": return { icon: "⚠", color: theme.yellow }
  }
}

function taskMark(t: OrchTask, tick: number): { icon: string; color: string } {
  switch (t.status) {
    case "working": return { icon: spinnerFrame(tick), color: theme.metaBlue }
    case "waiting_approval": return { icon: "⚠", color: theme.yellow }
    case "open": return { icon: "●", color: theme.textMuted }
    case "blocked": return { icon: "✕", color: theme.red }
    case "done": return { icon: "✓", color: theme.green }
    case "failed": return { icon: "✕", color: theme.red }
  }
}

function workerColor(a: Account): string {
  switch (accountActivity(a)) {
    case "approval": return theme.yellow
    case "offline": case "auth": return theme.red
    case "idle": return theme.green
    case "connecting": return theme.textFaint
    default: return theme.metaBlue
  }
}

function usageText(a: Account): string {
  const pct = accountUsagePercent(a)
  if (pct === undefined) return ""
  return pct === null ? "∞" : `${Math.round(pct)}%`
}

function budgetLine(g: OrchGoal): string {
  const u = g.usage ?? {}, b = g.budget ?? {}
  const parts: string[] = []
  if (u.nudges != null || b.max_nudges != null) parts.push(`nudges ${u.nudges ?? 0}${b.max_nudges != null ? `/${b.max_nudges}` : ""}`)
  if (u.rounds != null || b.max_rounds != null) parts.push(`rounds ${u.rounds ?? 0}${b.max_rounds != null ? `/${b.max_rounds}` : ""}`)
  const started = timestampMs(u.started_at)
  if (started && b.max_minutes != null)
    parts.push(`${Math.max(0, Math.floor((Date.now() - started) / 60_000))}/${b.max_minutes}m`)
  if (b.quota_percent != null) parts.push(`quota ≤${b.quota_percent}%`)
  if (g.close_reason) parts.push(oneLine(g.close_reason))
  return parts.join(" · ")
}

function Btn(props: { label: string; color?: string; onClick: () => void }) {
  return (
    <box flexShrink={0} backgroundColor={theme.raised} paddingX={1}
      onMouseDown={(e) => { e.stopPropagation(); props.onClick() }}>
      <text fg={props.color ?? theme.link} selectable={false} wrapMode="none">{props.label}</text>
    </box>
  )
}

function SectionTitle(props: { text: string; count: number; focused: boolean; hint?: string }) {
  return (
    <box height={1} flexShrink={0} flexDirection="row" gap={2} marginTop={1} marginBottom={0}>
      <text fg={props.focused ? theme.link : theme.textMuted} attributes={TextAttributes.BOLD} selectable={false}>
        {`${props.focused ? "▸ " : ""}${props.text}`}
      </text>
      <text fg={theme.metadata} selectable={false}>{String(props.count)}</text>
      {props.hint ? <text fg={theme.textFaint} selectable={false} wrapMode="none">{props.hint}</text> : null}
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
  const tick = useTick(120, anyWorking)
  const idleNow = useNow(15_000)
  const now = anyWorking ? Date.now() : idleNow
  const contentW = Math.max(24, props.width - 4)
  const wide = contentW >= 100
  const rightW = 46
  const goalsW = wide ? contentW - rightW - 2 : contentW
  const goalsScroll = useRef<ScrollBoxRenderable>(null)
  const rightScroll = useRef<ScrollBoxRenderable>(null)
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
    const sb = !wide ? allScroll.current : region === "goals" ? goalsScroll.current : rightScroll.current
    sb?.scrollChildIntoView(`orch-${region}-${index}`)
  }, [region, index, wide, rows.goals.length, rows.workers.length, rows.needs.length])

  const select = (r: OrchRegion, i: number) =>
    store.set((s) => ({ orchRegion: r, orchIndex: { ...s.orchIndex, [r]: i }, focus: "list" as const }))
  const label = (id?: string | null) => accounts.find((a) => a.id === id)?.label ?? id ?? ""
  const rowBg = (r: OrchRegion, i: number) =>
    focused && region === r && i === Math.min(orchIndex[r], Math.max(0, rows[r].length - 1))
      ? theme.selection : undefined

  const goalSection = (
    <box flexDirection="column" flexShrink={0}>
      <SectionTitle text="Goals" count={board?.goals.length ?? 0} focused={focused && region === "goals"}
        hint={wide ? "↵ pause/resume · x close task" : undefined} />
      {!board?.goals.length ? (
        <text fg={theme.textMuted} wrapMode="word">No orchestrated goals yet. Ask the orchestrator account to pursue one.</text>
      ) : null}
      {rows.goals.map((row, i) => {
        if (row.kind === "goal") {
          const g = row.goal
          const mark = goalMark(g, tick)
          const budget = budgetLine(g)
          const objective = oneLine(g.objective ?? "")
          const criteria = oneLine(g.done_criteria ?? "")
          return (
            <box key={`g-${g.id}`} id={`orch-goals-${i}`} flexDirection="column" flexShrink={0} marginTop={1}
              backgroundColor={rowBg("goals", i)} paddingX={1} onMouseDown={() => select("goals", i)}>
              <box flexDirection="row" gap={1}>
                <text fg={mark.color} flexShrink={0} selectable={false}>{mark.icon}</text>
                <text fg={theme.text} attributes={TextAttributes.BOLD} flexGrow={1} flexShrink={1} wrapMode="none">
                  {truncate(g.title, Math.max(10, goalsW - 24))}
                </text>
                <text fg={mark.color} flexShrink={0} wrapMode="none">{g.status.replace(/_/g, " ")}</text>
                {g.status === "pursuing" ? (
                  <Btn label="Pause" onClick={() => void ctl.orchAction({ action: "pause_goal", goal_id: g.id }, `Paused “${g.title}”`)} />
                ) : g.status === "paused" || g.status === "budget_limited" ? (
                  <Btn label="Resume" onClick={() => void ctl.orchAction({ action: "resume_goal", goal_id: g.id }, `Resumed “${g.title}”`)} />
                ) : null}
              </box>
              {objective ? <text fg={theme.textSoft} paddingLeft={2} wrapMode="none">{truncate(objective, goalsW - 4)}</text> : null}
              {criteria ? <text fg={theme.textMuted} paddingLeft={2} wrapMode="none">{truncate(`done when: ${criteria}`, goalsW - 4)}</text> : null}
              {budget ? <text fg={theme.textFaint} paddingLeft={2} wrapMode="none">{truncate(budget, goalsW - 4)}</text> : null}
            </box>
          )
        }
        if (row.kind !== "task") return null
        const t = row.task
        const mark = taskMark(t, tick)
        const activity = timestampMs(t.last_activity_at)
        const meta = [
          label(t.account_id),
          t.status.replace(/_/g, " "),
          t.status === "working" && activity ? `${ago(activity, now)} ago` : "",
          t.nudge_count ? `nudged ×${t.nudge_count}` : "",
        ].filter(Boolean).join(" · ")
        const evidence = oneLine(t.evidence ?? t.note ?? "")
        return (
          <box key={`t-${t.id}`} id={`orch-goals-${i}`} flexDirection="column" flexShrink={0}
            backgroundColor={rowBg("goals", i)} paddingLeft={3} paddingRight={1}
            onMouseDown={() => select("goals", i)}>
            <box flexDirection="row" gap={1}>
              <text fg={mark.color} flexShrink={0} selectable={false}>{mark.icon}</text>
              <text fg={theme.textSoft} flexGrow={1} flexShrink={1} wrapMode="none">
                {truncate(t.title, Math.max(12, Math.min(width(t.title), goalsW - 30)))}
              </text>
              <text fg={theme.textFaint} flexShrink={1} wrapMode="none">
                {truncate(meta, Math.max(8, goalsW - Math.min(width(t.title), goalsW - 30) - 8))}
              </text>
            </box>
            {evidence ? (
              <text fg={t.status === "done" ? theme.green : theme.textMuted} paddingLeft={2} wrapMode="none">
                {truncate(evidence, goalsW - 7)}
              </text>
            ) : null}
          </box>
        )
      })}
    </box>
  )

  const workerW = wide ? rightW : contentW
  const workerSection = (
    <box flexDirection="column" flexShrink={0}>
      <SectionTitle text="Workers" count={accounts.length} focused={focused && region === "workers"}
        hint={wide ? "↵ open chat" : undefined} />
      {!accounts.length ? <text fg={theme.textMuted}>No accounts yet.</text> : null}
      {rows.workers.map((row, i) => {
        if (row.kind !== "worker") return null
        const a = row.account
        const status = accountStatusCompact(a, now, tick)
        const badges = [
          usageText(a),
          pendingApprovals(a) ? `⚠${pendingApprovals(a)}` : "",
          a.unread ? `${a.unread} unread` : "",
        ].filter(Boolean).join(" · ")
        const activity = a.activity_label?.trim() || accountActivity(a).replace(/_/g, " ")
        const labelW = Math.max(8, workerW - width(status) - width(badges) - (workerW >= 40 ? Math.min(width(activity), 14) + 4 : 6))
        return (
          <box key={a.id} id={`orch-workers-${i}`} flexDirection="row" flexShrink={0} gap={1} paddingX={1}
            backgroundColor={rowBg("workers", i)}
            onMouseDown={() => { select("workers", i); ctl.openWorker(a.id) }}>
            <text fg={workerColor(a)} flexShrink={0} selectable={false} wrapMode="none">{status}</text>
            <text fg={theme.text} attributes={TextAttributes.BOLD} flexShrink={1} wrapMode="none">
              {truncate(a.label, labelW)}
            </text>
            {workerW >= 40 ? <text fg={theme.textMuted} flexShrink={1} wrapMode="none">{truncate(activity, 14)}</text> : null}
            <box flexGrow={1} />
            {badges ? <text fg={theme.textFaint} flexShrink={0} wrapMode="none">{badges}</text> : null}
          </box>
        )
      })}
    </box>
  )

  const needsW = wide ? rightW : contentW
  const needsSection = (
    <box flexDirection="column" flexShrink={0}>
      <SectionTitle text="Needs you" count={rows.needs.length} focused={focused && region === "needs"}
        hint={wide ? "a approve · d deny" : undefined} />
      {!rows.needs.length ? (
        <text fg={theme.textMuted} wrapMode="word">Nothing needs you. Approvals and stuck workers land here.</text>
      ) : null}
      {rows.needs.map((row, i) => {
        if (row.kind === "approval") {
          const a = row.approval
          const left = a.expires_at_ms ? Math.max(0, Math.round((a.expires_at_ms - now) / 60_000)) : null
          const meta = [a.account_label || label(a.account_id), left !== null ? `expires ${left}m` : ""]
            .filter(Boolean).join(" · ")
          return (
            <box key={`ap-${a.account_id ?? ""}-${a.id}`} id={`orch-needs-${i}`} flexDirection="column" flexShrink={0}
              marginTop={1} backgroundColor={rowBg("needs", i)} paddingX={1}
              onMouseDown={() => select("needs", i)}>
              <box flexDirection="row" gap={1}>
                <text fg={theme.yellow} flexShrink={0} selectable={false}>⚠</text>
                <text fg={theme.text} attributes={TextAttributes.BOLD} flexGrow={1} flexShrink={1} wrapMode="word">
                  {oneLine(a.action || a.title)}
                </text>
                <Btn label="Approve" color={theme.green} onClick={() => void ctl.orchDecide(a, true)} />
                <Btn label="Deny" color={theme.red} onClick={() => void ctl.orchDecide(a, false)} />
              </box>
              <text fg={theme.textMuted} paddingLeft={2} wrapMode="none">
                {truncate([meta, oneLine(a.summary)].filter(Boolean).join(" · "), needsW - 4)}
              </text>
            </box>
          )
        }
        if (row.kind !== "inbox") return null
        const item = row.item
        const icon = item.kind === "approval" ? "⚠" : item.kind === "ask_user" ? "?"
          : item.kind === "blocked" ? "✕" : item.kind === "done" ? "✓" : "◌"
        const color = item.kind === "approval" || item.kind === "ask_user" ? theme.yellow
          : item.kind === "blocked" ? theme.red : theme.textMuted
        const created = timestampMs(item.created_at)
        const goal = board?.goals.find((g) => g.id === item.goal_id)
        const meta = [item.kind.replace(/_/g, " "), label(item.account_id), goal?.title ?? "",
          created ? `${ago(created, now)} ago` : ""].filter(Boolean).join(" · ")
        return (
          <box key={`in-${item.id}`} id={`orch-needs-${i}`} flexDirection="column" flexShrink={0}
            marginTop={1} backgroundColor={rowBg("needs", i)} paddingX={1}
            onMouseDown={() => select("needs", i)}>
            <box flexDirection="row" gap={1}>
              <text fg={color} flexShrink={0} selectable={false}>{icon}</text>
              <text fg={theme.textSoft} flexGrow={1} flexShrink={1} wrapMode="word">
                {oneLine(item.text)}
              </text>
              {item.task_id ? (
                <Btn label="Nudge" onClick={() => void ctl.orchAction(
                  { action: "nudge_task", task_id: item.task_id! }, "Nudged — keep going")} />
              ) : null}
              <Btn label="Resolved" onClick={() => void ctl.orchAction(
                { action: "resolve_inbox", inbox_id: item.id }, "Marked resolved")} />
            </box>
            <text fg={theme.textFaint} paddingLeft={2} wrapMode="none">{truncate(meta, needsW - 4)}</text>
          </box>
        )
      })}
    </box>
  )

  const scrollOpts = { verticalScrollbarOptions: { trackOptions: { foregroundColor: theme.raised, backgroundColor: theme.bg } } }
  const orchestratorLabel = label(board?.orchestrator_account)
  return (
    <box flexDirection="column" flexGrow={1} minHeight={0} paddingX={2} paddingTop={1} backgroundColor={theme.bg}>
      <box flexDirection="row" height={1} flexShrink={0} gap={2}>
        <text fg={theme.text} attributes={TextAttributes.BOLD} flexShrink={0}>Orchestrator</text>
        {contentW >= 56 ? (
          <text fg={theme.textMuted} flexShrink={1} wrapMode="none">
            {truncate(orchestratorLabel ? `coordinated by ${orchestratorLabel}` : "Goals, workers and what needs you", contentW - 34)}
          </text>
        ) : null}
        <box flexGrow={1} />
        {board?.paused ? <text fg={theme.yellow} attributes={TextAttributes.BOLD} flexShrink={0} wrapMode="none">⏸ paused</text> : null}
        {loadable.status === "loading" && board ? <text fg={theme.textFaint} flexShrink={0}>{`${spinner(tick)} refreshing`}</text> : null}
        <Btn label={board?.paused ? "Resume all" : "Pause all"}
          color={board?.paused ? theme.green : theme.yellow}
          onClick={() => void ctl.orchAction(
            { action: board?.paused ? "resume_all" : "pause_all" },
            board?.paused ? "Orchestration resumed" : "Orchestration paused")} />
      </box>
      {loadable.status === "error" ? (
        <box border borderStyle="rounded" borderColor={theme.red} paddingX={1} flexShrink={0} marginTop={1}>
          <text fg={theme.text} wrapMode="word">
            {`Couldn't load the board: ${loadable.error}  ·  press r to retry`}
          </text>
        </box>
      ) : null}
      {loadable.status === "loading" && !board ? (
        <text fg={theme.textMuted} marginTop={1}>{`${spinner(tick)} loading board…`}</text>
      ) : wide ? (
        <box flexDirection="row" flexGrow={1} minHeight={0} gap={2}>
          <scrollbox ref={goalsScroll} flexGrow={1} flexBasis={0} minHeight={0} {...scrollOpts}>{goalSection}</scrollbox>
          <scrollbox ref={rightScroll} width={rightW} flexShrink={0} minHeight={0} {...scrollOpts}>
            <box flexDirection="column">{workerSection}{needsSection}</box>
          </scrollbox>
        </box>
      ) : (
        <scrollbox ref={allScroll} flexGrow={1} flexBasis={0} minHeight={0} {...scrollOpts}>
          <box flexDirection="column">{goalSection}{workerSection}{needsSection}</box>
        </scrollbox>
      )}
    </box>
  )
}

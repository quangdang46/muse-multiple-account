import { TextAttributes } from "@opentui/core"
import { accountActivity, accountsStatusSummaryCompact } from "../account-status"
import { useApp, useS, useTick } from "../context"
import { usageBadge, usageLevel, width } from "../format"
import { VIEWS } from "../store"
import { theme } from "../theme"
import { GradientText } from "./common"

export function Header(props: { width: number; divider: boolean }) {
  const { ctl } = useApp()
  const view = useS((s) => s.view)
  const conn = useS((s) => s.connection)
  const unread = useS((s) => s.unread)
  const accounts = useS((s) => s.accounts)
  const activeAccountId = useS((s) => s.activeAccountId)
  const account = accounts.find((a) => a.id === activeAccountId)
  const otherUnread = accounts.filter((a) => a.id !== activeAccountId)
    .reduce((n, a) => n + (a.unread ?? 0) + (a.approvals ?? 0), 0)
  const demo = useS((s) => s.demo)
  const busy = useS((s) => s.awaiting)
  const tick = useTick(90, busy)
  const compact = props.width < 80
  const minimal = props.width < 54

  const connLabel = { online: "online", connecting: "connecting", offline: "offline", auth_needed: "sign in" }[conn]
  const connColor = { online: theme.green, connecting: theme.yellow, offline: theme.red, auth_needed: theme.yellow }[conn]
  const labels = props.width >= 62 + connLabel.length + (unread > 0 ? 6 : 0) + (demo ? 5 : 0)
  const usage = usageBadge(account?.usage)
  const level = usageLevel(account?.usage)
  const usageColor = level === "crit" ? theme.red : level === "warn" ? theme.yellow : theme.textMuted
  const showUsage = !!usage && props.width >= 96
  // Fleet status in short icon form ("⠋2 · ⚠1"); quiet fleets and
  // narrow headers show nothing. It replaces the other-accounts badge
  // until there is room for both. The frame is static here — the
  // sidebar owns the spinner tick.
  const fleet = accounts.length > 1 ? accountsStatusSummaryCompact(accounts, { short: true }) : ""
  const showFleet = !!fleet && props.width >= 96 + width(fleet)
  const fleetColor = accounts.some((a) => accountActivity(a) === "approval") ? theme.red : theme.yellow
  const showOtherUnread = otherUnread > 0 && (!showFleet || props.width >= 132 + width(fleet))

  return (
    <box height={props.divider ? 2 : 1} width="100%" flexDirection="row" alignItems="center" backgroundColor={theme.surface} paddingX={2} flexShrink={0} border={props.divider ? ["bottom"] : []} borderColor={theme.divider}>
      <box flexDirection="row" flexShrink={0} marginRight={compact ? 1 : 3}>
        {busy ? <GradientText text="◆" bold phase={tick / 30} wave /> : <text fg={theme.link}>◆</text>}
        <text fg={theme.text} attributes={TextAttributes.BOLD}>{" muse"}</text>
        {accounts.length > 1 && account && !minimal ? (
          <box onMouseDown={() => ctl.store.set({ sidebarPeek: true, focus: "sidebar" })}>
            <text fg={theme.link} selectable={false}>{` · ${account.label}`}</text>
          </box>
        ) : null}
        {showUsage && account ? (
          <box onMouseDown={() => void ctl.showUsage(account.id)}>
            <text fg={usageColor} selectable={false}>{` · ${usage}`}</text>
          </box>
        ) : null}
      </box>
      <box flexDirection="row" flexGrow={1} minWidth={0} gap={compact ? 0 : 1} overflow="hidden">
        {VIEWS.map((v) => {
          const on = v.id === view
          if (minimal && !on) return null
          const label = !labels && !on ? v.icon : v.label
          return (
            <box key={v.id} onMouseDown={() => ctl.go(v.id)} flexShrink={0} backgroundColor={on ? theme.selection : undefined}>
              <text fg={on ? theme.link : theme.textMuted} attributes={on ? TextAttributes.BOLD : 0} selectable={false}>
                {` ${label} `}
              </text>
            </box>
          )
        })}
      </box>
      <box flexDirection="row" flexShrink={0} gap={1}>
        {demo ? <text fg={theme.yellow}>demo</text> : null}
        {showFleet ? (
          <box onMouseDown={() => ctl.openAccountsOverview()}>
            <text fg={fleetColor} attributes={TextAttributes.BOLD} selectable={false}>{fleet}</text>
          </box>
        ) : null}
        {showOtherUnread ? (
          <text><span fg={theme.yellow} bg={theme.selection}>{` +${otherUnread > 99 ? "99+" : otherUnread} `}</span></text>
        ) : null}
        {unread > 0 ? (
          <text>
            <span fg={theme.link} bg={theme.selection}>{` ${unread > 99 ? "99+" : unread} `}</span>
          </text>
        ) : null}
        <text selectable={false}>
          <span fg={connColor}>●</span>
          {!minimal || conn !== "online" ? <span fg={theme.textMuted}>{` ${connLabel}`}</span> : null}
        </text>
      </box>
    </box>
  )
}

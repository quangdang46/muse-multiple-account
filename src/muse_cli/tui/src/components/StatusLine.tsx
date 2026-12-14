import { accountActivity, isWorkingKind } from "../account-status"
import { useApp, useS, useTick } from "../context"
import { fitStatusSegments, statusSegments, type StatusSegment } from "../status-line"
import { theme } from "../theme"

const LEVEL_COLOR: Record<StatusSegment["level"], string> = {
  ok: theme.green,
  warn: theme.yellow,
  crit: theme.red,
  muted: theme.textMuted,
  stale: theme.textFaint,
  accent: theme.link,
}

/** Quota/account status strip shown in the footer row directly under
 *  the composer (chat: focused account; orchestrator: the
 *  orchestrator account). One line, fitted to `budget` cells; a known
 *  quota opens the usage detail on click, a loading/failed one
 *  force-retries the refresh instead. */
export function StatusLine(props: { budget: number }) {
  const { ctl } = useApp()
  const view = useS((s) => s.view)
  const accounts = useS((s) => s.accounts)
  const activeAccountId = useS((s) => s.activeAccountId)
  const board = useS((s) => s.orchestrator.data)
  const autoApproveGlobal = useS((s) => s.autoApproveGlobal)
  const orchAccountId = useS((s) => s.orchChat.data?.account_id)
  const accountId = view === "orchestrator"
    ? board?.orchestrator_account ?? orchAccountId ?? activeAccountId
    : activeAccountId
  const account = accounts.find((a) => a.id === accountId) ?? accounts[0]
  const working = !!account && isWorkingKind(accountActivity(account))
  // Spinner + working duration + reset countdown need a slow tick;
  // only spin fast while the account is actually working.
  const tick = useTick(working ? 120 : 30_000, true)
  if (!account || props.budget < 12) return null
  const segs = fitStatusSegments(
    statusSegments(account, accounts, board, Date.now(), tick, autoApproveGlobal), props.budget)
  if (!segs.length) return null
  return (
    <box flexDirection="row" flexShrink={0} overflow="hidden">
      {segs.map((s, i) => (
        <box
          key={s.key}
          flexShrink={0}
          onMouseDown={s.key === "quota"
            ? () => void (s.quotaState === "known" ? ctl.showUsage(account.id) : ctl.retryUsage(account.id))
            : s.key === "auto-approve" ? () => ctl.showAutoApproveStatus() : undefined}
        >
          <text fg={LEVEL_COLOR[s.level]} selectable={false} wrapMode="none">
            {`${i ? " · " : ""}${s.text}`}
          </text>
        </box>
      ))}
    </box>
  )
}

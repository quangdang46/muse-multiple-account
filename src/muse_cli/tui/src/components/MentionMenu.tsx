import { TextAttributes } from "@opentui/core"
import { truncate } from "../format"
import type { Mention } from "../mentions"
import { theme } from "../theme"

/** The @mention suggestion popup, shared by both composers. Rendered
 *  in flow directly above the composer box, so it can never be clipped
 *  by the panel or hidden behind the transcript. */
export function MentionMenu(props: {
  list: Mention[]
  selected: number
  width: number
  footer: string
  onPick: (m: Mention) => void
}) {
  const kindIcon = (m: Mention) =>
    m.kind === "account" ? "◆" : m.kind === "goal" ? "◎" : m.kind === "task" ? "▸" : "⚠"
  return (
    <box flexDirection="column" marginBottom={1} border={["left"]} borderColor={theme.metaBlue}
      backgroundColor={theme.surface} paddingX={1} flexShrink={0}>
      {props.list.map((m, i) => {
        const on = i === props.selected
        return (
          <box key={`${m.kind}-${m.alias}`} flexDirection="row" height={1} paddingX={1} gap={1}
            backgroundColor={on ? theme.selection : undefined}
            onMouseDown={() => props.onPick(m)}>
            <text fg={m.kind === "needs" ? theme.red : theme.link} selectable={false} wrapMode="none">
              {kindIcon(m)}
            </text>
            <text selectable={false} wrapMode="none">
              <span fg={on ? "#FFFFFF" : theme.link} attributes={TextAttributes.BOLD}>{`@${m.alias}`}</span>
              <span fg={theme.text}>{` ${truncate(m.label, Math.max(10, props.width - m.alias.length - m.detail.length - 14))}`}</span>
            </text>
            <box flexGrow={1} />
            <text fg={on ? theme.text : theme.textMuted} selectable={false} wrapMode="none">
              {truncate(m.detail, 34)}
            </text>
          </box>
        )
      })}
      <box flexDirection="row" height={1} paddingX={1}>
        <text fg={theme.textFaint} selectable={false} wrapMode="none">{props.footer}</text>
      </box>
    </box>
  )
}

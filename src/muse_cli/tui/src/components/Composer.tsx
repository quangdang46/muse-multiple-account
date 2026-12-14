import { TextAttributes, type TextareaRenderable } from "@opentui/core"
import { useKeyboard } from "@opentui/react"
import { forwardRef, useEffect, useImperativeHandle, useMemo, useRef, useState } from "react"
import { useApp, useS, useTick } from "../context"
import { imagePathFromPaste } from "../attach"
import { bytes, quotePreview, truncate } from "../format"
import { applyMention, mentionCandidates, mentionMatches, mentionToken, type Mention } from "../mentions"
import { slashSuggestions } from "../slash-complete"
import { MentionMenu } from "./MentionMenu"
import { base64ToBytes, detectImageProtocol } from "../terminal-image"
import { theme } from "../theme"

export { SLASH } from "../slash-complete"

export function recallList(inChat: string[], sent: string[]): string[] {
  const out: string[] = []
  for (const s of [...inChat, ...sent]) {
    if (!s.trim()) continue
    const i = out.indexOf(s)
    if (i >= 0) out.splice(i, 1)
    out.push(s)
  }
  return out.slice(-100)
}

export type ComposerHandle = { clear(): boolean; insert(text: string): void; insertDictation(text: string): void; isEmpty(): boolean; menuOpen(): boolean }

const NO_ATTACHMENTS: never[] = []

const KEYS = [
  { name: "return", action: "submit" as const },
  { name: "kpenter", action: "submit" as const },
  { name: "return", shift: true, action: "newline" as const },
  { name: "return", meta: true, action: "newline" as const },
  { name: "j", ctrl: true, action: "newline" as const },
]

export const Composer = forwardRef<ComposerHandle, { focused: boolean; width: number; inset: number; compact: boolean; inlineSend: boolean }>(function Composer(props, ref) {
  const { ctl, store } = useApp()
  // Keyed by account in App, so this instance only ever holds one account's draft.
  const accountId = useS((s) => s.activeAccountId)
  const accounts = useS((s) => s.accounts)
  const board = useS((s) => s.orchestrator.data)
  const approvals = useS((s) => s.approvals)
  const autoApproveGlobal = useS((s) => s.autoApproveGlobal)
  const decidedApprovals = useS((s) => s.decidedApprovals)
  const messages = useS((s) => s.messages)
  const awaiting = useS((s) => s.awaiting)
  const dictation = useS((s) => s.dictation)
  const dictationPartial = useS((s) => s.dictationPartial)
  const tick = useTick(500, dictation === "recording")
  const quote = useS((s) => s.quote)
  const attachments = useS((s) => s.composerAttachments[s.activeAccountId] ?? NO_ATTACHMENTS)
  const thumbProtocol = detectImageProtocol().protocol
  // The quoted message may not be in the loaded page; then only the speaker shows.
  const quoted = useMemo(() => (quote ? quotePreview(messages.find((m) => m.id === quote.id)) : ""), [quote, messages])
  const ta = useRef<TextareaRenderable>(null)
  const [text, setText] = useState("")
  const [cursor, setCursor] = useState(0)
  const [lines, setLines] = useState(1)
  const [pick, setPick] = useState(0)
  const [dismissed, setDismissed] = useState<string | null>(null)
  const sent = useRef<string[]>([])
  const recall = useRef(-1)
  const width = props.width - props.inset * 2
  const surface = props.focused ? theme.card : theme.surface

  // Commands first, then the chosen command's arguments (policies, account
  // names, attach choices) so nobody has to type them from memory.
  const matches = useMemo(
    () => slashSuggestions(text, accounts, accountId, autoApproveGlobal),
    [text, accounts, accountId, autoApproveGlobal])
  const selected = Math.min(pick, Math.max(0, matches.length - 1))
  const menuOpen = props.focused && dismissed !== text && matches.length > 0 &&
    !(matches.length === 1 && matches[0]!.label === text)
  // @mention menu, same as the orchestrator composer: typing @ anywhere
  // offers accounts (plus goals/tasks/needs-you when the board is
  // loaded); picking inserts the alias. It wins over the slash menu.
  const token = mentionToken(text, cursor)
  const candidates = useMemo(() => {
    const covered = new Set(approvals.map((a) => a.id))
    const decided = new Set(decidedApprovals.map((k) => k.split(":").slice(1).join(":")))
    const inbox = (board?.inbox ?? []).filter((i) =>
      !i.resolved_at && !(i.approval_id && covered.has(i.approval_id)) &&
      !(i.approval_id && decided.has(i.approval_id)))
    return mentionCandidates(accounts, board, approvals, inbox, autoApproveGlobal)
  }, [accounts, board, approvals, autoApproveGlobal, decidedApprovals])
  const mentionList = useMemo(
    () => (token ? mentionMatches(candidates, token.query).slice(0, 8) : []),
    [candidates, token?.query]) // eslint-disable-line react-hooks/exhaustive-deps
  const mentionSel = Math.min(pick, Math.max(0, mentionList.length - 1))
  const mentionOpen = props.focused && !!token && dismissed !== text && mentionList.length > 0 &&
    !(mentionList.length === 1 && mentionList[0]!.alias === token.query.toLowerCase())
  const start = Math.max(0, Math.min(selected - 4, matches.length - 8))
  const ready = !!text.trim() || attachments.length > 0
  const busy = dictation === "starting" || dictation === "stopping"
  const mic = dictation === "recording" ? "🎙 REC Ctrl+G" : busy ? "🎙 … Ctrl+G" : props.focused ? "🎙 Ctrl+G" : "🎙"
  const micColor = dictation === "recording" ? (tick % 2 ? theme.red : theme.pink) : dictation === "idle" ? theme.textFaint : theme.yellow
  const liveWidth = Math.max(8, width - 6)
  const live = dictation !== "idle" ? truncate(dictationPartial, liveWidth, true) : ""

  useImperativeHandle(ref, () => ({
    clear() {
      const t = ta.current
      if (!t || !t.plainText) return false
      t.setText("")
      sync()
      return true
    },
    insert(s: string) {
      ta.current?.insertText(s)
    },
    insertDictation(s: string) {
      const t = ta.current
      if (!t) return
      const at = t.editBuffer.cellOffsetToStringIndex(t.cursorOffset)
      const draft = t.plainText
      const spaceBefore = at > 0 && !/\s/.test(draft.charAt(at - 1)) ? " " : ""
      const spaceAfter = at < draft.length && !/\s/.test(draft.charAt(at)) ? " " : ""
      t.insertText(spaceBefore + s + spaceAfter)
      sync()
    },
    isEmpty() {
      return !ta.current?.plainText
    },
    menuOpen() {
      return menuOpen || mentionOpen
    },
  }))

  function sync() {
    const t = ta.current
    if (!t) return
    setText(t.plainText)
    setCursor(t.editBuffer.cellOffsetToStringIndex(t.cursorOffset))
    const drafts = store.get().composerDrafts
    if (drafts[accountId] !== t.plainText) store.set({ composerDrafts: { ...drafts, [accountId]: t.plainText } })
    // virtualLineCount stops at the visible height; the total counts wrapped lines too.
    setLines(Math.max(1, Math.min(8, t.editorView.getTotalVirtualLineCount() || t.lineCount || 1)))
    setPick(0)
  }

  // Restore this account's unsent draft (switching accounts remounts the composer).
  useEffect(() => {
    const t = ta.current
    const draft = store.get().composerDrafts[accountId]
    if (t && draft && !t.plainText) {
      t.setText(draft)
      t.gotoBufferEnd()
      sync()
      setTimeout(sync, 16)
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [])

  // Rewrap after a resize (or the chat list opening), once the new width is laid out.
  useEffect(() => {
    const id = setTimeout(() => {
      const t = ta.current
      if (t) setLines(Math.max(1, Math.min(8, t.editorView.getTotalVirtualLineCount() || t.lineCount || 1)))
    }, 16)
    return () => clearTimeout(id)
  }, [width])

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
    sync()
    // Wrapped line counts are only right after the next layout pass.
    setTimeout(sync, 16)
  }

  function submit() {
    const t = ta.current
    if (!t) return
    let value = t.plainText
    if (mentionOpen) return pickMention(mentionList[mentionSel]!)
    if (menuOpen) {
      const c = matches[selected]!
      // Enter fills a suggestion that still needs more input; only a
      // complete no-argument command runs straight away.
      if (!c.submit) {
        setValue(c.insert)
        return
      }
      value = c.insert
    }
    if (!value.trim() && !attachments.length) return
    t.setText("")
    sync()
    sent.current = [...sent.current.slice(-99), value]
    recall.current = -1
    ctl.sendComposer(value)
  }

  useKeyboard((key) => {
    if (!props.focused) return
    // Esc drops an armed quote, whether or not the command menu is open.
    if (key.name === "escape" && quote) {
      ctl.setQuote(null)
      key.preventDefault()
      return
    }
    // Esc closes the suggestion menu for this exact text; typing reopens it.
    if (key.name === "escape" && (menuOpen || mentionOpen)) {
      setDismissed(text)
      key.preventDefault()
      return
    }
    // Esc with no quote/menu unstages the last pasted image.
    if (key.name === "escape" && !menuOpen && !mentionOpen && attachments.length) {
      ctl.removeAttachment(attachments[attachments.length - 1]!.id)
      key.preventDefault()
      return
    }
    if (menuOpen || mentionOpen) {
      const n = mentionOpen ? mentionList.length : matches.length
      if (key.name === "up" || (key.ctrl && key.name === "p")) {
        setPick((p) => (Math.min(p, n - 1) - 1 + n) % n)
        key.preventDefault()
      } else if (key.name === "down" || (key.ctrl && key.name === "n")) {
        setPick((p) => (Math.min(p, n - 1) + 1) % n)
        key.preventDefault()
      } else if (key.name === "tab") {
        if (mentionOpen) pickMention(mentionList[mentionSel]!)
        else setValue(matches[selected]!.insert)
        key.preventDefault()
      }
      return
    }
    // Shell-style recall of what you sent, only from an empty or recalled box.
    // Your messages already in this chat count too, so a fresh start can recall them.
    const t = ta.current
    if (!t) return
    const hist = recallList(messages.filter((m) => m.role === "user").map((m) => m.text), sent.current)
    if (key.name === "up" && hist.length && (!t.plainText || recall.current >= 0) && t.logicalCursor.row === 0) {
      recall.current = recall.current < 0 ? hist.length - 1 : Math.max(0, recall.current - 1)
      setValue(hist[recall.current]!)
      key.preventDefault()
    } else if (key.name === "down" && recall.current >= 0 && t.logicalCursor.row === t.lineCount - 1) {
      recall.current += 1
      if (recall.current >= hist.length) {
        recall.current = -1
        setValue("")
      } else setValue(hist[recall.current]!)
      key.preventDefault()
    }
  })

  return (
    <box flexDirection="column" flexShrink={0} marginX={props.inset} marginTop={props.compact ? 1 : 0} marginBottom={1}>
      {attachments.length ? (
        <box flexDirection="row" flexShrink={0} gap={1} marginBottom={1}>
          {attachments.map((a) => (
            <box key={a.id} flexDirection="row" gap={1} backgroundColor={theme.raised} paddingX={1} alignItems="center">
              {thumbProtocol !== "off" ? (
                <image source={base64ToBytes(a.dataBase64)} protocol={thumbProtocol} fit="fit" width={6} height={3} />
              ) : null}
              <text fg={theme.text} selectable={false}>{`IMG ${truncate(a.filename, 24)} · ${bytes(a.bytes)}`}</text>
              <box flexShrink={0} onMouseDown={() => ctl.removeAttachment(a.id)}>
                <text fg={theme.textFaint} selectable={false}>✕</text>
              </box>
            </box>
          ))}
          <text fg={theme.textFaint} selectable={false}>Enter sends · Esc removes</text>
        </box>
      ) : null}
      {quote ? (
        <box
          flexDirection="row"
          height={1}
          flexShrink={0}
          backgroundColor={theme.raised}
          border={["left"]}
          borderColor={theme.metaBlue}
          paddingX={1}
          gap={1}
        >
          <text fg={theme.textMuted} wrapMode="none" flexShrink={1} selectable={false}>
            {`Replying to ${quote.role === "user" ? "yourself" : "Muse"}${quoted ? `: ${truncate(quoted, Math.max(8, width - 22))}` : ""}`}
          </text>
          <box flexGrow={1} />
          <box flexShrink={0} onMouseDown={() => ctl.setQuote(null)}>
            <text fg={theme.textFaint} selectable={false}>✕ Esc</text>
          </box>
        </box>
      ) : null}
      {mentionOpen ? (
        <MentionMenu list={mentionList} selected={mentionSel} width={width}
          footer="↑↓ choose · Tab/Enter/click tag · Esc close"
          onPick={pickMention} />
      ) : null}
      {menuOpen && !mentionOpen ? (
        <box
          flexDirection="column"
          marginBottom={1}
          border={["left"]}
          borderColor={theme.divider}
          backgroundColor={theme.surface}
          paddingX={1}
        >
          {matches.slice(start, start + 8).map((c, i) => {
            const on = start + i === selected
            return (
              <box key={c.key} flexDirection="row" height={1} paddingX={1} gap={1} backgroundColor={on ? theme.selection : undefined} onMouseDown={() => setValue(c.insert)}>
                <text selectable={false}>
                  <span fg={on ? "#FFFFFF" : theme.link}>{c.label}</span>
                  <span fg={theme.textFaint}>{c.args ? ` ${c.args}` : ""}</span>
                </text>
                <box flexGrow={1} />
                <text fg={on ? theme.text : theme.textMuted} selectable={false}>
                  {truncate(c.desc, Math.max(8, width - c.label.length - (c.args?.length ?? 0) - 8))}
                </text>
              </box>
            )
          })}
          <box flexDirection="row" height={1} paddingX={1}>
            <text fg={theme.textFaint} selectable={false}>↑↓ choose · Tab/Enter fill · Esc close</text>
          </box>
        </box>
      ) : null}
      <box
        flexDirection="column"
        backgroundColor={surface}
        border={["left"]}
        borderStyle={props.focused ? "heavy" : "single"}
        borderColor={props.focused ? theme.metaBlue : theme.divider}
        paddingY={props.compact ? 0 : 1}
        paddingLeft={1}
        paddingRight={2}
      >
        {live ? (
          <box flexDirection="row" paddingX={1} flexShrink={0}>
            <text fg={theme.metaBlue} selectable={false}>▍ {live}</text>
          </box>
        ) : null}
        <box flexDirection="row" height={lines} flexShrink={0} gap={1}>
          <textarea
            ref={ta}
            focused={props.focused}
            placeholder={props.focused ? " Message your Muse" : "Message your Muse"}
            placeholderColor={props.focused ? theme.textSoft : theme.textFaint}
            textColor={theme.text}
            focusedTextColor="#FFFFFF"
            backgroundColor={surface}
            focusedBackgroundColor={surface}
            cursorColor={props.compact ? theme.link : theme.text}
            cursorStyle={{ style: props.compact ? "line" : "block", blinking: false }}
            selectionBg={theme.selection}
            wrapMode="word"
            keyBindings={KEYS}
            onSubmit={submit}
            onContentChange={sync}
            onCursorChange={sync}
            onPaste={(event: any) => {
              const pasted = new TextDecoder().decode(event.bytes ?? new Uint8Array())
              const path = imagePathFromPaste(pasted)
              if (path && ctl.attachPath(path)) event.preventDefault()
            }}
            flexGrow={1}
          />
          <box flexShrink={0} flexDirection="row" gap={1} alignItems="center">
            <box flexShrink={0} onMouseDown={() => ctl.toggleDictation()}>
              <text fg={micColor} attributes={dictation === "recording" ? TextAttributes.BOLD : 0} selectable={false}>
                {mic}
              </text>
            </box>
            {props.inlineSend && props.focused ? (
              <box onMouseDown={ready && !awaiting ? submit : undefined}>
                {awaiting ? <text fg={theme.link}>Replying…</text> : (
                  <text fg={ready ? theme.link : theme.textFaint} attributes={ready ? TextAttributes.BOLD : 0} selectable={false}>↵ Send</text>
                )}
              </box>
            ) : null}
          </box>
        </box>
      </box>
    </box>
  )
})

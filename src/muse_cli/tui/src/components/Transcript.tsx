import { TextAttributes, imageInfo, type ScrollBoxRenderable } from "@opentui/core"
import { forwardRef, memo, useEffect, useMemo, useRef, useState } from "react"
import { useApp, useDims, useRenderBlock, useS, useSyntaxStyle, useTick } from "../context"
import { bytes, clock, dayLabel, fileName, host, quotePreview, truncate } from "../format"
import type { Card, Choice, FileRef, Message } from "../protocol"
import { orderMessages, type Pending } from "../store"
import { base64ToBytes, detectImageProtocol, isImageFile, previewCells } from "../terminal-image"
import { gradientAt, gradientWave, theme } from "../theme"
import { GradientText, spinner } from "./common"

const FILE_BADGE: Record<string, string> = { image: "IMG", video: "VID", audio: "AUD", document: "DOC", link: "URL" }

// Inline image previews via OpenTUI's <image>: kitty graphics on
// WezTerm/kitty/Ghostty, unicode blocks inside herdr/tmux/iTerm2 (see
// terminal-image.ts). Bytes come from the bridge (sandbox files are not
// reachable from the TUI) and are cached per path for the session.
const imageBytesCache = new Map<string, Promise<Uint8Array>>()
const imageProtocol = detectImageProtocol()
let herdrBlocksHintShown = false

function ImagePreview(props: { file: FileRef }) {
  const { ctl } = useApp()
  const dims = useDims()
  const [bytes, setBytes] = useState<Uint8Array | null>(null)
  const [failed, setFailed] = useState(false)
  useEffect(() => {
    let live = true
    let pending = imageBytesCache.get(props.file.path)
    if (!pending) {
      pending = ctl.request("image_preview", { path: props.file.path }, 120_000)
        .then((res) => base64ToBytes(res.data))
      imageBytesCache.set(props.file.path, pending)
      pending.catch(() => imageBytesCache.delete(props.file.path))
    }
    pending.then(
      (b) => { if (live) setBytes(b) },
      () => { if (live) setFailed(true) },
    )
    return () => { live = false }
  }, [props.file.path])
  useEffect(() => {
    // Blocks are a coarse fallback; in herdr real pixels are one config
    // flag away, so say so once instead of leaving a broken-looking image.
    if (bytes && !herdrBlocksHintShown && imageProtocol.multiplexer === "herdr"
      && imageProtocol.protocol === "blocks") {
      herdrBlocksHintShown = true
      ctl.toast(
        "Ảnh đang render dạng blocks. Bật [experimental] kitty_graphics = true trong ~/.config/herdr/config.toml rồi chạy MUSE_CLI_IMAGE_PROTOCOL=kitty muse-cli tui để nét thật",
        "info")
    }
  }, [bytes])
  if (failed) return null // the file chip below stays as the fallback
  if (!bytes) {
    return <text fg={theme.textFaint} selectable={false}>▣ loading image…</text>
  }
  // Real aspect from the bytes, box as wide as the chat column allows:
  // a fixed small box made detailed/dark images look sparse and broken.
  let imgW: number | undefined, imgH: number | undefined
  try {
    const info = imageInfo(bytes)
    imgW = info.width
    imgH = info.height
  } catch { /* unknown size: previewCells falls back */ }
  const cells = previewCells(dims.width - 48, imgW, imgH)
  return (
    <box backgroundColor={theme.card} width={cells.width} height={cells.height}>
      <image
        source={bytes}
        protocol={imageProtocol.protocol === "off" ? "blocks" : imageProtocol.protocol}
        fit="fit"
        width={cells.width}
        height={cells.height}
        onError={() => setFailed(true)}
      />
    </box>
  )
}

function FileChips(props: { files: FileRef[]; hasText: boolean }) {
  const { ctl } = useApp()
  if (!props.files?.length) return null
  return (
    <box flexDirection="column" gap={1} paddingLeft={2} marginTop={props.hasText ? 1 : 0}>
      {props.files.map((f) => {
        const kind = (f.kind ?? "file").replace(/s$/, "")
        const label = f.label || fileName(f.path)
        const badge = ` ${FILE_BADGE[kind] ?? "FILE"} `
        const size = f.byte_len ? `${bytes(f.byte_len)}  ·  ` : ""
        return (
          <box key={f.path} flexDirection="column" gap={0}>
          {isImageFile(f) && imageProtocol.protocol !== "off" && (f.path.startsWith("sandbox://") || f.path.includes("/media/raw/")) ? <ImagePreview file={f} /> : null}
          <box
            flexDirection="row"
            gap={1}
            onMouseDown={() => ctl.download(f.path)}
          >
            <text fg={theme.textSoft} bg={theme.card} flexShrink={0} selectable={false}>
              {badge}
            </text>
            <box flexDirection="column" minWidth={0} flexShrink={1}>
              <text fg={theme.text} selectable={false} wrapMode="word">{label}</text>
              <text fg={theme.textMuted} selectable={false} wrapMode="word">
                {size}<span fg={theme.link}>↓ Download</span>
              </text>
            </box>
          </box>
          </box>
        )
      })}
    </box>
  )
}

const CARD_ICON: Record<string, string> = {
  external_link: "↗",
  internal_link_action_card: "⚙",
  space_build_completed: "✦",
  browser_task: "◎",
}

const STATUS: Record<string, [string, string]> = {
  completed: ["✓ done", theme.green],
  failed: ["✕ failed", theme.red],
  stopped: ["■ stopped", theme.textMuted],
}

function WidgetCard(props: { card: Card; flush?: boolean }) {
  const { ctl } = useApp()
  const c = props.card
  const [label, color] = c.status ? (STATUS[c.status] ?? [`● ${c.status}`, theme.yellow]) : ["", theme.textMuted]
  const where = c.url ? host(c.url) : c.kind === "internal_link_action_card" ? "Finish this in the Muse app" : null
  return (
    <box flexDirection="row" paddingLeft={2} marginTop={props.flush ? 0 : 1}>
      <box
        border
        borderStyle="rounded"
        borderColor={theme.divider}
        paddingX={1}
        flexDirection="column"
        flexShrink={1}
        onMouseDown={c.url ? () => ctl.openUrl(c.url!) : undefined}
      >
        <text selectable={false} wrapMode="word">
          <span fg={c.kind === "browser_task" ? theme.purple : theme.link}>{`${CARD_ICON[c.kind] ?? "▤"} `}</span>
          <span fg="#FFFFFF">{c.title}</span>
          {label ? <span fg={color}>{`  ${label}`}</span> : null}
        </text>
        {c.subtitle ? (
          <text fg={theme.textMuted} wrapMode="word">
            {truncate(c.subtitle, 240)}
          </text>
        ) : null}
        {where ? (
          <text fg={c.url ? theme.link : theme.textFaint} selectable={false}>
            {c.url ? `${where}  ↗` : where}
          </text>
        ) : null}
      </box>
    </box>
  )
}
function Choices(props: { choices?: Choice[] }) {
  const { ctl } = useApp()
  const [picked, setPicked] = useState<Record<string, string>>({})
  if (!props.choices?.length) return null
  return (
    <>
      {props.choices.map((c) => {
        const chosen = c.selected ?? picked[c.id] ?? null
        return (
          <box key={c.id} flexDirection="row" flexWrap="wrap" gap={1} paddingLeft={2} marginTop={1}>
            {c.options.map((o, i) => {
              const mine = chosen === o
              return (
                <box
                  key={i}
                  border
                  borderStyle="rounded"
                  borderColor={mine ? theme.metaBlue : theme.divider}
                  backgroundColor={mine ? theme.card : undefined}
                  paddingX={1}
                  onMouseDown={
                    chosen
                      ? undefined
                      : () => {
                          setPicked((p) => ({ ...p, [c.id]: o }))
                          ctl.send(o)
                        }
                  }
                >
                  <text selectable={false}>
                    <span fg={mine ? theme.link : chosen ? theme.textFaint : gradientAt(i / Math.max(1, c.options.length))}>{mine ? "✓ " : "↳ "}</span>
                    <span fg={mine ? "#FFFFFF" : chosen ? theme.textFaint : theme.text}>{o}</span>
                  </text>
                </box>
              )
            })}
          </box>
        )
      })}
    </>
  )
}

// Reveals streamed text at a pace that catches up with the backlog, so a
// reply that arrives in bursts still reads like smooth typing.
function useTypewriter(target: string, active: boolean): string {
  const [shown, setShown] = useState(active ? "" : target)
  const ref = useRef(shown)
  useEffect(() => {
    if (!active) {
      ref.current = target
      setShown(target)
      return
    }
    if (!target.startsWith(ref.current)) {
      ref.current = target.slice(0, Math.min(ref.current.length, target.length))
    }
    const id = setInterval(() => {
      const cur = ref.current
      if (cur.length >= target.length) return
      const backlog = target.length - cur.length
      const step = Math.max(2, Math.ceil(backlog / 8))
      ref.current = target.slice(0, cur.length + step)
      setShown(ref.current)
    }, 33)
    return () => clearInterval(id)
  }, [target, active])
  return shown
}

// A reply's target, shown above its bubble. `who` is the quoted speaker.
type Quoted = { who: string; text: string }

function QuotedPreview({ q }: { q: Quoted }) {
  return (
    <box flexDirection="row" height={1} paddingLeft={2}>
      <text fg={theme.metaBlue} flexShrink={0} selectable={false}>▏</text>
      <text fg={theme.textMuted} wrapMode="none" flexShrink={1} selectable={false}>
        {` ${q.who}: ${q.text}`}
      </text>
    </box>
  )
}

// cont: a widget right after another assistant message joins it instead of
// starting a new "◆ Muse" block.
const AssistantMessage = memo(function AssistantMessage(props: { m: Message; streaming?: boolean; id?: string; cont?: boolean; quote?: Quoted | null }) {
  const style = useSyntaxStyle()
  const renderBlock = useRenderBlock()
  const { m } = props
  const text = useTypewriter(m.text, !!props.streaming)
  const tick = useTick(80, !!props.streaming)
  return (
    <box id={props.id} flexDirection="column" marginBottom={1} marginTop={props.cont ? -1 : 0} paddingRight={2}>
      {props.quote ? <QuotedPreview q={props.quote} /> : null}
      {props.cont ? null : (
        <box flexDirection="row" height={1}>
          {props.streaming ? <GradientText text="◆ Muse" bold phase={tick / 25} wave /> : <text fg={theme.link} attributes={TextAttributes.BOLD} selectable={false}>◆ Muse</text>}
          <text fg={theme.metadata} selectable={false}>
            {`  ·  ${clock(m.at_ms)}`}
            {m.push ? "  · update" : ""}
          </text>
        </box>
      )}
      {text ? (
        <box paddingLeft={2}>
          <markdown content={text} syntaxStyle={style} renderBlock={renderBlock} conceal streaming={!!props.streaming} fg={theme.text} />
        </box>
      ) : null}
      <FileChips files={m.files} hasText={!!text || !!props.cont} />
      {m.card ? <WidgetCard card={m.card} flush={!text && !props.cont && !m.files?.length} /> : null}
      {props.streaming ? null : <Choices choices={m.choices} />}
    </box>
  )
})

const UserMessage = memo(function UserMessage(props: { text: string; at_ms: number; state?: "sending" | "failed"; onRetry?: () => void; id?: string; files?: FileRef[]; quote?: Quoted | null }) {
  const failed = props.state === "failed"
  return (
    <box id={props.id} flexDirection="column" marginBottom={1} backgroundColor={failed ? "#40232D" : theme.surface} paddingRight={1} onMouseDown={props.onRetry}>
      {props.quote ? <QuotedPreview q={props.quote} /> : null}
      <text fg={failed ? theme.red : props.state ? theme.textSoft : theme.metadata} selectable={false} paddingLeft={2}>
        <span fg={theme.text} attributes={TextAttributes.BOLD}>You</span>
        {failed ? "  ·  Not sent · click to retry" : props.state === "sending" ? "  ·  Sending…" : `  ·  ${clock(props.at_ms)}`}
      </text>
      {props.text ? <text fg={theme.text} wrapMode="word" paddingLeft={2}>{props.text}</text> : null}
      {props.files?.length ? <FileChips files={props.files} hasText={!!props.text} /> : null}
    </box>
  )
})

function Thinking(props: { since: number }) {
  const tick = useTick(70)
  const secs = Math.max(0, Math.floor((Date.now() - props.since) / 1000))
  const t = tick / 28
  const word = "Muse is thinking"
  return (
    <box flexDirection="row" height={1} marginBottom={1}>
      <text selectable={false}>
        <span fg={gradientWave(t)}>{spinner(tick)}</span>
        <span> </span>
        {[...word].map((ch, i) => (
          <span key={i} fg={gradientWave(t - i * 0.035)}>
            {ch}
          </span>
        ))}
        <span fg={theme.textFaint}>{secs >= 3 ? `  ${secs}s` : ""}</span>
      </text>
    </box>
  )
}

function DaySep(props: { label: string }) {
  return (
    <box flexDirection="row" height={1} marginBottom={1} paddingLeft={2} alignItems="center" gap={2}>
      <text fg={theme.metadata} selectable={false} flexShrink={0}>{props.label}</text>
      <box flexGrow={1} height={1} border={["bottom"]} borderColor={theme.divider} />
    </box>
  )
}

const SUGGESTIONS = [
  "What's on my plate today?",
  "What did I miss while I was away?",
  "Help me plan the week ahead",
  "Give me three ideas for this weekend",
]

function Welcome(props: { title: string; main: boolean }) {
  const { ctl } = useApp()
  return (
    <box flexDirection="column" alignItems="center" paddingTop={2} gap={1}>
      <GradientText text={props.main ? "Hi, I'm your Muse." : `“${props.title}”`} bold />
      <text fg={theme.textMuted}>{props.main ? "Ask me anything, or try one of these:" : "A fresh side chat. Try one of these:"}</text>
      <box flexDirection="column" gap={0} marginTop={1}>
        {SUGGESTIONS.map((s, i) => (
          <box key={s} onMouseDown={() => ctl.send(s)} paddingX={2} border borderStyle="rounded" borderColor={theme.divider}>
            <text selectable={false}>
              <span fg={gradientAt(i / SUGGESTIONS.length)}>{"✦ "}</span>
              <span fg={theme.text}>{s}</span>
            </text>
          </box>
        ))}
      </box>
    </box>
  )
}

function Skeleton() {
  const tick = useTick(60)
  const rows = [46, 70, 58, 0, 30, 64, 52]
  return (
    <box flexDirection="column" paddingTop={1} gap={0}>
      {rows.map((w, i) =>
        w === 0 ? (
          <box key={i} height={1} />
        ) : (
          <text key={i} selectable={false}>
            {[...Array(Math.floor(w / 2))].map((_, j) => (
              <span key={j} fg={gradientWave(tick / 50 - j * 0.02 - i * 0.05, [theme.card, theme.raised, theme.card])}>
                ▀▀
              </span>
            ))}
          </text>
        ),
      )}
    </box>
  )
}

type Row =
  | { kind: "day"; key: string; label: string }
  | { kind: "msg"; key: string; m: Message; cont?: boolean }
  | { kind: "draft"; key: string; m: Message }
  | { kind: "pending"; key: string; p: Pending }

type Entry =
  | { kind: "msg"; m: Message; at: number }
  | { kind: "draft"; m: Message; at: number }
  | { kind: "pending"; p: Pending; at: number }

/** Rows in conversation order. Messages sort by effective time
 *  (orderMessages: a final reply sits where it finalized, below any
 *  follow-ups sent while it streamed). The streaming draft is anchored
 *  by seq to its turn instead — right after that turn's user message,
 *  before later turns — because its at_ms only says when it last grew.
 *  Pending bubbles sit at their send time: before a previous turn's
 *  final that landed after the send, and before their own reply. */
export function buildRows(messages: Message[], pending: Pending[], draft?: Message | null): Row[] {
  const entries: Entry[] = orderMessages(messages).map(({ m, at }) => ({ kind: "msg", m, at }))

  // A final copy of the draft already in the list wins; never draw both.
  const liveDraft = draft && !messages.some((m) => m.seq === draft.seq || (draft.id && m.id === draft.id))
    ? draft : null
  if (liveDraft) {
    // Anchor: the user message of the draft's turn (highest user seq
    // below it; absent while its echo is still a pending bubble).
    let anchor = -1
    let anchorSeq = -Infinity
    entries.forEach((e, i) => {
      if (e.kind === "msg" && e.m.role === "user" && e.m.seq < liveDraft.seq && e.m.seq > anchorSeq) {
        anchor = i
        anchorSeq = e.m.seq
      }
    })
    // Seq position: before the first message from a later turn (a
    // follow-up's echo included), else at the end. But a follow-up
    // already pending caps it further: the draft must stay above that
    // bubble, and the bubble above a previous final that lands after
    // the follow-up was sent, so the draft cannot sit below such a
    // final either.
    // No seq to anchor by (should not happen): stream at the end.
    let at = liveDraft.seq > 0
      ? entries.findIndex((e) => e.kind === "msg" && e.m.seq > liveDraft.seq)
      : -1
    if (at < 0) at = entries.length
    const followUpAt = liveDraft.seq > 0 ? Math.min(...pending
      .filter((p) => p.baseline != null && p.baseline >= liveDraft.seq)
      .map((p) => p.at_ms), Infinity) : Infinity
    if (followUpAt < Infinity) {
      const cap = entries.findIndex((e) => e.at > followUpAt)
      if (cap >= 0) at = Math.min(at, cap)
    }
    at = Math.max(at, anchor + 1)
    entries.splice(at, 0, {
      kind: "draft", m: liveDraft,
      at: anchor >= 0 ? entries[anchor]!.at : liveDraft.at_ms || 0,
    })
  }

  // Pending bubbles in send order (several in flight keep it, failed
  // ones stay at their attempt point). Position is the send time in
  // the timeline, pulled up before the bubble's own reply — an
  // assistant final past its baseline, whose at_ms can lag the local
  // send clock or be missing — and held on the right side of the
  // draft: a follow-up (baseline at/past the draft's seq, so the
  // draft's turn was already streaming) goes below it, the send that
  // started the draft's turn (or an earlier one) above it. The echo
  // carries the send time, so a late reconcile lands in the same slot.
  const orderedPending = pending
    .map((p, i) => ({ p, i }))
    .sort((a, b) => a.p.at_ms - b.p.at_ms || a.i - b.i)
  for (const { p } of orderedPending) {
    let pos = entries.findIndex((e) => e.at > p.at_ms)
    if (pos < 0) pos = entries.length
    if (p.baseline != null) {
      const reply = entries.findIndex((e) => e.kind === "msg" && e.m.role === "assistant" &&
        !e.m.push && !e.m.widget && e.m.seq > p.baseline!)
      if (reply >= 0) pos = Math.min(pos, reply)
      if (liveDraft && liveDraft.seq > 0) {
        const draftAt = entries.findIndex((e) => e.kind === "draft")
        pos = p.baseline >= liveDraft.seq ? Math.max(pos, draftAt + 1) : Math.min(pos, draftAt)
      }
    }
    entries.splice(pos, 0, { kind: "pending", p, at: p.at_ms })
  }

  const rows: Row[] = []
  let lastDay = ""
  for (const e of entries) {
    const label = e.at ? dayLabel(e.at) : ""
    if (label && label !== lastDay) {
      rows.push({ kind: "day", key: `day-${label}-${e.at}`, label })
      lastDay = label
    }
    if (e.kind === "pending") {
      rows.push({ kind: "pending", key: e.p.key, p: e.p })
    } else if (e.kind === "draft") {
      rows.push({ kind: "draft", key: `draft-${e.m.id}`, m: e.m })
    } else {
      const prev = rows[rows.length - 1]
      const cont = !!e.m.widget && e.m.role === "assistant" &&
        ((prev?.kind === "msg" && prev.m.role === "assistant") || prev?.kind === "draft")
      rows.push({ kind: "msg", key: `m${e.m.seq}`, m: e.m, cont })
    }
  }
  return rows
}

export const Transcript = forwardRef<ScrollBoxRenderable, { inset: number; compact: boolean }>(function Transcript({ inset, compact }, ref) {
  const { ctl } = useApp()
  const messages = useS((s) => s.messages)
  const allPending = useS((s) => s.pending)
  const draft = useS((s) => s.draft)
  const thinking = useS((s) => s.thinkingSince)
  const loading = useS((s) => s.historyLoading)
  const chat = useS((s) => s.chat)
  const accountId = useS((s) => s.activeAccountId)
  // Pending is global; only this account/chat's bubbles render here.
  const pending = useMemo(() => allPending.filter((p) =>
    (p.account_id ?? accountId) === accountId &&
    (p.session_id ?? null) === (chat.session_id ?? null)), [allPending, accountId, chat.session_id])
  const rows = useMemo(() => buildRows(messages, pending, draft), [messages, pending, draft])
  // A reply names its target by id; the target may be outside the loaded page.
  // Built once per message list so the same object is passed on every render.
  const quoted = useMemo(() => {
    const byId = new Map<string, Quoted>()
    for (const m of messages) {
      const line = quotePreview(m)
      if (line) byId.set(m.id, { who: m.role === "user" ? "You" : "Muse", text: truncate(line, 70) })
    }
    return byId
  }, [messages])
  const empty = !loading && rows.length === 0 && !thinking

  return (
    <scrollbox
      ref={ref}
      flexGrow={1}
      flexBasis={0}
      minHeight={0}
      stickyScroll
      stickyStart="bottom"
      paddingX={inset}
      verticalScrollbarOptions={{ trackOptions: { foregroundColor: theme.raised, backgroundColor: theme.bg } }}
      contentOptions={{ paddingTop: compact ? 0 : 1, layoutMode: "list" }}
    >
      {loading && rows.length === 0 ? <Skeleton /> : null}
      {messages.length >= 40 ? (
        <box flexDirection="row" justifyContent="center" height={1} marginBottom={1} onMouseDown={() => ctl.loadOlder()}>
          <text fg={theme.textFaint} selectable={false}>
            {loading ? "loading older messages…" : "↑ PgUp at the top for older messages"}
          </text>
        </box>
      ) : null}
      {empty ? <Welcome title={chat.title} main={!chat.session_id} /> : null}
      {rows.map((r) =>
        r.kind === "day" ? (
          <DaySep key={r.key} label={r.label} />
        ) : r.kind === "draft" ? (
          <AssistantMessage key={r.key} m={r.m} streaming quote={r.m.reply_to ? quoted.get(r.m.reply_to) : null} />
        ) : r.kind === "msg" ? (
          r.m.role === "user" ? (
            <UserMessage key={r.key} id={`msg-${r.m.seq}`} text={r.m.text} at_ms={r.m.at_ms} files={r.m.files} quote={r.m.reply_to ? quoted.get(r.m.reply_to) : null} />
          ) : (
            <AssistantMessage key={r.key} id={`msg-${r.m.seq}`} m={r.m} cont={r.cont} quote={r.m.reply_to ? quoted.get(r.m.reply_to) : null} />
          )
        ) : (
          <UserMessage
            key={r.key}
            text={r.p.text}
            at_ms={r.p.at_ms}
            state={r.p.failed ? "failed" : r.p.sent ? undefined : "sending"}
            files={(r.p.attachments ?? []).map((a) => ({ path: `pending:${a.filename}`, kind: "image", mime: a.mime, label: a.filename, byte_len: a.bytes }))}
            onRetry={r.p.failed ? () => ctl.retry(r.p.key) : undefined}
            quote={r.p.reply_to ? quoted.get(r.p.reply_to) : null}
          />
        ),
      )}
      {/* The draft is a row at its turn's place; thinking has no turn
          yet, so it stays at the end. */}
      {thinking && !draft ? <Thinking since={thinking} /> : null}
    </scrollbox>
  )
})
